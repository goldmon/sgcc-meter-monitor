"""列出手机号下绑定的全部户号，方便确认哪个是「充电桩」的。

用法：
    python list_accounts.py            # 读 config.json（或环境变量），真实登录
    python list_accounts.py --mock     # 用 Mock 演示输出格式

输出每个户号的：户号(cons_no)、用电地址、账户类型、省份码。
把充电桩那个户号填进 config.json 的 credentials.cons_no 即可。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

# allow running from the project root without install
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dianfei.config import DianFeiConfig
from dianfei.datasource import MockStateGridDataSource


def _load_config() -> DianFeiConfig:
    cfg_path = Path(__file__).resolve().parent / "config.json"
    if cfg_path.exists():
        return DianFeiConfig.from_json(cfg_path)
    return DianFeiConfig.from_env()


def main() -> int:
    use_mock = "--mock" in sys.argv
    if use_mock:
        ds = MockStateGridDataSource()
        ds.login()
        accounts = ds.list_accounts()
        source = "MOCK"
    else:
        cfg = _load_config()
        missing = cfg.credentials.missing_required()
        if missing:
            print(f"缺少配置: {missing}。请编辑 config.json 或用环境变量 DIANFEI_PHONE/DIANFEI_PASSWORD。")
            return 2
        try:
            from dianfei.sgcc_client import SgccAppClient
        except Exception as e:  # missing deps
            print(f"无法加载真实客户端: {e}")
            print("真实模式需要: pip install requests gmssl cryptography")
            return 3
        client = SgccAppClient(
            cfg.credentials.phone, cfg.credentials.password,
            cons_no=cfg.credentials.cons_no,
            province_code=cfg.credentials.province_code,
            session_path=str(Path(cfg.data_dir) / "session.json"),
        )
        try:
            client.login()
            accounts = client.list_accounts()
        except Exception as e:
            print(f"登录/获取户号失败: {e}")
            return 4
        source = "REAL"

    print(f"\n[{source}] 手机号下共 {len(accounts)} 个户号：\n")
    print(f"  {'#':<3}{'户号(cons_no)':<24}{'账户类型':<10}{'省份码':<10}用电地址")
    print("  " + "-" * 80)
    for i, a in enumerate(accounts, 1):
        print(f"  {i:<3}{a.cons_no:<24}{a.cons_type:<10}{a.pro_no:<10}{a.elec_addr}")
    print("\n→ 找到「充电桩」对应的户号，填入 config.json 的 credentials.cons_no。")
    print("  （充电桩户号通常地址为充电桩安装处，或可在网上国网App按户号名称辨认。）")
    return 0


if __name__ == "__main__":
    sys.exit(main())