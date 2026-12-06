"""Rebuild the UnderCover database from the seed data."""

import sys

from backend.runs import reseed
from backend.store import Store, database_path
from backend.workflow import WorkflowConflict


def main() -> int:
    """Reseed the database unless a run is still working."""
    path = database_path()
    store = Store(path)
    try:
        reseed(store)
    except WorkflowConflict as error:
        print(f"{error}; not reseeding.", file=sys.stderr)
        return 1
    waiting = sum(claim.status == "waiting" for claim in store.list_claims())
    print(f"Reseeded {path}: {waiting} waiting claims")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
