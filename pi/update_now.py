#!/usr/bin/env python3
"""update_now.py — 桌面双击入口：手动刷新数据入库。

流程（替代 20:45/21:00 cron，全部手动）：
  1. CDP 连入常驻浏览器（browser_daemon.py）
  2. 已登录 → 直接抓取入库；未登录/会话失效 → 清会话打开二维码页，
     等用户在 VNC 扫码（最多 30 分钟，每 10 秒打印进度）
  3. 登录成功后抓取三户余额 + 昨日用电量 → 余额差值算日电费 → 入库
  4. 失败发邮件提醒（可选 --no-mail）

用法：
  桌面双击"电费监控-刷新数据.desktop"（内部调用本脚本）
  或 ssh pi@<PI_IP> 'cd ~/dianfei && ./venv/bin/python update_now.py'
"""
import argparse
import fcntl
import sys
import time
from datetime import date, timedelta

sys.path.insert(0, "/home/pi/dianfei")
import notifier  # noqa: E402
from scraper import (connect, check_login, wait_user_login, db, prev_balance,
                     compute_cost, upsert, upsert_monthly, upsert_yearly,
                     upsert_usage, write_done_marker, log, tier_price, tier_marginal,
                     read_balance_flow, read_daily, current_cons_no,
                     wait_account_area, get_name_map,
                     CFG, MY95598_URL, EC_URL, LOGIN_URL, CDP_URL)


def scrape_all(page, mail, dry=False):
    """抓取三户并入库。dry=True 只读不写库（灰度测试）。返回 0=全部成功 / 4=部分失败 / 2=连接失败。"""
    today = date.today()
    target = today - timedelta(days=1)
    log(f"scrape_all start, target_day={target}" + (" [DRY-RUN]" if dry else ""))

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

        # 2) 昨日用电量 + 月度/年累计（electricityCharge 自带下拉）
        name = acc.get("name") or name_map.get(cons, "")
        usage = None
        yearly = None
        if not name:
            notes.append(f"no_name_for_ec_select({cons})")
        else:
            daily, dnotes, monthly_rows, yearly = read_daily(page, name, cons)
            notes.extend(dnotes)
            if daily is not None:
                usage = daily.get(target.isoformat())
                if usage is None:
                    notes.append(f"no_daily_row({target})")
                # 近30天全部日行入库（只写 usage，不动 balance/cost）
                if not dry:
                    for d, kwh in daily.items():
                        upsert_usage(con, d, cons, label, kwh)
                    con.commit()
            # 月度表 + 年累计入库
            year_str = target.isoformat()[:4]
            for month, m_usage, m_cost in monthly_rows:
                if not dry:
                    upsert_monthly(con, month, cons, label, m_usage, m_cost)
            if yearly is not None:
                if not dry:
                    upsert_yearly(con, year_str, cons, label, yearly[0], yearly[1])
                log(f"   year {year_str} cumulative: usage={yearly[0]}度 cost={yearly[1]}元")

        # 3) prev 余额 → 日电费（余额差值法）
        prev_bal, _ = None, ""
        prow = prev_balance(con, cons, target.isoformat())
        if prow:
            prev_bal = float(prow[1])
        cost, cnotes = compute_cost(prev_bal, balance)
        notes.extend(cnotes)

        # 阶梯电价估算（仅 tiered 户）：定档口径 = 年结算累计 + 目标日之前的未结算日电量
        est_price = est_cost = None
        if acc.get("tariff") == "tiered" and yearly is not None and usage is not None:
            cutoff = None
            if monthly_rows:
                mm = max(m for m, _, _ in monthly_rows)
                yy, mo = (int(x) for x in mm.split("-"))
                mo += 1
                if mo > 12:
                    mo, yy = 1, yy + 1
                cutoff = f"{yy:04d}-{mo:02d}-01"
            pre = yearly[0]
            if cutoff and daily:
                pre += sum(u for d, u in daily.items()
                           if cutoff <= d < target.isoformat() and u is not None)
            est_price = tier_price(pre)
            if est_price is not None:
                est_cost = tier_marginal(pre, usage)
                notes.append(f"est_price={est_price}")

        if dry:
            log(f"   [dry-run] would upsert {target} {cons} balance={balance} usage={usage} cost={cost} est={est_cost} notes={'/'.join(notes)}")
        else:
            upsert(con, {
                "date": target.isoformat(), "cons_no": cons, "label": label,
                "balance": balance, "usage_kwh": usage, "cost_yuan": cost,
                "notes": notes, "est_price": est_price, "est_cost_yuan": est_cost,
            })
            con.commit()
            log(f"   balance={balance}(asof {asof}) usage={usage}kWh cost={cost}元 est_cost={est_cost}元 notes={'/'.join(notes)}")

        if balance is None and usage is None:
            if idx == 0:
                log(f"!! first account {label} failed entirely — aborting")
                con.close()
                if mail:
                    notifier.send_email(
                        "【电费监控】数据读取失败（首个户号即异常，已中止）",
                        f"{today} 首个户号 {label}/{cons}：余额和日电量均未读到。\n"
                        f"通常是会话失效或风控。请重新运行桌面入口（会自动引导扫码）。")
                return 4
            failures.append(label)

    con.close()
    if failures:
        if mail:
            notifier.send_email("【电费监控】部分户号读取失败", f"{today}: 失败户号 {failures}")
        return 4
    if not dry:
        write_done_marker(target)
    log(f"scrape_all done ✓ target={target}" + (" [DRY-RUN]" if dry else ""))
    return 0


LOCK_FH = None  # 全局持有 flock 句柄，防 GC 释放


def close_browser():
    """闭环收尾：抓取完成后关闭浏览器。
    run_daemon.sh 循环 + browser_daemon + Chromium 一起停（只杀 daemon 的话
    循环会 5 秒后把它重新拉起来）。"""
    import subprocess
    for pat in ("[r]un_daemon.sh", "[b]rowser_daemon.py", "[c]hromium"):
        subprocess.run(["pkill", "-f", pat], capture_output=True)
    log("browser closed (closed-loop done)")


def ensure_browser(max_wait=150):
    """CDP 连不上时自愈（桌面点图标报'常驻浏览器未运行'的修复）：
    僵尸 daemon（进程在但 Chromium 死）→ 杀掉 → 拉起 run_daemon.sh → 轮询等 CDP。"""
    import subprocess
    log("CDP dead — clearing zombie daemon/chromium ...")
    has_loop = bool(subprocess.run(
        ["pgrep", "-f", "[r]un_daemon.sh"], capture_output=True).stdout.strip())
    subprocess.run(["pkill", "-f", "[b]rowser_daemon.py"], capture_output=True)
    subprocess.run(["pkill", "-f", "[c]hromium"], capture_output=True)
    time.sleep(2)
    if not has_loop:
        subprocess.Popen(
            ["setsid", "nohup", "/home/pi/dianfei/run_daemon.sh"],
            cwd="/home/pi/dianfei",
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        log("run_daemon.sh launched — waiting for CDP ready ...")
    else:
        log("run_daemon.sh loop already alive — it will restart the daemon; waiting ...")
    for i in range(max_wait // 5):
        time.sleep(5)
        try:
            p, b, page = connect()
            b.close()
            p.stop()
            log(f"CDP ready after {(i + 1) * 5}s")
            return True
        except Exception:
            if (i + 1) % 6 == 0:
                log(f"still waiting for CDP ... ({(i + 1) * 5}s)")
    return False


def open_qr(page):
    """打开/重置二维码登录页。"""
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
    time.sleep(5)
    try:
        page.evaluate("() => { localStorage.clear(); sessionStorage.clear(); }")
    except Exception:
        pass
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
    time.sleep(5)


def main():
    global LOCK_FH
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-mail", action="store_true", help="失败时不发邮件")
    ap.add_argument("--dry-run", action="store_true", help="灰度测试：只读数据不写库、不写标记、不发邮件")
    ap.add_argument("--once", action="store_true", help="单次模式：不等待扫码，未登录直接退出")
    args = ap.parse_args()
    mail = not args.no_mail and not args.dry_run
    dry = args.dry_run
    t0 = date.today()

    # 单实例锁：第二次双击桌面入口直接退出，绝不把第一个实例的二维码页踢掉
    LOCK_FH = open("/tmp/dianfei_update.lock", "w+")
    try:
        fcntl.flock(LOCK_FH, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("已有另一个刷新实例在运行 — 请在已有窗口里扫码，勿再双击桌面入口")
        return 5

    try:
        p, b, page = connect()
    except Exception as e:
        log(f"CDP connect failed: {e} — self-healing ...")
        if not ensure_browser():
            if mail:
                notifier.send_email("【电费监控】常驻浏览器未运行",
                                    f"update_now 连不上 CDP({CDP_URL})：{e}\n"
                                    f"已尝试自愈（杀僵尸+重启 daemon）仍失败，请 ssh 检查 browser_daemon。")
            return 2
        try:
            p, b, page = connect()
        except Exception as e:
            log(f"CDP still failed after relaunch: {e}")
            if mail:
                notifier.send_email("【电费监控】常驻浏览器未运行",
                                    f"update_now 重启 daemon 后仍连不上 CDP：{e}")
            return 2

    try:
        # 已登录 → 直接抓；未登录 → 清会话开二维码等用户扫码
        if not check_login(page):
            if args.once:
                log("not logged in, --once mode: exiting without waiting for scan")
                return 3
            # 标签页已在登录页（用户可能正扫着）→ 不再重开二维码清掉他的码；
            # 只在标签页不在登录页时才打开二维码
            if "/login" not in page.url.split("?")[0]:
                log("opening QR page, waiting for user scan ...")
                open_qr(page)
            else:
                log("tab already on login page — waiting for user scan (not touching it)")
            # 检测到扫码就直接进抓取；不再二次校验/重开二维码（避免把扫码成功的用户踢回登录页）
            if not wait_user_login(page):
                log("TIMEOUT waiting for QR scan (30 min)")
                if mail:
                    notifier.send_email("【电费监控】等待扫码超时（30分钟）",
                                        f"{t0} 桌面入口已打开二维码页但 30 分钟内无人扫码，已退出。请重新双击桌面入口。")
                return 3
            time.sleep(8)  # 等 SPA 会话落地
            log("login detected — proceeding to scrape")
        else:
            log("already logged in — scraping ...")

        return scrape_all(page, mail, dry=dry)
    finally:
        # 闭环：无论成功/超时/异常，结束都关浏览器（下次双击重新拉起）
        try:
            b.close()  # 只断开 CDP 连接
        except Exception:
            pass
        p.stop()
        close_browser()


if __name__ == "__main__":
    sys.exit(main())
