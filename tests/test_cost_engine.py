"""Unit tests for CostEngine — the money logic. Runnable via pytest or `python tests/test_cost_engine.py`."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dianfei.config import BusinessConfig
from dianfei.cost_engine import CostEngine
from dianfei.models import DailyReading


def _engine(**kw) -> CostEngine:
    return CostEngine(BusinessConfig(**kw))


def _reading(day, usage, charge, **kw) -> DailyReading:
    return DailyReading(day=day, usage_kwh=usage, charge=charge, **kw)


# -- balance delta (no recharge) --------------------------------------------
def test_balance_delta_pure_usage():
    rec = _engine().compute(date(2025, 11, 10), None, prev_balance=100.0, curr_balance=80.0)
    assert rec.cost == 20.0
    assert rec.cost_source == "balance_delta"
    assert rec.recharge_detected is False
    assert rec.balance_delta == -20.0


# -- balance delta with auto-recharge ---------------------------------------
def test_balance_delta_with_recharge():
    # prev=100, curr=110 -> observed=+10 -> recharge(50) offset usage -> cost=40
    rec = _engine().compute(date(2025, 11, 10), None, prev_balance=100.0, curr_balance=110.0)
    assert rec.recharge_detected is True
    assert rec.cost == 40.0
    assert rec.cost_source == "balance_delta"


def test_balance_delta_recharge_exact():
    # observed=+50 -> pure recharge, no usage -> cost=0
    rec = _engine().compute(date(2025, 11, 10), None, prev_balance=100.0, curr_balance=150.0)
    assert rec.recharge_detected is True
    assert rec.cost == 0.0


# -- this_amt method ---------------------------------------------------------
def test_this_amt_method():
    r = _reading(date(2025, 11, 10), usage=30.0, charge=10.5)
    rec = _engine(cost_method="this_amt").compute(date(2025, 11, 10), r, None, None)
    assert rec.cost == 10.5
    assert rec.cost_source == "this_amt"
    assert rec.usage_kwh == 30.0


# -- auto method: this_amt preferred, balance_delta fallback ----------------
def test_auto_prefers_this_amt():
    r = _reading(date(2025, 11, 10), usage=30.0, charge=10.5)
    rec = _engine(cost_method="auto").compute(date(2025, 11, 10), r, 100.0, 89.5)
    assert rec.cost == 10.5
    assert rec.cost_source == "this_amt"


def test_auto_falls_back_to_balance_delta():
    r = _reading(date(2025, 11, 10), usage=30.0, charge=None)  # no thisAmt
    rec = _engine(cost_method="auto").compute(date(2025, 11, 10), r, 100.0, 89.5)
    assert rec.cost == 10.5
    assert rec.cost_source == "balance_delta"


def test_auto_unavailable():
    rec = _engine(cost_method="auto").compute(date(2025, 11, 10), None, None, None)
    assert rec.cost is None
    assert rec.cost_source == "unavailable"


# -- cross-check discrepancy -------------------------------------------------
def test_method_discrepancy_flagged():
    # thisAmt=30 but balance delta says 12 -> big divergence -> anomaly
    r = _reading(date(2025, 11, 10), usage=30.0, charge=30.0)
    rec = _engine(cost_method="this_amt").compute(date(2025, 11, 10), r, 100.0, 88.0)
    assert rec.anomaly_flag is True
    assert "method_discrepancy" in rec.notes


def test_methods_agree_no_flag():
    r = _reading(date(2025, 11, 10), usage=30.0, charge=12.0)
    rec = _engine(cost_method="this_amt").compute(date(2025, 11, 10), r, 100.0, 88.0)
    assert rec.anomaly_flag is False


# -- anomaly thresholds ------------------------------------------------------
def test_cost_out_of_range():
    r = _reading(date(2025, 11, 10), usage=30.0, charge=999.0)
    rec = _engine(cost_method="this_amt").compute(date(2025, 11, 10), r, None, None)
    assert rec.anomaly_flag is True


def test_negative_cost_flagged():
    r = _reading(date(2025, 11, 10), usage=30.0, charge=-5.0)
    rec = _engine(cost_method="this_amt").compute(date(2025, 11, 10), r, None, None)
    assert rec.anomaly_flag is True
    assert "negative_cost" in rec.notes


def test_usage_too_high():
    r = _reading(date(2025, 11, 10), usage=250.0, charge=10.0)
    rec = _engine(cost_method="this_amt").compute(date(2025, 11, 10), r, None, None)
    assert rec.anomaly_flag is True


# -- settlement window -------------------------------------------------------
def test_settlement_flag():
    eng = _engine(settlement_days=[1, 2, 3])
    assert eng.compute(date(2025, 11, 1), None, None, None).settlement_flag is True
    assert eng.compute(date(2025, 11, 10), None, None, None).settlement_flag is False


# -- monthly reconciliation --------------------------------------------------
def test_reconcile_month():
    recs = [
        _reading(date(2025, 11, d), usage=30.0, charge=10.0) and
        _engine(cost_method="this_amt").compute(date(2025, 11, d), _reading(date(2025, 11, d), 30.0, 10.0), None, None)
        for d in range(1, 4)
    ]
    result = CostEngine.reconcile_month(recs, official_charge=35.0)
    assert result["daily_sum"] == 30.0
    assert result["days_counted"] == 3
    assert result["gap"] == 5.0


def _run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)