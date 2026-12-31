"""End-to-end pipeline tests with the mock data source.

Covers: first run, multi-day accumulation, idempotent re-run, anomaly flagging,
stale-balance-state guard, and month reconciliation. Runnable via pytest or
`python tests/test_pipeline.py`.
"""
from __future__ import annotations

import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dianfei import (
    DianFeiConfig, Credentials, BusinessConfig, MockStateGridDataSource,
    CsvStore, CostEngine, Runner, BalanceState,
)

START = date(2025, 11, 1)


def _setup(tmp: Path, anomaly_day=None):
    mock = MockStateGridDataSource(start_date=START, anomaly_day=anomaly_day)
    cfg = DianFeiConfig(
        credentials=Credentials(phone="t"),
        business=BusinessConfig(use_mock=True),
        data_dir=str(tmp),
    )
    store = CsvStore(cfg.resolved_csv_path())
    engine = CostEngine(cfg.business)
    bstate = BalanceState(Path(tmp) / "balance_state.json")
    runner = Runner(cfg, mock, store, engine, bstate)
    return mock, runner, store


def test_first_run_uses_this_amt():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mock, runner, store = _setup(tmp)
        mock.today = START + timedelta(days=1)
        rec = runner.run(START + timedelta(days=1))
        assert rec is not None
        assert rec.day == START
        assert rec.usage_kwh is not None
        # first run has no prev balance -> cost must come from thisAmt
        assert rec.cost is not None
        assert rec.cost_source == "this_amt"


def test_multi_day_accumulates():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mock, runner, store = _setup(tmp)
        run_day = START + timedelta(days=1)
        for _ in range(5):
            mock.today = run_day
            runner.run(run_day)
            run_day += timedelta(days=1)
        assert len(store.all_rows()) == 5
        st = BalanceState(Path(tmp) / "balance_state.json").get()
        assert st is not None and st[0] == START + timedelta(days=5)


def test_idempotent_rerun_no_duplicate():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mock, runner, store = _setup(tmp)
        mock.today = START + timedelta(days=1)
        runner.run(START + timedelta(days=1))
        runner.run(START + timedelta(days=1))  # run twice for the same day
        assert len(store.all_rows()) == 1


def test_balance_delta_used_after_first_run():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mock, runner, store = _setup(tmp)
        # run two days so the second has a prev balance
        mock.today = START + timedelta(days=1)
        runner.run(START + timedelta(days=1))
        mock.today = START + timedelta(days=2)
        rec2 = runner.run(START + timedelta(days=2))
        # second run: prev balance available -> cross-check active; cost present
        assert rec2.cost is not None
        assert rec2.balance_delta is not None


def test_anomaly_day_flagged():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        anomaly = date(2025, 11, 7)
        mock, runner, store = _setup(tmp, anomaly_day=anomaly)
        run_day = START + timedelta(days=1)
        recs = {}
        for _ in range(8):
            mock.today = run_day
            rec = runner.run(run_day)
            if rec:
                recs[rec.day] = rec
            run_day += timedelta(days=1)
        assert anomaly in recs
        assert recs[anomaly].anomaly_flag is True


def test_stale_balance_state_skips_delta():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mock, runner, store = _setup(tmp)
        # seed an OLD balance state (simulates a missed run)
        BalanceState(Path(tmp) / "balance_state.json").set(START - timedelta(days=5), 100.0)
        mock.today = START + timedelta(days=1)
        rec = runner.run(START + timedelta(days=1))
        # stale -> balance_delta must NOT be used; thisAmt still works
        assert rec.cost_source == "this_amt"
        assert rec.balance_delta is None


def test_month_reconciliation():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mock, runner, store = _setup(tmp)
        run_day = START + timedelta(days=1)
        for _ in range(15):
            mock.today = run_day
            runner.run(run_day)
            run_day += timedelta(days=1)
        bills = mock.query_monthly_bills(mock.accounts[0], 2025)
        official = next((b.charge for b in bills if b.month == START), None)
        result = runner.reconcile_month(2025, 11, official)
        assert result["days_counted"] > 0
        assert "daily_sum" in result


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