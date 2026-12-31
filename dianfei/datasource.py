"""Data-source layer: abstract interface + a realistic offline mock.

The runner depends only on `StateGridDataSource`, so:
  * MockStateGridDataSource  -> used for offline tests / demos (no network)
  * SgccAppClient (sgcc_client.py) -> the real 网上国网 App channel

Swapping mock <-> real is a one-line change in the runner factory.

`PowerAccount` is the 户号 entity. After a real login, `list_accounts()` returns
every 户号 bound to the phone number (powerUserList); the runner picks the one
configured in `Credentials.cons_no`, or the first if none is set.
"""
from __future__ import annotations

import random
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, List, Optional

from .models import DailyReading, AccountBalance, MonthlyBill


@dataclass
class PowerAccount:
    """One bound electricity account (户号)."""
    cons_no: str                      # 用电户号
    cons_no_src: str = ""             # source-side 户号 (used in queries)
    pro_no: str = ""                  # 省份码 (Shandong's is auto-discovered)
    org_no: str = ""
    cons_type: str = ""               # elecType / 账户类型
    elec_addr: str = ""
    account_id: str = ""              # user_id from login session

    @classmethod
    def from_api(cls, value: dict) -> "PowerAccount":
        return cls(
            cons_no=str(value.get("consNo", "")),
            cons_no_src=str(value.get("consNoSrc", value.get("consNo", ""))),
            pro_no=str(value.get("proNo", value.get("proCode", ""))),
            org_no=str(value.get("orgNo", "")),
            cons_type=str(value.get("elecType", value.get("constType", ""))),
            elec_addr=str(value.get("elecAddr", "")),
        )


class StateGridDataSource(ABC):
    """Minimal surface the runner needs. Implementations: mock / real app client."""

    @abstractmethod
    def login(self) -> None:
        """Authenticate (and cache session). Raise AuthError/RateLimitError on failure."""

    @abstractmethod
    def list_accounts(self) -> List[PowerAccount]:
        """All 户号 bound to the logged-in phone number."""

    @abstractmethod
    def query_daily_usage(self, account: PowerAccount, start: date, end: date) -> List[DailyReading]:
        """Daily readings (usage + thisAmt charge + TOU) for [start, end]."""

    @abstractmethod
    def query_balance(self, account: PowerAccount) -> Optional[AccountBalance]:
        """Current balance. May be None in provinces/account types that don't expose it."""

    @abstractmethod
    def query_monthly_bills(self, account: PowerAccount, year: int) -> List[MonthlyBill]:
        """Settled monthly bills for a year (the authoritative money numbers)."""


# ---------------------------------------------------------------------------
# offline mock
# ---------------------------------------------------------------------------
class MockStateGridDataSource(StateGridDataSource):
    """Deterministic simulator that mimics 网上国网 behaviour for testing.

    Models, per day:
      * one overnight charging session (00:00-08:00) -> usage kWh + thisAmt charge
      * a prepaid balance that decreases with usage and auto-recharges by a fixed
        amount when it drops below a threshold
      * T+1 availability: day D's reading/balance impact is visible on D+1
      * optional anomaly injection on a specific day (to test discrepancy flags)

    `today` controls what is considered available; set it to drive multi-day tests.
    """

    def __init__(
        self,
        seed: int = 42,
        start_date: date = date(2025, 11, 1),
        n_days: int = 70,
        start_balance: float = 200.0,
        rate: float = 0.35,             # 谷-segment CNY/kWh
        usage_range=(22.0, 38.0),       # kWh per charging night
        recharge_amount: float = 50.0,
        recharge_threshold: float = 30.0,
        anomaly_day: Optional[date] = None,   # a day whose thisAmt is inflated
        accounts: Optional[List[PowerAccount]] = None,
    ):
        self._rng = random.Random(seed)
        self.start_date = start_date
        self.start_balance = start_balance
        self.rate = rate
        self.usage_range = usage_range
        self.recharge_amount = recharge_amount
        self.recharge_threshold = recharge_threshold
        self.anomaly_day = anomaly_day
        self.accounts = accounts or [
            PowerAccount(cons_no="370000000001", cons_no_src="370000000001",
                         pro_no="37101", org_no="37101", cons_type="10",
                         elec_addr="山东省示例市示例区", account_id="mock_user_1")
        ]
        self._readings: Dict[date, DailyReading] = {}
        self._balance: Dict[date, float] = {}
        self._today: date = start_date + timedelta(days=n_days - 1)
        self._simulate(n_days)

    # -- simulation ----------------------------------------------------------
    def _simulate(self, n_days: int) -> None:
        bal = self.start_balance
        d = self.start_date
        for _ in range(n_days):
            usage = round(self._rng.uniform(*self.usage_range), 1)
            cost = round(usage * self.rate, 2)
            # mostly 谷 (overnight charging), a little 平/峰
            valley = round(usage * 0.90, 1)
            flat = round(usage * 0.07, 1)
            peak = round(usage * 0.03, 1)
            tip = 0.0
            this_amt = cost
            if self.anomaly_day == d:
                this_amt = round(cost * 1.9, 2)   # disagreement w/ balance delta
            self._readings[d] = DailyReading(
                day=d, usage_kwh=usage, charge=this_amt,
                valley_kwh=valley, flat_kwh=flat, peak_kwh=peak, tip_kwh=tip,
            )
            # balance shown ON day d reflects everything before day d (T+1)
            self._balance[d] = round(bal, 2)
            bal -= cost
            if bal < self.recharge_threshold:
                bal += self.recharge_amount
            d += timedelta(days=1)
        self._balance[d] = round(bal, 2)   # balance for the day after the horizon

    # -- test control --------------------------------------------------------
    @property
    def today(self) -> date:
        return self._today

    @today.setter
    def today(self, value: date) -> None:
        self._today = value

    def balance_on(self, d: date) -> Optional[float]:
        return self._balance.get(d)

    def reading_on(self, d: date) -> Optional[DailyReading]:
        return self._readings.get(d)

    # -- StateGridDataSource impl -------------------------------------------
    def login(self) -> None:
        pass  # mock never fails auth

    def list_accounts(self) -> List[PowerAccount]:
        return list(self.accounts)

    def query_daily_usage(self, account: PowerAccount, start: date, end: date) -> List[DailyReading]:
        # T+1: only days strictly before `today` are available
        out = []
        d = start
        while d <= end:
            if d < self._today and d in self._readings:
                out.append(self._readings[d])
            d += timedelta(days=1)
        return out

    def query_balance(self, account: PowerAccount) -> Optional[AccountBalance]:
        bal = self._balance.get(self._today)
        if bal is None:
            return None
        return AccountBalance(cons_type="1", sum_money=bal, prepay_balance=bal,
                              date=self._today.isoformat())

    def query_monthly_bills(self, account: PowerAccount, year: int) -> List[MonthlyBill]:
        # aggregate simulated readings per calendar month (authoritative totals)
        agg: Dict[tuple, list] = {}
        for d, r in self._readings.items():
            if d.year != year or d >= self._today:
                continue
            key = (d.year, d.month)
            a = agg.setdefault(key, [0.0, 0.0])
            a[0] += r.usage_kwh or 0.0
            a[1] += (r.usage_kwh or 0.0) * self.rate   # settled charge at base rate
        bills = []
        for (y, m), (u, c) in sorted(agg.items()):
            bills.append(MonthlyBill(month=date(y, m, 1), usage_kwh=round(u, 1), charge=round(c, 2)))
        return bills