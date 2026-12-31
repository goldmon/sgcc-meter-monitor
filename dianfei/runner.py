"""Orchestration: login -> fetch -> compute -> persist -> alert.

Design goal: **never crash, never lose history, never silently wrong.**
Every external call is guarded; a failure on one metric degrades to "skip that
metric + alert", not a dead process. State (last sampled balance) is persisted
so a skipped day doesn't corrupt later balance-deltas.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional, Tuple

from .config import DianFeiConfig
from .cost_engine import CostEngine
from .datasource import StateGridDataSource, PowerAccount
from .errors import (
    StateGridError, DataUnavailableError, RateLimitError, AuthError, DianFeiError,
)
from .models import DailyRecord
from .storage import CsvStore


# ---------------------------------------------------------------------------
# balance memory
# ---------------------------------------------------------------------------
class BalanceState:
    """Remembers the last sampled balance so the next run can compute a delta.

    Freshness is critical: the stored date must equal the target day, otherwise
    the delta would span a gap (missed run) and must not be used.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def get(self) -> Optional[Tuple[date, float]]:
        if not self.path.exists():
            return None
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return date.fromisoformat(d["date"]), float(d["balance"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def set(self, d: date, balance: float) -> None:
        self.path.write_text(
            json.dumps({"date": d.isoformat(), "balance": balance}),
            encoding="utf-8",
        )


# ---------------------------------------------------------------------------
# retry helper
# ---------------------------------------------------------------------------
def with_retries(fn: Callable, attempts: int = 3, base_delay: float = 0.5):
    """Run fn with exponential backoff. Rate-limit errors are never retried."""
    last: Optional[Exception] = None
    for i in range(attempts):
        try:
            return fn()
        except RateLimitError:
            raise
        except (StateGridError, OSError) as e:
            last = e
            if i < attempts - 1:
                time.sleep(base_delay * (2 ** i))
    if last is not None:
        raise last
    raise RuntimeError("retries exhausted")


# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------
class Runner:
    def __init__(
        self,
        config: DianFeiConfig,
        datasource: StateGridDataSource,
        store: CsvStore,
        engine: Optional[CostEngine] = None,
        balance_state: Optional[BalanceState] = None,
        logger: Optional[logging.Logger] = None,
        alerter: Optional[Callable[[str], None]] = None,
    ):
        self.cfg = config
        self.ds = datasource
        self.store = store
        self.engine = engine or CostEngine(config.business)
        self.bstate = balance_state or BalanceState(Path(config.data_dir) / "balance_state.json")
        self.log = logger or logging.getLogger("dianfei")
        self.alerter = alerter or (lambda msg: self.log.warning("ALERT: %s", msg))

    # -- internals -----------------------------------------------------------
    def _resolve_account(self) -> PowerAccount:
        accounts = self.ds.list_accounts()
        if not accounts:
            raise DataUnavailableError("no 户号 bound to this phone number")
        want = self.cfg.credentials.cons_no
        if want:
            for a in accounts:
                if a.cons_no == want:
                    return a
            raise DataUnavailableError(
                f"configured cons_no={want} not found; available: {[a.cons_no for a in accounts]}")
        if len(accounts) > 1:
            # Multiple 户号 (e.g. 2 home + 1 charging pile): refuse to guess so we
            # never silently track the wrong meter. Require an explicit choice.
            raise DataUnavailableError(
                f"{len(accounts)} 户号 bound ({[a.cons_no for a in accounts]}); "
                f"set credentials.cons_no to the 充电桩 account explicitly "
                f"(run list_accounts.py to list them)")
        return accounts[0]

    # -- public --------------------------------------------------------------
    def run(self, today: date) -> Optional[DailyRecord]:
        """Run one daily cycle. `today` is the sampling day; it computes the
        record for `today - 1` (whose data is now settled, T+1)."""
        target_day = today - timedelta(days=1)

        # 1. login (guarded)
        try:
            self.ds.login()
        except RateLimitError as e:
            self.alerter(f"[dianfei] login rate-limited, skip {today}: {e}")
            return None
        except (AuthError, StateGridError) as e:
            self.alerter(f"[dianfei] login failed for {today}: {e}")
            return None

        # 2. resolve account (guarded)
        try:
            account = self._resolve_account()
        except StateGridError as e:
            self.alerter(f"[dianfei] account resolve failed: {e}")
            return None

        # 3. daily reading (non-fatal if absent)
        reading = None
        try:
            readings = with_retries(
                lambda: self.ds.query_daily_usage(account, target_day, target_day))
            reading = readings[0] if readings else None
            if reading is None:
                self.log.info("no daily reading available yet for %s", target_day)
        except StateGridError as e:
            self.log.error("daily-usage fetch failed for %s: %s", target_day, e)

        # 4. balance (non-fatal; some provinces don't expose it)
        curr_balance = None
        try:
            ab = with_retries(lambda: self.ds.query_balance(account))
            curr_balance = self.engine.balance_of(ab)
            if curr_balance is None:
                self.log.info("balance not exposed for this account/province")
        except StateGridError as e:
            self.log.error("balance fetch failed: %s", e)

        # 5. prev balance from persisted state, with freshness check
        prev_balance = None
        st = self.bstate.get()
        if st is not None:
            if st[0] == target_day:
                prev_balance = st[1]
            else:
                self.log.warning("stale balance state (stored=%s, need=%s); "
                                 "balance_delta disabled this run", st[0], target_day)

        # 6. compute + persist (persist guarded)
        rec = self.engine.compute(target_day, reading, prev_balance, curr_balance)
        try:
            self.store.upsert(rec)
        except DianFeiError as e:
            self.alerter(f"[dianfei] storage failed for {target_day}: {e}")

        # 7. remember today's balance for tomorrow
        if curr_balance is not None:
            self.bstate.set(today, curr_balance)

        # 8. alert on anomalies
        if rec.anomaly_flag:
            self.alerter(f"[dianfei] ANOMALY {target_day}: cost={rec.cost} "
                         f"source={rec.cost_source} notes={rec.notes}")
        return rec

    def reconcile_month(self, year: int, month: int,
                        official_charge: Optional[float] = None) -> dict:
        """Compare summed daily costs against the settled monthly bill."""
        recs = self.store.month_records(year, month)
        return CostEngine.reconcile_month(recs, official_charge)