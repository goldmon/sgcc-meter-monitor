"""Data models shared across the package.

Field names mirror the 网上国网 App API responses (reverse-engineered from the
hass-state-grid project) so the real client and the mock produce identical
shapes. Keeping them here makes the package easy to merge into another codebase:
these are plain dataclasses with no framework dependency.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import date, datetime
from typing import Any, Mapping, Optional


# ---------------------------------------------------------------------------
# parsing helpers (tolerant of the messy types the API returns)
# ---------------------------------------------------------------------------
def to_number(value: Any) -> Optional[float]:
    """Coerce an API value to float, or None if absent/unparseable."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def to_date(value: Any) -> Optional[date]:
    """Parse the date formats seen in 网上国网 responses (YYYY-MM-DD / YYYYMMDD / YYYY-MM)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y-%m", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# raw API entities
# ---------------------------------------------------------------------------
@dataclass
class DailyReading:
    """One calendar day's electricity data from the daily-usage endpoint.

    Maps to the App's "Dailyelectricity" (A10071400) response item:
      day      <- "day"        (date)
      usage    <- "dayElePq"   (total kWh that day)
      charge   <- "thisAmt"    (that day's charge in CNY, as reported by SGCC)
      valley   <- "thisVPq"    (谷 kWh)
      flat     <- "thisNPq"    (平 kWh)
      peak     <- "thisPPq"    (峰 kWh)
      tip      <- "thisTPq"    (尖 kWh)
    """

    day: date
    usage_kwh: Optional[float] = None
    charge: Optional[float] = None
    valley_kwh: Optional[float] = None
    flat_kwh: Optional[float] = None
    peak_kwh: Optional[float] = None
    tip_kwh: Optional[float] = None

    @classmethod
    def from_api(cls, value: Mapping[str, Any]) -> "DailyReading":
        return cls(
            day=to_date(value.get("day")) or date.min,
            usage_kwh=to_number(value.get("dayElePq")),
            charge=to_number(value.get("thisAmt")),
            valley_kwh=to_number(value.get("thisVPq")),
            flat_kwh=to_number(value.get("thisNPq")),
            peak_kwh=to_number(value.get("thisPPq")),
            tip_kwh=to_number(value.get("thisTPq")),
        )

    def as_dict(self) -> dict:
        d = asdict(self)
        d["day"] = self.day.isoformat()
        return d


@dataclass
class AccountBalance:
    """Prepaid balance (预付费余额) or postpaid amount due (后付费应缴额).

    Mirrors the App home-card balance endpoint. NOTE: availability varies by
    province / account type — the upstream project explicitly warns that the
    balance field is "supplementary". Treat a missing balance as non-fatal.
    """

    cons_type: str = ""
    sum_money: Optional[float] = None
    account_balance: Optional[float] = None
    prepay_balance: Optional[float] = None
    history_owe: Optional[float] = None
    penalty: Optional[float] = None
    date: str = ""

    @classmethod
    def from_api(cls, value: Mapping[str, Any]) -> "AccountBalance":
        return cls(
            cons_type=str(value.get("consType", "")),
            sum_money=to_number(value.get("sumMoney")),
            account_balance=to_number(value.get("accountBalance")),
            prepay_balance=to_number(value.get("prepayBal")),
            history_owe=to_number(value.get("historyOwe")),
            penalty=to_number(value.get("penalty")),
            date=str(value.get("date") or value.get("amtTime") or ""),
        )

    @property
    def balance(self) -> Optional[float]:
        """Best-effort 'current balance' (same logic as the reference project)."""
        if self.cons_type == "1":  # 预付费
            return self.sum_money if self.sum_money is not None else self.prepay_balance
        if self.account_balance is not None and self.account_balance > 0:
            return self.account_balance
        if self.prepay_balance is not None and self.prepay_balance > 0:
            return self.prepay_balance
        return None


@dataclass
class MonthlyBill:
    """One settled billing month — the authoritative money number."""

    month: date
    usage_kwh: Optional[float] = None
    charge: Optional[float] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None

    @classmethod
    def from_api(cls, value: Mapping[str, Any]) -> "MonthlyBill":
        settlements = value.get("eleList")
        if not isinstance(settlements, list):
            settlements = []
        items = [it for it in settlements if isinstance(it, Mapping)]

        usage = to_number(value.get("monthPq", value.get("monthEleNum", value.get("pq"))))
        if usage is None:
            usage = _sum([to_number(it.get("pq")) for it in items])

        charge = to_number(value.get("monthAmt", value.get("monthEleCost", value.get("amt"))))
        if charge is None:
            charge = _sum([to_number(it.get("amt")) for it in items])

        starts = [to_date(it.get("begDate")) for it in items if it.get("begDate")]
        ends = [to_date(it.get("endDate")) for it in items if it.get("endDate")]
        starts = [s for s in starts if s]
        ends = [e for e in ends if e]

        return cls(
            month=to_date(value.get("ym", value.get("month"))) or date.min,
            usage_kwh=usage,
            charge=charge,
            start_date=min(starts) if starts else None,
            end_date=max(ends) if ends else None,
        )

    def as_dict(self) -> dict:
        return {
            "month": self.month.strftime("%Y-%m") if self.month != date.min else "",
            "usage_kwh": self.usage_kwh,
            "charge": self.charge,
        }


def _sum(values: list) -> Optional[float]:
    nums = [v for v in values if v is not None]
    return sum(nums) if nums else None


# ---------------------------------------------------------------------------
# the computed record that gets stored (one per day)
# ---------------------------------------------------------------------------
@dataclass
class DailyRecord:
    """The daily row the runner computes and persists.

    cost_source tells you where `cost` came from:
      "this_amt"        -> taken directly from SGCC daily-charge field
      "balance_delta"   -> computed from balance difference (+ recharge adj)
      "this_amt+crosscheck" -> this_amt used, balance_delta agrees
      "discrepancy"     -> the two methods disagree (review needed)
    """

    day: date
    usage_kwh: Optional[float] = None
    cost: Optional[float] = None
    cost_source: str = ""
    balance: Optional[float] = None
    balance_delta: Optional[float] = None
    recharge_detected: bool = False
    settlement_flag: bool = False      # within month-start settlement window
    anomaly_flag: bool = False         # value looks wrong (refund/adjustment/etc.)
    notes: str = ""

    def as_dict(self) -> dict:
        return {
            "day": self.day.isoformat(),
            "usage_kwh": self.usage_kwh,
            "cost": self.cost,
            "cost_source": self.cost_source,
            "balance": self.balance,
            "balance_delta": self.balance_delta,
            "recharge_detected": int(self.recharge_detected),
            "settlement_flag": int(self.settlement_flag),
            "anomaly_flag": int(self.anomaly_flag),
            "notes": self.notes,
        }