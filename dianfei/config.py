"""Configuration for the dianfei package.

Credentials vs. business parameters are separated so the file is easy to merge
into an existing program:

  * credentials  — 网上国网 login (phone + password). The 户号 (cons_no) and
                   province code are OPTIONAL: if omitted they are auto-discovered
                   from the login response (powerUserList). For the Shandong grid,
                   set `province_code` if you know it, otherwise leave blank.
  * business     — recharge amount, settlement window, sampling time, which cost
                   method to prefer, anomaly thresholds.

Load from a JSON file or build programmatically. Secrets can also come from
environment variables (see `from_env`) so you don't have to commit them.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, List, Optional

from .errors import ConfigError


# ---------------------------------------------------------------------------
# credentials
# ---------------------------------------------------------------------------
@dataclass
class Credentials:
    phone: str = ""                 # 网上国网 registered mobile
    password: str = ""              # plaintext; hashed to MD5 at login time
    cons_no: Optional[str] = None   # 独立电表户号; None = auto-discover & use first
    province_code: Optional[str] = None  # 山东省份码; None = auto-discover

    def missing_required(self) -> List[str]:
        miss = []
        if not self.phone:
            miss.append("phone")
        if not self.password:
            miss.append("password")
        return miss


# ---------------------------------------------------------------------------
# business parameters
# ---------------------------------------------------------------------------
@dataclass
class BusinessConfig:
    # auto-recharge amount (元). User said fixed 50. Used to correct balance deltas.
    recharge_amount: float = 50.0

    # month-start settlement window: day-of-month numbers that are "settlement
    # sensitive" (账单出账/退补 may distort the daily figure). Shandong's exact
    # 出账日 should be confirmed; default 1-5.
    settlement_days: List[int] = field(default_factory=lambda: [1, 2, 3, 4, 5])

    # which cost method to prefer:
    #   "this_amt"        -> use SGCC daily-charge field directly (preferred)
    #   "balance_delta"   -> compute from balance difference
    #   "auto"            -> use this_amt when present, else balance_delta
    cost_method: str = "auto"

    # anomaly thresholds for the daily cost (元). Outside [min, max] -> flag.
    cost_min: float = 0.0
    cost_max: float = 200.0
    # a single charge beyond this many kWh is physically unlikely for a 7kW pile
    usage_max_kwh: float = 100.0

    # data-source selection
    use_mock: bool = True           # True = offline demo; False = real SGCC client

    def validate(self) -> None:
        if self.cost_method not in ("this_amt", "balance_delta", "auto"):
            raise ConfigError(f"invalid cost_method: {self.cost_method}")
        if self.cost_max < self.cost_min:
            raise ConfigError("cost_max must be >= cost_min")


# ---------------------------------------------------------------------------
# top-level config
# ---------------------------------------------------------------------------
@dataclass
class DianFeiConfig:
    credentials: Credentials = field(default_factory=Credentials)
    business: BusinessConfig = field(default_factory=BusinessConfig)
    data_dir: str = "./data"        # where CSV / logs / cached session live
    csv_path: Optional[str] = None  # explicit CSV path (overrides data_dir default)

    def resolved_csv_path(self) -> Path:
        if self.csv_path:
            return Path(self.csv_path)
        return Path(self.data_dir) / "daily_records.csv"

    # -- construction helpers ------------------------------------------------
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DianFeiConfig":
        try:
            cred = Credentials(**(data.get("credentials") or {}))
            biz = BusinessConfig(**(data.get("business") or {}))
            top = {k: v for k, v in data.items() if k not in ("credentials", "business")}
            cfg = cls(credentials=cred, business=biz, **top)
        except TypeError as e:
            raise ConfigError(f"bad config structure: {e}") from e
        cfg.business.validate()
        return cfg

    @classmethod
    def from_json(cls, path: str | Path) -> "DianFeiConfig":
        p = Path(path)
        if not p.exists():
            raise ConfigError(f"config file not found: {p}")
        return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))

    @classmethod
    def from_env(cls) -> "DianFeiConfig":
        """Build a config from environment variables (secrets-friendly).

        DIANFEI_PHONE, DIANFEI_PASSWORD, DIANFEI_CONS_NO, DIANFEI_PROVINCE_CODE,
        DIANFEI_USE_MOCK (1/0), DIANFEI_DATA_DIR
        """
        _v = os.getenv("DIANFEI_PASSWORD", "")
        cred = Credentials(**{
            "phone": os.getenv("DIANFEI_PHONE", ""),
            "password": _v,
            "cons_no": os.getenv("DIANFEI_CONS_NO") or None,
            "province_code": os.getenv("DIANFEI_PROVINCE_CODE") or None,
        })
        biz = BusinessConfig(use_mock=os.getenv("DIANFEI_USE_MOCK", "1") != "0")
        cfg = cls(credentials=cred, business=biz,
                  data_dir=os.getenv("DIANFEI_DATA_DIR", "./data"))
        cfg.business.validate()
        return cfg

    def to_dict(self) -> dict:
        d = asdict(self)
        # never serialize the password
        if d.get("credentials"):
            d["credentials"]["password"] = "***" if self.credentials.password else ""
        return d