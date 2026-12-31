#!/usr/bin/env python3
"""viewer.py — 家充电费监控网页查看器。
GET http://<PI_IP>:8090/                全部明细（默认近30天）
GET /?days=90                           指定天数
数据源: <data_dir>/dianfei.db (scraper.py 每晚写入)
纯标准库，无依赖。
"""
import html
import json
import os
import sqlite3
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
DB_PATH = os.path.join(CFG.get("data_dir", os.path.join(BASE, "data")), "dianfei.db")
PORT = int(CFG.get("viewer_port", 8090))

CSS = """
body{font-family:system-ui,-apple-system,'Microsoft YaHei',sans-serif;margin:0;background:#f5f6fa;color:#222}
.wrap{max-width:760px;margin:0 auto;padding:14px}
h1{font-size:20px;margin:8px 0}
.cards{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}
.card{background:#fff;border-radius:10px;padding:12px 16px;box-shadow:0 1px 3px rgba(0,0,0,.08);min-width:150px;flex:1}
.card .t{font-size:13px;color:#777}
.card .v{font-size:22px;font-weight:600;margin-top:4px}
.card .s{font-size:12px;color:#999;margin-top:2px}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 1px 3px rgba(0,0,0,.08)}
th,td{padding:8px 10px;text-align:right;font-size:14px;border-bottom:1px solid #eee}
th:first-child,td:first-child{text-align:left}
th{background:#2c3e50;color:#fff;font-weight:500}
tr.bad td{background:#fdecea}
.note{color:#c0392b;font-size:12px}
.mut{color:#aaa}
footer{margin:14px 0;text-align:center;font-size:12px;color:#999}
.tabs{margin:0 0 12px}
.tab{display:inline-block;padding:5px 14px;margin-right:6px;border-radius:16px;background:#fff;color:#555;text-decoration:none;font-size:13px;box-shadow:0 1px 2px rgba(0,0,0,.06)}
.tab.on{background:#2c3e50;color:#fff}
"""


def fetch_yearly():
    """每户最新一年的累计电量/电费。返回 {cons_no: (year, usage, cost)}。"""
    try:
        con = sqlite3.connect(DB_PATH)
        rows = con.execute(
            "SELECT year, cons_no, usage_kwh, cost_yuan FROM yearly"
            " ORDER BY year DESC").fetchall()
        con.close()
    except sqlite3.OperationalError:
        return {}
    out = {}
    for year, cno, usage, cost in rows:
        if cno not in out:
            out[cno] = (year, usage, cost)
    return out


def fetch_extras():
    """未结算期（月度表最大月之后）的日用电量/日电费累计。
    返回 (extras, cutoff, max_usage_date)：extras={cons: {usage, cost, has_usage, has_cost}}。"""
    try:
        con = sqlite3.connect(DB_PATH)
        mm = con.execute("SELECT MAX(month) FROM monthly").fetchone()[0]
        if not mm:
            con.close()
            return {}, None, None
        y, m = (int(x) for x in mm.split("-"))
        m += 1
        if m > 12:
            m, y = 1, y + 1
        cutoff = f"{y:04d}-{m:02d}-01"
        extras = {}
        for cno, usage, cost in con.execute(
                "SELECT cons_no, usage_kwh, cost_yuan FROM daily WHERE date >= ?",
                (cutoff,)):
            e = extras.setdefault(cno, {"usage": 0.0, "cost": 0.0,
                                        "has_usage": False, "has_cost": False})
            if usage is not None:
                e["usage"] += usage
                e["has_usage"] = True
            if cost is not None:
                e["cost"] += cost
                e["has_cost"] = True
        maxd = con.execute(
            "SELECT MAX(date) FROM daily WHERE usage_kwh IS NOT NULL").fetchone()[0]
        con.close()
        return extras, cutoff, maxd
    except sqlite3.OperationalError:
        return {}, None, None


def tier_marginal_cost(base_usage, base_cost, add):
    """阶梯电价边际成本：从年累计 base_usage 度再增加 add 度的电费增量。
    跨档时按各档单价分段计价。"""
    tp = CFG.get("tiered_pricing", {})
    t1 = float(tp.get("tier1_max", 2520))
    p1 = float(tp.get("tier1_price", 0.5469))
    t2 = float(tp.get("tier2_max", 4800))
    p2 = float(tp.get("tier2_price", 0.5969))
    p3 = float(tp.get("tier3_price", 0.8469))
    rem, cost = add, 0.0
    take = min(rem, max(0.0, t1 - base_usage)); cost += take * p1; rem -= take
    take = min(rem, max(0.0, t2 - max(base_usage, t1))); cost += take * p2; rem -= take
    cost += rem * p3
    return base_cost + cost


def tier_info(usage):
    """住宅阶梯：返回当前档提示文本（如'距二档还 65 度'）。usage 为 None 返回 ''。"""
    tp = CFG.get("tiered_pricing", {})
    if not tp or usage is None:
        return ""
    t1 = float(tp.get("tier1_max", 2520))
    t2 = float(tp.get("tier2_max", 4800))
    if usage <= t1:
        return f'一档 · 距二档还 <b>{t1 - usage:.0f}</b> 度'
    if usage <= t2:
        return f'二档 · 距三档还 <b>{t2 - usage:.0f}</b> 度'
    return "三档"


def fetch(days, cons=None):
    con = sqlite3.connect(DB_PATH)
    since = (date.today() - timedelta(days=days)).isoformat()
    sql = ("SELECT date, cons_no, label, balance, usage_kwh, cost_yuan, notes"
           " FROM daily WHERE date >= ?")
    args = [since]
    if cons:
        sql += " AND cons_no = ?"
        args.append(cons)
    sql += " ORDER BY date DESC, cons_no"
    rows = con.execute(sql, args).fetchall()
    # 每户最新一条（用于顶部卡片）
    latest = {}
    for r in rows:
        if r[1] not in latest:
            latest[r[1]] = r
    con.close()
    return rows, latest


def render(days, cons=None):
    try:
        rows, latest = fetch(days, cons)
    except sqlite3.OperationalError as e:  # db 不存在等
        rows, latest = [], {}
        err_note = f"（数据库暂无数据：{e}）"
    else:
        err_note = ""

    # 户号筛选栏
    accounts = CFG.get("accounts", [])
    tabs = ['<a class="tab" href="?days=%d">全部</a>' % days]
    for a in accounts:
        active = ' class="tab on"' if cons == a["cons_no"] else ' class="tab"'
        tabs.append(f'<a{active} href="?days={days}&cons={a["cons_no"]}">{html.escape(a.get("label") or a["cons_no"][-4:])}</a>')
    tabbar = '<div class="tabs">' + "".join(tabs) + "</div>"

    yearly = fetch_yearly()
    extras, cutoff, maxd = fetch_extras()
    tariff_of = {a["cons_no"]: a.get("tariff") for a in accounts}
    # 年累计口径 = 截至 cutoff 前一日所在月末（如 cutoff=2026-12-01 → '至2026-11月末'）
    year_asof = ""
    if cutoff:
        try:
            year_asof = "至" + (date.fromisoformat(cutoff) - timedelta(days=1)).isoformat()[:7] + "月末"
        except ValueError:
            pass
    cards = []
    shown_cons = [cons] if cons else [a["cons_no"] for a in accounts]
    for c in shown_cons:
        y = yearly.get(c)
        rec = latest.get(c)
        label = rec[2] if rec else ""
        if not label:
            label = c[-4:]
        if not rec and not y:
            continue
        bal = rec[3] if rec else None
        usage = rec[4] if rec else None
        cost = rec[5] if rec else None
        tier = tier_info(y[1]) if (y and tariff_of.get(c) == "tiered") else ""
        year_line = ""
        if y:
            year_line = (f'<div class="s" style="margin-top:6px;border-top:1px dashed #eee;padding-top:6px">'
                         f'{y[0]}年累计{year_asof} <b>{y[1] if y[1] is not None else "—"}</b> 度 · '
                         f'{y[2] if y[2] is not None else "—"} 元' +
                         (f'<br>{tier}' if tier else '') + '</div>')
        # 最新用电量/金额 = 年累计 + 未结算期日数据
        e = extras.get(c)
        if y and y[1] is not None and e and e["has_usage"]:
            latest_usage = round(y[1] + e["usage"], 1)
            if tariff_of.get(c) == "tiered" and y[2] is not None:
                latest_cost = round(tier_marginal_cost(y[1], y[2], e["usage"]), 2)
            elif e["has_cost"]:
                latest_cost = round((y[2] or 0) + e["cost"], 2)
            else:
                latest_cost = None
            year_line += (f'<div class="s" style="margin-top:4px;color:#2c3e50">'
                          f'最新用电量 <b>{latest_usage}</b> 度 · 最新金额 '
                          f'<b>{latest_cost if latest_cost is not None else "—"}</b> 元'
                          f'<br><span style="color:#999">（含未结算日，截至 {maxd or "?"}）</span></div>')
        cards.append(
            f'<div class="card"><div class="t">{html.escape(label or cno)}</div>'
            f'<div class="v">{cost if cost is not None else "—"} 元</div>'
            f'<div class="s">昨日 {usage if usage is not None else "—"} kWh · '
            f'余额 {bal if bal is not None else "—"}</div>{year_line}</div>')

    trs = []
    for d, cno, label, bal, usage, cost, notes in rows:
        # 只标真异常；no_daily_row/no_prev_balance/no_balance 是过渡态不标红
        bad = bool(notes and ("ANOMALY" in notes or "gap(" in notes
                              or "switch_failed" in notes or "no_select" in notes))
        cls = ' class="bad"' if bad else ""
        trs.append(
            f"<tr{cls}><td>{d}</td><td>{html.escape(label or '')} {cno[-4:]}</td>"
            f"<td>{bal if bal is not None else '<span class=mut>—</span>'}</td>"
            f"<td>{usage if usage is not None else '<span class=mut>—</span>'}</td>"
            f"<td><b>{cost if cost is not None else '<span class=mut>—</span>'}</b></td>"
            f"<td>{('<span class=note>'+html.escape(notes)+'</span>') if notes else ''}</td></tr>")

    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>家充电费监控</title><style>{CSS}</style></head><body><div class="wrap">
<h1>⚡ 家充电费监控 <span style="font-size:13px;color:#999">（近{days}天 · T+1）</span></h1>
{tabbar}
<div class="cards">{"".join(cards) or '<div class="card" style="color:#999">暂无卡片数据</div>'}</div>
<table><tr><th>日期</th><th>户号</th><th>余额(元)</th><th>昨日电量(kWh)</th><th>日电费(元)</th><th>备注</th></tr>
{"".join(trs) or f'<tr><td colspan="6" style="text-align:center;color:#999">暂无数据 {err_note}</td></tr>'}
</table>
<footer>数据来源：国网 95598（树莓派桌面入口手动采集）· <a href="?days=30">30天</a>/<a href="?days=90">90天</a>/<a href="?days=365">1年</a></footer>
</div></body></html>"""


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        try:
            days = max(1, min(int(q.get("days", ["30"])[0]), 730))
        except ValueError:
            days = 30
        cons = (q.get("cons", [""])[0] or "").strip() or None
        body = render(days, cons).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # 安静点
        pass


if __name__ == "__main__":
    print(f"viewer listening on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
