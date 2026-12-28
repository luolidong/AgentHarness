"""Host-run polling of a cumulative authorized local CSV; no network or trading API."""
from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3

from quant_harness.quant.market import CsvBarProvider
from quant_harness.quant.paper import PaperStore


class PaperPoller:
    def __init__(self, store: PaperStore, csv_path: str | Path):
        self.store = store
        self.csv_path = Path(csv_path)

    def run_once(self, *, as_of: date | None = None, limit=100) -> int:
        # Conservative session cutoff for the offline daily adapter. The host
        # still must provide *finalized* bars (no venue calendar or timezones).
        cutoff = as_of if as_of is not None else datetime.now(timezone.utc).date()
        if type(cutoff) is not date:
            raise ValueError("as_of must be a date")
        try:
            plan = self.store.plan
            snapshot = CsvBarProvider(self.csv_path, source=plan.source).load(plan.instrument)
            if snapshot.bars[-1].session >= cutoff:
                raise ValueError("input contains a session not strictly before as_of")
            count = self.store.sync(snapshot, limit=limit)
        except (ValueError, OSError, RuntimeError, ArithmeticError, sqlite3.Error) as exc:
            self.store.record_poll(success=False, reason=type(exc).__name__)
            raise
        self.store.record_poll(success=True, reason=f"processed={count}")
        return count
