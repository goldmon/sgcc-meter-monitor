"""CSV persistence with idempotent upsert keyed by day.

Why whole-file rewrite instead of append:
  * idempotency — re-running for the same day updates that row, never duplicates
  * atomicity   — write to a temp file then os.replace, so a crash mid-write
                  can't leave a half-written CSV
  * the file is small (one row/day), so rewriting is cheap and keeps ordering

This is deliberately dependency-free (stdlib csv only) so it merges anywhere.
"""
from __future__ import annotations

import csv
import os
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

from .errors import StorageError
from .models import DailyRecord

COLUMNS = [
    "day", "usage_kwh", "cost", "cost_source", "balance", "balance_delta",
    "recharge_detected", "settlement_flag", "anomaly_flag", "notes",
]


class CsvStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # -- internals -----------------------------------------------------------
    def _load(self) -> Dict[str, dict]:
        rows: Dict[str, dict] = {}
        if self.path.exists():
            try:
                with self.path.open(newline="", encoding="utf-8") as f:
                    for r in csv.DictReader(f):
                        day = (r.get("day") or "").strip()
                        if day:
                            rows[day] = r
            except OSError as e:
                raise StorageError(f"failed to read {self.path}: {e}") from e
        return rows

    def _write(self, rows: Dict[str, dict]) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".csv.tmp")
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=COLUMNS)
                w.writeheader()
                for day in sorted(rows):
                    w.writerow(rows[day])
            os.replace(tmp, self.path)  # atomic on all platforms
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise StorageError(f"failed to write {self.path}")

    # -- public API ----------------------------------------------------------
    def upsert(self, rec: DailyRecord) -> None:
        rows = self._load()
        rows[rec.day.isoformat()] = rec.as_dict()
        self._write(rows)

    def upsert_many(self, recs: List[DailyRecord]) -> None:
        if not recs:
            return
        rows = self._load()
        for rec in recs:
            rows[rec.day.isoformat()] = rec.as_dict()
        self._write(rows)

    def get(self, day) -> Optional[dict]:
        key = day.isoformat() if hasattr(day, "isoformat") else str(day)
        return self._load().get(key)

    def all_rows(self) -> List[dict]:
        return [self._load()[d] for d in sorted(self._load())]

    def month_records(self, year: int, month: int) -> List[DailyRecord]:
        from datetime import date as _date
        out = []
        for r in self.all_rows():
            try:
                d = _date.fromisoformat(r["day"])
            except (ValueError, KeyError):
                continue
            if d.year == year and d.month == month:
                out.append(DailyRecord(
                    day=d,
                    usage_kwh=_f(r.get("usage_kwh")),
                    cost=_f(r.get("cost")),
                    cost_source=r.get("cost_source", ""),
                    balance=_f(r.get("balance")),
                    balance_delta=_f(r.get("balance_delta")),
                    recharge_detected=r.get("recharge_detected") == "1",
                    settlement_flag=r.get("settlement_flag") == "1",
                    anomaly_flag=r.get("anomaly_flag") == "1",
                    notes=r.get("notes", ""),
                ))
        return out


def _f(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None