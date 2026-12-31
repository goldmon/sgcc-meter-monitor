"""Core cost-computation engine — the brain of the package.

Turns (daily reading, previous balance, current balance) into a stored
DailyRecord. Three cost methods plus recharge correction, settlement-window
flagging, anomaly detection, and a cross-check between the two independent
money sources.

Money-source priority (configurable via BusinessConfig.cost_method):
  this_amt      -> SGCC's own daily-charge field (DailyReading.charge / "thisAmt")
  balance_delta -> prev_balance - curr_balance, corrected for auto-recharge
  auto          -> this_amt when present, else balance_delta

The two methods are independent: when both exist they are compared, and a
large divergence is flagged instead of silently picked. This is what makes the
month-start settlement problem visible rather than hidden.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from .config import BusinessConfig
from .models import DailyReading, DailyRecord, AccountBalance


class CostEngine:
    def __init__(self, biz: BusinessConfig):
        self.biz = biz

    # -- helpers -------------------------------------------------------------
    def is_settlement_day(self, d: date) -> bool:
        return d.day in self.biz.settlement_days

    @staticmethod
    def balance_of(ab: Optional[AccountBalance]) -> Optional[float]:
        return ab.balance if ab is not None else None

    # -- main ----------------------------------------------------------------
    def compute(
        self,
        day: date,
        reading: Optional[DailyReading],
        prev_balance: Optional[float],
        curr_balance: Optional[float],
    ) -> DailyRecord:
        rec = DailyRecord(day=day)
        notes: list[str] = []

        # --- usage (kWh) ---
        if reading is not None:
            rec.usage_kwh = reading.usage_kwh

        # --- balance delta + recharge detection ---
        balance_delta: Optional[float] = None
        recharge = False
        cost_bd: Optional[float] = None
        if prev_balance is not None and curr_balance is not None:
            observed = curr_balance - prev_balance
            balance_delta = round(observed, 2)
            rec.balance = curr_balance
            if observed < 0:
                # pure usage, no recharge that day
                cost_bd = round(-observed, 2)
            elif observed == 0:
                # ambiguous: either no usage & no recharge, or usage==recharge.
                # Assume no change -> cost 0; caller can cross-check with usage.
                cost_bd = 0.0
                notes.append("balance_unchanged")
            else:
                # balance went UP -> at least one auto-recharge offset usage
                recharge = True
                cost_bd = round(self.biz.recharge_amount - observed, 2)
                notes.append(f"recharge_offset(+{observed:.2f})")
        elif curr_balance is not None:
            rec.balance = curr_balance
            notes.append("no_prev_balance")

        rec.balance_delta = balance_delta
        rec.recharge_detected = recharge

        # --- cost by configured method ---
        cost_ta = reading.charge if reading is not None else None
        method = self.biz.cost_method
        if method == "this_amt":
            rec.cost, rec.cost_source = (cost_ta, "this_amt") if cost_ta is not None else (None, "unavailable")
        elif method == "balance_delta":
            rec.cost, rec.cost_source = (cost_bd, "balance_delta") if cost_bd is not None else (None, "unavailable")
        else:  # auto
            if cost_ta is not None:
                rec.cost, rec.cost_source = cost_ta, "this_amt"
            elif cost_bd is not None:
                rec.cost, rec.cost_source = cost_bd, "balance_delta"
            else:
                rec.cost, rec.cost_source = None, "unavailable"

        # round money to 2 decimals (fen) to avoid float artifacts in storage
        if rec.cost is not None:
            rec.cost = round(rec.cost, 2)

        # --- cross-check the two independent money sources ---
        if cost_ta is not None and cost_bd is not None:
            tol = max(1.0, 0.1 * max(abs(cost_ta), abs(cost_bd)))
            if abs(cost_ta - cost_bd) > tol:
                rec.anomaly_flag = True
                notes.append(f"method_discrepancy(this_amt={cost_ta:.2f} vs balance_delta={cost_bd:.2f})")

        # --- settlement-window flag ---
        rec.settlement_flag = self.is_settlement_day(day)

        # --- anomaly detection ---
        if rec.cost is not None:
            if rec.cost < self.biz.cost_min or rec.cost > self.biz.cost_max:
                rec.anomaly_flag = True
                notes.append(f"cost_out_of_range({rec.cost:.2f})")
            if rec.cost < 0:
                rec.anomaly_flag = True
                notes.append("negative_cost(refund_or_adjustment)")
        if rec.usage_kwh is not None and rec.usage_kwh > self.biz.usage_max_kwh:
            rec.anomaly_flag = True
            notes.append(f"usage_too_high({rec.usage_kwh:.1f}kWh)")

        rec.notes = ";".join(notes)
        return rec

    # -- monthly reconciliation ---------------------------------------------
    @staticmethod
    def reconcile_month(records: list[DailyRecord], official_charge: Optional[float]) -> dict:
        """Compare the sum of daily costs against the settled monthly bill.

        Returns a dict describing the gap (the 'settlement adjustment'). The
        official bill is authoritative; the daily sum is the process estimate.
        """
        daily_sum = sum(r.cost for r in records if r.cost is not None)
        result = {
            "daily_sum": round(daily_sum, 2),
            "official_charge": official_charge,
            "days_counted": sum(1 for r in records if r.cost is not None),
            "anomaly_days": sum(1 for r in records if r.anomaly_flag),
            "settlement_flagged_days": sum(1 for r in records if r.settlement_flag),
        }
        if official_charge is not None:
            result["gap"] = round(official_charge - daily_sum, 2)
        return result