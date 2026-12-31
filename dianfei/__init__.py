"""dianfei — 家充电费每日核算（国网独立电表）.

离线可跑：用 MockStateGridDataSource 测试整条流水线。
真实取数：SgccAppClient（网上国网 App 通道，逆向协议，需自备账号 + gmssl）。

Quick start (offline demo):
    from datetime import date
    from dianfei import (DianFeiConfig, MockStateGridDataSource, CsvStore,
                         CostEngine, Runner, BalanceState)
    ...
"""
from .errors import (
    DianFeiError, ConfigError, StateGridError, AuthError, RateLimitError,
    DataUnavailableError, ApiChangedError, StorageError, AlertError,
)
from .models import DailyReading, AccountBalance, MonthlyBill, DailyRecord
from .config import Credentials, BusinessConfig, DianFeiConfig
from .cost_engine import CostEngine
from .storage import CsvStore
from .datasource import PowerAccount, StateGridDataSource, MockStateGridDataSource
from .runner import Runner, BalanceState

__version__ = "0.1.0"

__all__ = [
    "DianFeiError", "ConfigError", "StateGridError", "AuthError", "RateLimitError",
    "DataUnavailableError", "ApiChangedError", "StorageError", "AlertError",
    "DailyReading", "AccountBalance", "MonthlyBill", "DailyRecord",
    "Credentials", "BusinessConfig", "DianFeiConfig",
    "CostEngine", "CsvStore", "PowerAccount", "StateGridDataSource",
    "MockStateGridDataSource", "Runner", "BalanceState", "__version__",
]