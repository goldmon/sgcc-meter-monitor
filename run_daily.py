"""生产入口：读取 config.json，构建数据源，运行当日核算。

用法：
    python run_daily.py        # 跑一次（核算"昨日"）
建议配合系统定时任务（如每天 22:00）执行。

退出码：0 成功 / 2 配置缺失 / 3 依赖缺失 / 4 运行异常
"""
from __future__ import annotations

import logging
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from dianfei import DianFeiConfig, CsvStore, CostEngine, Runner, BalanceState

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def main() -> int:
    cfg_path = Path(__file__).resolve().parent / "config.json"
    if not cfg_path.exists():
        print("未找到 config.json。请复制 config.example.json 为 config.json 并填写账号信息。")
        return 2
    cfg = DianFeiConfig.from_json(cfg_path)

    miss = cfg.credentials.missing_required()
    if miss:
        print(f"缺少配置: {miss}。请编辑 config.json。")
        return 2

    if cfg.business.use_mock:
        print("注意: use_mock=true，使用 Mock 数据源（仅供测试）。正式使用请改为 false。")
        from dianfei import MockStateGridDataSource
        ds = MockStateGridDataSource()
    else:
        try:
            from dianfei.sgcc_client import SgccAppClient
        except Exception as e:  # missing deps
            print(f"无法加载真实客户端: {e}")
            print("真实模式需要: pip install requests gmssl cryptography")
            return 3
        ds = SgccAppClient(
            cfg.credentials.phone, cfg.credentials.password,
            cons_no=cfg.credentials.cons_no,
            province_code=cfg.credentials.province_code,
            session_path=str(Path(cfg.data_dir) / "session.json"),
        )

    store = CsvStore(cfg.resolved_csv_path())
    engine = CostEngine(cfg.business)
    bstate = BalanceState(Path(cfg.data_dir) / "balance_state.json")
    runner = Runner(cfg, ds, store, engine, bstate)

    try:
        rec = runner.run(date.today())
    except Exception as e:
        logging.getLogger("dianfei").exception("run failed: %s", e)
        return 4

    if rec:
        print(f"已记录 {rec.day}: 度数={rec.usage_kwh} 电费={rec.cost} 来源={rec.cost_source} "
              f"异常={rec.anomaly_flag} {rec.notes}")
    else:
        print("今日未生成记录（详见日志/告警）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())