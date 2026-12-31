"""离线演示：用 Mock 数据源模拟连续多日的每日运行。

不需要任何账号/网络。展示整条流水线：
  登录 -> 取日用电量(thisAmt) + 余额 -> 计算日电费 -> 落 CSV -> 异常标记 -> 月度对账

运行：  python run_demo.py
"""
from __future__ import annotations

import logging
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

# Windows 控制台默认 GBK，强制 UTF-8 以正确输出中文/符号
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from dianfei import (
    DianFeiConfig, Credentials, BusinessConfig, MockStateGridDataSource,
    CsvStore, CostEngine, Runner, BalanceState,
)

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="dianfei_demo_"))
    start = date(2025, 11, 1)
    anomaly_day = start + timedelta(days=6)   # 注入一个 thisAmt 失真的日子

    mock = MockStateGridDataSource(start_date=start, anomaly_day=anomaly_day)
    cfg = DianFeiConfig(
        credentials=Credentials(phone="demo"),
        business=BusinessConfig(use_mock=True),
        data_dir=str(tmp),
    )
    store = CsvStore(cfg.resolved_csv_path())
    engine = CostEngine(cfg.business)
    bstate = BalanceState(Path(tmp) / "balance_state.json")
    runner = Runner(cfg, mock, store, engine, bstate)

    print(f"演示数据目录: {tmp}")
    print(f"模拟自 {start + timedelta(days=1)} 起的每日运行（充电 00:00-08:00，余额 T+1 结算）\n")
    print(f"{'运行日':<12}{'记录日':<12}{'度数':>7}{'电费':>8}  {'来源':<12}{'余额':>8}{'差值':>8}  标记")
    print("-" * 92)

    run_day = start + timedelta(days=1)
    for _ in range(10):
        mock.today = run_day
        rec = runner.run(run_day)
        if rec:
            flags = []
            if rec.recharge_detected:
                flags.append("充值")
            if rec.settlement_flag:
                flags.append("结算窗口")
            if rec.anomaly_flag:
                flags.append("异常!")
            usage = f"{rec.usage_kwh:.1f}" if rec.usage_kwh is not None else "-"
            cost = f"{rec.cost:.2f}" if rec.cost is not None else "-"
            bal = f"{rec.balance:.2f}" if rec.balance is not None else "-"
            delta = f"{rec.balance_delta:+.2f}" if rec.balance_delta is not None else "-"
            print(f"{run_day.isoformat():<12}{rec.day.isoformat():<12}{usage:>7}{cost:>8}  "
                  f"{rec.cost_source:<12}{bal:>8}{delta:>8}  {'/'.join(flags)}")
            if rec.notes:
                print(f"{'':<12}{'':<12}└─ notes: {rec.notes}")
        run_day += timedelta(days=1)

    print("\n--- CSV 内容 (daily_records.csv) ---")
    for row in store.all_rows():
        print(row)

    print("\n--- 月度对账 (2025-11)：每日差值加总 vs 国网月账单 ---")
    bills = mock.query_monthly_bills(mock.accounts[0], 2025)
    official = next((b.charge for b in bills if b.month == date(2025, 11, 1)), None)
    result = runner.reconcile_month(2025, 11, official)
    for k, v in result.items():
        print(f"  {k}: {v}")
    print("\n说明：第 7 天注入的异常(thisAmt 失真)被交叉验证标记；"
          "月初结算窗口日(1-5号)被打标；余额差与 thisAmt 相互印证。")


if __name__ == "__main__":
    main()