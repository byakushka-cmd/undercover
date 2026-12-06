"""Rebuild the UnderCover database from the seed data."""

import os
import sys
from datetime import datetime
from pathlib import Path

from backend.runs import RUN_STALE_AFTER
from backend.store import ROOT, Store


def main() -> int:
    """Reseed the database unless a run is still working."""
    path = Path(os.getenv("UNDERCOVER_DB") or ROOT / "undercover.sqlite3")
    store = Store(path)
    run = store.running_run()
    if run is not None and (
        store.now() - datetime.fromisoformat(run["last_seen_at"]) < RUN_STALE_AFTER
    ):
        print(f"Run {run['run_id']} is still running; not reseeding.", file=sys.stderr)
        return 1
    store.reseed()
    waiting = sum(claim.status == "waiting" for claim in store.list_claims())
    print(f"Reseeded {path}: {waiting} waiting claims")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
