#!/usr/bin/env python3
"""scraper.py — 每晚 cron：逐户号读余额+昨日用电量 → 余额差值算日电费 → SQLite。

通过 CDP 连入常驻浏览器（browser_daemon.py），不自己开/关浏览器。
退出码: 0=成功, 2=连不上常驻浏览器, 3=会话失效(已发邮件), 4=部分失败
产物: <data_dir>/dianfei.db 表 daily(date, cons_no, label, balance, usage_kwh, cost_yuan, notes)

页面流程（2026-12-26 实测验证）：
  余额   : /osgweb/my95598 → "切换用户"下拉(选项文本 "*X:<户号>") → 读"您的账户余额为：X元"
           ⚠ my95598 的切换不跨页面保留，只用于本页读余额。
  日用电量: /osgweb/electricityCharge（我要交费→交费查询→电量电费查询）
           该页自带 el-select 户号下拉(选项为脱敏户名，见 config.json accounts[].name)，
           选完页面显示"用电户号: XXX"可校验 → 点"日用电量"标签读表格。

费用口径（余额差值法，移植自 dianfei/cost_engine.py）：
  observed = curr - prev
    <0  -> cost = -observed            （纯用电）
    ==0 -> cost = 0                     （balance_unchanged）
    >0  -> cost = recharge_amount-observed（自动充值抵消了部分用电）
"""
import json
import os
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
CFG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
DATA_DIR = Path(CFG.get("data_dir", str(BASE / "data")))
DB_PATH = DATA_DIR / "dianfei.db"
MY95598_URL = "https://www.95598.cn/osgweb/my95598"
EC_URL = "https://www.95598.cn/osgweb/electricityCharge"  # 电量电费查询页（自带户号下拉）
LOGIN_URL = "https://www.95598.cn/osgweb/login?status=0"  # 扫码登录页（二维码）
CDP_URL = f"http://127.0.0.1:{int(CFG.get('cdp_port', 9222))}"

RECHARGE = float(CFG.get("recharge_amount", 50.0))
USAGE_MAX = float(CFG.get("usage_max_kwh", 100.0))
TIERED = CFG.get("tiered_pricing", {})


def tier_marginal(base_usage, add):
    """从年累计 base_usage 度再增加 add 度的阶梯电费增量（跨档分段计价）。"""
    if not TIERED or base_usage is None:
        return None
    t1 = float(TIERED.get("tier1_max", 2520))
    p1 = float(TIERED.get("tier1_price", 0.5469))
    t2 = float(TIERED.get("tier2_max", 4800))
    p2 = float(TIERED.get("tier2_price", 0.5969))
    p3 = float(TIERED.get("tier3_price", 0.8469))
    rem, cost = add, 0.0
    take = min(rem, max(0.0, t1 - base_usage)); cost += take * p1; rem -= take
    take = min(rem, max(0.0, t2 - max(base_usage, t1))); cost += take * p2; rem -= take
    cost += rem * p3
    return round(cost, 2)


def tier_price(annual_usage):
    """山东居民阶梯电价：按年累计电量定档，返回单价（元/度）。无配置/无电量返回 None。"""
    if not TIERED or annual_usage is None:
        return None
    t1max = float(TIERED.get("tier1_max", 2520))
    t2max = float(TIERED.get("tier2_max", 4800))
    if annual_usage <= t1max:
        return float(TIERED.get("tier1_price", 0.5469))
    if annual_usage <= t2max:
        return float(TIERED.get("tier2_price", 0.5969))
    return float(TIERED.get("tier3_price", 0.8469))

import notifier  # noqa: E402  (同目录)


def log(msg):
    print(f"[scraper {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------- CDP / 页面操作 ----------

def connect():
    from playwright.sync_api import sync_playwright
    p = sync_playwright().start()
    try:
        b = p.chromium.connect_over_cdp(CDP_URL, timeout=15_000)
        ctxs = b.contexts
        if not ctxs or not ctxs[0].pages:
            raise RuntimeError("常驻浏览器无可用页面")
        return p, b, ctxs[0].pages[0]
    except Exception:
        try:
            p.stop()
        except Exception:
            pass
        raise


def body_text(page):
    time.sleep(8)  # Pi 渲染慢，统一留缓冲
    return page.inner_text("body") or ""


def check_login(page) -> bool:
    """已登录 = my95598 页有"退出"且不是扫码登录页。
    goto 超时（国网偶发卡顿）不崩：退回读当前页面状态。"""
    try:
        page.goto(MY95598_URL, wait_until="domcontentloaded", timeout=60_000)
    except Exception as e:
        log(f"check_login goto failed ({e.__class__.__name__}), fallback to current page")
    try:
        body = body_text(page)
    except Exception:
        return False
    return "退出" in body and "手机扫码 安全登录" not in body


def wait_user_login(page, timeout_s=1800):
    """用户双击桌面入口后：在常驻浏览器等扫码（最多 30 分钟）。

    扫码成功的标志：URL 离开 login 页，或出现"退出"字样。
    二维码失效时自动点击图片刷新。
    返回 True=已登录 / False=超时未扫。
    """
    # 导航日志：谁在什么时候跳转了页面，留痕备查（用户反馈'扫码就被刷新'）
    def on_nav(frame):
        if frame is page.main_frame:
            log(f"NAV {time.strftime('%H:%M:%S')} url={frame.url[:90]}")
    try:
        page.on("framenavigated", on_nav)
    except Exception:
        pass

    t0 = time.time()
    last_print = 0
    last_expired = False
    while time.time() - t0 < timeout_s:
        try:
            url = page.url
            txt = (page.inner_text("body") or "")[:400]
        except Exception:
            time.sleep(5)
            continue
        if "/login" not in url.split("?")[0] or "退出" in txt:
            log(f"user login detected after {int(time.time() - t0)}s (url={url[:60]})")
            return True
        # 二维码失效 → 只提示一次，绝不自动点刷新（用户要求：他自己点）
        expired = "二维码失效" in txt
        if expired and not last_expired:
            log("QR 已失效 — 不自动刷新；请在 VNC 里点击二维码手动刷新后再扫")
        last_expired = expired
        # 状态打印（每 120 秒一次，避免刷屏）
        now = time.time()
        if now - last_print >= 120:
            log(f"waiting ({int(now - t0)}s) url={url[:40]} QR_expired={expired}")
            last_print = now
        time.sleep(5)
    return False


def current_cons_no(body: str):
    m = re.search(r"用电户号[：:]?\s*(\d+)", body)
    return m.group(1) if m else None


def wait_account_area(page, tries=4, pause=10):
    """等 my95598 账户信息区渲染出来（会话有效但接口慢时余额会先显示 --）。"""
    for _ in range(tries):
        time.sleep(pause)
        body = page.inner_text("body") or ""
        if "用电户号" in body:
            return body
    return page.inner_text("body") or ""


def get_name_map(page) -> dict:
    """在 my95598 页打开'切换用户'下拉，读全部选项 → {cons_no: 名称前缀}。"""
    m = {}
    try:
        page.get_by_text("切换用户").first.click(timeout=15_000)
        time.sleep(4)
        for li in page.query_selector_all(".el-dropdown-menu__item"):
            t = (li.inner_text() or "").strip()  # 形如 "*X:<户号>"
            if ":" in t:
                name, cons = t.rsplit(":", 1)
                m[cons.strip()] = name.strip()
        page.keyboard.press("Escape")
        time.sleep(2)
    except Exception as e:
        log(f"name map failed: {e}")
    return m


def switch_user(page, cons_no: str) -> bool:
    """在 my95598 页点'切换用户'→选含该户号的选项。返回是否切成功（以页面显示为准）。"""
    try:
        page.get_by_text("切换用户").first.click(timeout=15_000)
        time.sleep(4)
        page.get_by_text(f":{cons_no}").last.click(timeout=15_000)
        time.sleep(10)
        return current_cons_no(page.inner_text("body") or "") == cons_no
    except Exception as e:
        log(f"switch_user({cons_no}) failed: {e}")
        return False


def read_balance(body: str):
    m = re.search(r"您的账户余额为[：:]\s*([\d.]+)\s*元", body)
    if not m:
        return None, None
    bal = float(m.group(1))
    m2 = re.search(r"截至\s*(\d{4}-\d{2}-\d{2})", body)
    return bal, (m2.group(1) if m2 else None)


def read_balance_flow(page, cons_no: str):
    """my95598 切户 → 轮询读余额（接口慢时先显示 --）。返回 (balance|None, asof|None)。
    Pi 页面偶发慢/未渲染，整个流程重试 2 次。"""
    for attempt in range(2):
        try:
            page.goto(MY95598_URL, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            log(f"balance goto failed ({e.__class__.__name__}), using current page")
        body = wait_account_area(page)
        if current_cons_no(body) != cons_no:
            if not switch_user(page, cons_no):
                if attempt == 0:
                    log(f"read_balance_flow attempt1 failed for {cons_no}, retrying")
                    continue
                return None, None
        for _ in range(4):  # 最多再等 ~40s 让余额接口回来
            body = page.inner_text("body") or ""
            bal, asof = read_balance(body)
            if bal is not None:
                return bal, asof
            time.sleep(10)
        bal, asof = read_balance(page.inner_text("body") or "")
        if bal is not None:
            return bal, asof
        if attempt == 0:
            log(f"read_balance_flow attempt1 no balance for {cons_no}, retrying")
    return None, None


def select_account_ec(page, name: str):
    """electricityCharge 页：点第一个 el-select（户号选择器，第二个是年份）→ 按名称选户。"""
    page.locator(".el-select").first.click(timeout=20_000)
    time.sleep(3)
    page.get_by_text(name, exact=True).last.click(timeout=15_000)


def read_monthly_yearly(page):
    """electricityCharge 默认 tab（月度电费）：解析月度表 + ul.total 年累计。
    返回 (monthly_rows, yearly)：monthly_rows=[(month, usage, cost)]，yearly=(usage, cost)|None。"""
    monthly_rows = []
    yearly = None
    try:
        data = page.evaluate("""() => {
            const out = {monthly: [], yearly: null};
            for (const t of document.querySelectorAll('table')) {
                for (const tr of t.querySelectorAll('tr')) {
                    const cells = [...tr.querySelectorAll('th,td')].map(c => (c.innerText||'').trim());
                    if (cells.length >= 3 && /^\\d{4}-\\d{2}-01/.test(cells[0])) {
                        out.monthly.push(cells.slice(0, 3));
                    }
                }
            }
            const ul = document.querySelector('ul.total');
            if (ul) {
                const vals = [...ul.querySelectorAll('li span')].map(s => (s.innerText||'').trim());
                if (vals.length >= 2) out.yearly = vals.slice(0, 2);
            }
            return out;
        }""")
        for cells in data.get("monthly", []):
            m = re.match(r"(\d{4}-\d{2})-01", cells[0])
            if not m:
                continue
            usage = re.sub(r"[^\d.]", "", cells[1])
            cost = re.sub(r"[^\d.]", "", cells[2])
            try:
                monthly_rows.append((m.group(1), float(usage) if usage else None,
                                     float(cost) if cost else None))
            except ValueError:
                pass
        y = data.get("yearly")
        if y:
            try:
                yearly = (float(re.sub(r"[^\d.]", "", y[0])),
                          float(re.sub(r"[^\d.]", "", y[1])))
            except ValueError:
                pass
    except Exception as e:
        log(f"read_monthly_yearly failed: {e}")
    return monthly_rows, yearly


def read_daily(page, name: str, cons_no: str):
    """electricityCharge 页自带下拉切户 → 校验用电户号 →（默认 tab 先读月度/年累计）→ '日用电量'标签 → {date: kwh}。
    返回 (daily_dict|None, notes, monthly_rows, yearly)。"""
    try:
        page.goto(EC_URL, wait_until="domcontentloaded", timeout=60_000)
    except Exception as e:
        log(f"ec goto failed ({e.__class__.__name__}), using current page")
    try:
        page.locator(".el-select").first.wait_for(timeout=30_000)
    except Exception:
        return None, ["ec_page_no_select"], [], None
    time.sleep(5)

    shown = ""
    for attempt in range(2):
        try:
            select_account_ec(page, name)
            time.sleep(15)
            shown = current_cons_no(page.inner_text("body") or "") or ""
            if shown == cons_no:
                break
        except Exception as e:
            log(f"ec select attempt {attempt + 1} failed: {e}")
    if shown != cons_no:
        return None, [f"ec_switch_failed(shown={shown})"], [], None

    # 默认 tab 就是月度电费：切'日用电量'标签前先读月度表 + 年累计
    monthly_rows, yearly = read_monthly_yearly(page)

    try:
        page.get_by_text("日用电量", exact=True).first.click(timeout=15_000)
        time.sleep(12)
        # 默认'近7天'覆盖不全本月未结算日 → 切'近30天'（覆盖上月末+本月全部）
        try:
            page.get_by_text("近30天", exact=True).first.click(timeout=8_000)
            time.sleep(12)
        except Exception as e:
            log(f"30day radio click failed (keep 7day): {e}")
    except Exception as e:
        log(f"daily tab click failed: {e}")

    rows = {}
    for tr in page.query_selector_all("table tbody tr"):
        tds = [td.inner_text().strip() for td in tr.query_selector_all("td")]
        # 严格 10 位日期，排除月度表行（'2026-01-01 00:00:00-...'）
        if len(tds) >= 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", tds[0]):
            num = re.sub(r"[^\d.]", "", tds[1])
            try:
                rows[tds[0]] = float(num)
            except ValueError:
                pass
    return (rows or None), [], monthly_rows, yearly


# ---------- 费用计算（余额差值法） ----------

def compute_cost(prev_bal, curr_bal):
    """返回 (cost|None, notes[])。prev/curr 为'当日0点'口径的余额。"""
    if prev_bal is None or curr_bal is None:
        return None, ["no_prev_balance"]
    observed = round(curr_bal - prev_bal, 2)
    notes = []
    if observed < 0:
        cost = round(-observed, 2)
    elif observed == 0:
        cost = 0.0
        notes.append("balance_unchanged")
    else:
        cost = round(RECHARGE - observed, 2)
        notes.append(f"recharge_offset(+{observed:.2f})")
    if cost < 0 or cost > USAGE_MAX * 1.5:
        notes.append(f"ANOMALY(cost={cost})")
    return cost, notes


# ---------- SQLite ----------

import sqlite3  # noqa: E402


def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS daily("
        "date TEXT NOT NULL, cons_no TEXT NOT NULL, label TEXT,"
        " balance REAL, usage_kwh REAL, cost_yuan REAL, notes TEXT,"
        " PRIMARY KEY(date, cons_no))")
    con.execute(
        "CREATE TABLE IF NOT EXISTS monthly("
        "month TEXT NOT NULL, cons_no TEXT NOT NULL, label TEXT,"
        " usage_kwh REAL, cost_yuan REAL, PRIMARY KEY(month, cons_no))")
    con.execute(
        "CREATE TABLE IF NOT EXISTS yearly("
        "year TEXT NOT NULL, cons_no TEXT NOT NULL, label TEXT,"
        " usage_kwh REAL, cost_yuan REAL, PRIMARY KEY(year, cons_no))")
    # daily 表增量列（幂等 ALTER）：阶梯估算单价/估算电费
    cols = {r[1] for r in con.execute("PRAGMA table_info(daily)")}
    if "est_price" not in cols:
        con.execute("ALTER TABLE daily ADD COLUMN est_price REAL")
    if "est_cost_yuan" not in cols:
        con.execute("ALTER TABLE daily ADD COLUMN est_cost_yuan REAL")
    return con


def prev_balance(con, cons_no: str, before_date: str):
    row = con.execute(
        "SELECT date, balance FROM daily WHERE cons_no=? AND date<? AND balance IS NOT NULL"
        " ORDER BY date DESC LIMIT 1", (cons_no, before_date)).fetchone()
    return row  # (date, balance) | None


def write_done_marker(target):
    """记录该目标日已成功抓取（供 21:00 条件补跑判断），并清理旧标记。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cur = DATA_DIR / f".done_{target.isoformat()}"
    for old in DATA_DIR.glob(".done_*"):
        if old != cur:
            try:
                old.unlink()
            except OSError:
                pass
    cur.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))


def upsert(con, rec: dict):
    con.execute(
        "INSERT INTO daily(date, cons_no, label, balance, usage_kwh, cost_yuan, notes, est_price, est_cost_yuan)"
        " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(date, cons_no) DO UPDATE SET"
        " label=excluded.label, balance=excluded.balance, usage_kwh=excluded.usage_kwh,"
        " cost_yuan=excluded.cost_yuan, notes=excluded.notes,"
        " est_price=excluded.est_price, est_cost_yuan=excluded.est_cost_yuan",
        (rec["date"], rec["cons_no"], rec["label"], rec.get("balance"),
         rec.get("usage_kwh"), rec.get("cost_yuan"), ";".join(rec.get("notes", [])),
         rec.get("est_price"), rec.get("est_cost_yuan")))


def upsert_usage(con, date: str, cons_no: str, label: str, usage):
    """只写/更新某天的 usage_kwh，不动 balance/cost（历史日无余额数据）。"""
    con.execute(
        "INSERT INTO daily(date, cons_no, label, usage_kwh) VALUES(?,?,?,?)"
        " ON CONFLICT(date, cons_no) DO UPDATE SET usage_kwh=excluded.usage_kwh",
        (date, cons_no, label, usage))


def upsert_monthly(con, month: str, cons_no: str, label: str, usage, cost):
    con.execute(
        "INSERT INTO monthly(month, cons_no, label, usage_kwh, cost_yuan)"
        " VALUES(?,?,?,?,?) ON CONFLICT(month, cons_no) DO UPDATE SET"
        " label=excluded.label, usage_kwh=excluded.usage_kwh, cost_yuan=excluded.cost_yuan",
        (month, cons_no, label, usage, cost))


def upsert_yearly(con, year: str, cons_no: str, label: str, usage, cost):
    con.execute(
        "INSERT INTO yearly(year, cons_no, label, usage_kwh, cost_yuan)"
        " VALUES(?,?,?,?,?) ON CONFLICT(year, cons_no) DO UPDATE SET"
        " label=excluded.label, usage_kwh=excluded.usage_kwh, cost_yuan=excluded.cost_yuan",
        (year, cons_no, label, usage, cost))


# ---------- 主流程 ----------

def main():
    today = date.today()
    target = today - timedelta(days=1)  # T+1：昨天是最新完整日
    log(f"start, target_day={target}")

    try:
        p, b, page = connect()
    except Exception as e:
        log(f"CDP connect failed: {e}")
        notifier.send_email("【电费监控】常驻浏览器未运行",
                            f"scraper 连不上 CDP({CDP_URL})：{e}\n请检查树莓派 browser_daemon。")
        return 2

    try:
        if not check_login(page):
            shot = str(BASE / "not_logged_in.png")
            try:
                page.screenshot(path=shot)
            except Exception:
                pass
            log("NOT LOGGED IN — session expired")
            notifier.send_email(
                "【电费监控】95598 会话失效，请扫码",
                f"scraper({today}) 检测到未登录。\n请在树莓派 VNC 的常驻浏览器窗口重新扫码登录。",
                attachment_path=shot)
            return 3

        con = db()
        failures = []
        name_map = {}
        for idx, acc in enumerate(CFG["accounts"]):
            cons, label = acc["cons_no"], acc.get("label", "")
            log(f"== {label} {cons}")
            notes = []

            # 1) 余额（my95598）；首个户号顺带抓名称映射备用
            balance, asof = read_balance_flow(page, cons)
            if not name_map:
                page.goto(MY95598_URL, wait_until="domcontentloaded", timeout=60_000)
                body = wait_account_area(page)
                if "切换用户" in body:
                    name_map = get_name_map(page)
            if balance is None:
                notes.append("no_balance")

            # 2) 昨日用电量（electricityCharge 自带下拉）
            name = acc.get("name") or name_map.get(cons, "")
            usage = None
            if not name:
                notes.append(f"no_name_for_ec_select({cons})")
            else:
                daily, dnotes = read_daily(page, name, cons)
                notes.extend(dnotes)
                if daily is not None:
                    usage = daily.get(target.isoformat())
                    if usage is None:
                        notes.append(f"no_daily_row({target})")

            # 3) prev 余额 → 日电费（余额差值法）
            prev_bal, gap_note = None, ""
            prow = prev_balance(con, cons, target.isoformat())
            if prow:
                prev_bal = float(prow[1])
                expected_prev = (target - timedelta(days=1)).isoformat()
                if prow[0] != expected_prev:
                    gap_note = f"gap(prev={prow[0]})"
                    notes.append(gap_note)

            cost, cnotes = compute_cost(prev_bal, balance)
            notes.extend(cnotes)

            upsert(con, {
                "date": target.isoformat(),
                "cons_no": cons,
                "label": label,
                "balance": balance,
                "usage_kwh": usage,
                "cost_yuan": cost,
                "notes": notes,
            })
            con.commit()
            log(f"   balance={balance}(asof {asof}) usage={usage}kWh cost={cost}元 notes={'/'.join(notes)}")

            if balance is None and usage is None:
                if idx == 0:
                    # 首个户号彻底失败 → 基本是系统性问题（会话失效/风控），后续户号必挂，直接中止+邮件
                    log(f"!! first account {label} failed entirely — aborting run")
                    con.close()
                    notifier.send_email(
                        "【电费监控】数据读取失败（首个户号即异常，已中止）",
                        f"{today} 首个户号 {label}/{cons}：余额和日电量均未读到。\n"
                        f"通常是会话失效或风控。请在树莓派 VNC 常驻浏览器重新扫码；\n"
                        f"21:00 补跑 cron 会自动重试（若已过点可手动运行 scraper.py）。")
                    return 4
                failures.append(label)

        con.close()
        if failures:
            notifier.send_email("【电费监控】部分户号读取失败", f"{today}: 失败户号 {failures}")
            return 4
        write_done_marker(target)
        log(f"done ✓ target={target}")
        return 0
    finally:
        try:
            b.close()  # 只断开 CDP 连接，不关浏览器（常驻进程不受影响）
        except Exception:
            pass
        p.stop()


if __name__ == "__main__":
    sys.exit(main())
