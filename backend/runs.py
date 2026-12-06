"""Runs of the UnderCover Agent: ownership, the cap, the budget and the to-do list."""

import json
import sqlite3
from datetime import datetime, timedelta

from backend.schemas import Run, RunCounts, RunInput, Todo
from backend.store import MissingRecord, Store
from backend.workflow import WorkflowConflict, interrupt_claims, now, touch_run

RUN_STALE_AFTER = timedelta(minutes=15)
RUN_BUDGET_BASE = timedelta(minutes=10)
RUN_BUDGET_PER_CLAIM = timedelta(minutes=20)


def _run_row(connection: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    if row is None:
        raise MissingRecord("Run not found")
    return row


def _require_running(row: sqlite3.Row) -> None:
    if row["status"] != "running":
        raise WorkflowConflict(f"The run is {row['status']}")


def _run_claims(connection: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return connection.execute(
        """SELECT claims.claim_id, status, outcome,
                  payments.claim_id IS NOT NULL AS paid
           FROM claims
           LEFT JOIN decisions USING (claim_id)
           LEFT JOIN payments USING (claim_id)
           WHERE run_id = ? ORDER BY queue_position""",
        (run_id,),
    ).fetchall()


def _missed(connection: sqlite3.Connection, run: sqlite3.Row) -> list[str]:
    taken = _run_claims(connection, run["run_id"])
    if run["claim_id"] is not None:
        scope = connection.execute(
            "SELECT claim_id FROM claims WHERE claim_id = ? AND status = 'waiting'",
            (run["claim_id"],),
        )
        return [row["claim_id"] for row in scope]
    if len(taken) < run["max_claims"]:
        waiting = connection.execute(
            "SELECT claim_id FROM claims WHERE status = 'waiting'"
            " ORDER BY queue_position"
        )
        return [row["claim_id"] for row in waiting]
    return [row["claim_id"] for row in taken if row["status"] == "waiting"]


def _counts(connection: sqlite3.Connection, run: sqlite3.Row) -> RunCounts:
    taken = _run_claims(connection, run["run_id"])
    statuses = [row["status"] for row in taken]
    return RunCounts(
        worked=len(taken),
        decided=statuses.count("decided"),
        waiting_for_sign_off=statuses.count("waiting_for_sign_off"),
        approved_unpaid=sum(
            row["status"] == "decided"
            and row["outcome"] == "approve"
            and not row["paid"]
            for row in taken
        ),
        left_for_handler=statuses.count("needs_handler"),
        not_reached=_missed(connection, run),
    )


def _todos(connection: sqlite3.Connection, run_id: str) -> list[Todo]:
    rows = connection.execute(
        "SELECT claim_id, content, status FROM run_todos"
        " WHERE run_id = ? ORDER BY position",
        (run_id,),
    )
    return [Todo.model_validate(dict(row)) for row in rows]


def _run(connection: sqlite3.Connection, run_id: str) -> Run:
    row = _run_row(connection, run_id)
    counts = row["counts"]
    return Run.model_validate(
        {
            **dict(row),
            "counts": json.loads(counts) if counts else None,
            "todos": _todos(connection, run_id),
            "claim_ids": [
                claim["claim_id"] for claim in _run_claims(connection, run_id)
            ],
            "missed": _missed(connection, row) if row["status"] == "running" else [],
        }
    )


def _close(
    store: Store,
    connection: sqlite3.Connection,
    run: sqlite3.Row,
    status: str,
    summary: str,
) -> None:
    counts = _counts(connection, run)
    connection.execute(
        """UPDATE runs SET status = ?, summary = ?, counts = ?, finished_at = ?
           WHERE run_id = ?""",
        (status, summary, counts.model_dump_json(), now(store), run["run_id"]),
    )


def _interrupt(
    store: Store, connection: sqlite3.Connection, run: sqlite3.Row, summary: str
) -> None:
    interrupt_claims(store, connection, run["run_id"], summary)
    _close(store, connection, run, "interrupted", summary)


def start_run(store: Store, data: RunInput) -> Run:
    """Open a run, after recovering an earlier run that went silent."""
    with store.connect(write=True) as connection:
        if connection.execute(
            "SELECT 1 FROM runs WHERE run_id = ?", (data.run_id,)
        ).fetchone():
            raise WorkflowConflict("A run with this ID already exists")
        if (
            data.claim_id is not None
            and not connection.execute(
                "SELECT 1 FROM claims WHERE claim_id = ?", (data.claim_id,)
            ).fetchone()
        ):
            raise MissingRecord("Claim not found")
        current = store.now()
        for run in connection.execute(
            "SELECT * FROM runs WHERE status = 'running'"
        ).fetchall():
            if current - datetime.fromisoformat(run["last_seen_at"]) < RUN_STALE_AFTER:
                raise WorkflowConflict(f"Run {run['run_id']} is still running")
            _interrupt(
                store, connection, run, "Interrupted: no activity for 15 minutes"
            )
        deadline = current + RUN_BUDGET_BASE + RUN_BUDGET_PER_CLAIM * data.max_claims
        connection.execute(
            """INSERT INTO runs (run_id, claim_id, max_claims, status, started_at,
                                 last_seen_at, deadline_at)
               VALUES (?, ?, ?, 'running', ?, ?, ?)""",
            (
                data.run_id,
                data.claim_id,
                data.max_claims,
                current.isoformat(),
                current.isoformat(),
                deadline.isoformat(),
            ),
        )
        return _run(connection, data.run_id)


def get_run(store: Store, run_id: str) -> Run:
    """Read a run with its to-do list, its claims and the claims it has missed."""
    with store.connect() as connection:
        return _run(connection, run_id)


def current_run(store: Store) -> Run:
    """Read the latest run."""
    with store.connect() as connection:
        row = connection.execute(
            "SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise MissingRecord("No runs yet")
        return _run(connection, row["run_id"])


TODO_RULES = {
    "pending": ("waiting",),
    "in_progress": ("waiting", "in_progress"),
    "completed": ("waiting_for_sign_off", "decided"),
    "left_for_handler": ("needs_handler",),
}


def _check_todos(connection: sqlite3.Connection, todos: list[Todo]) -> None:
    problems = []
    for todo in todos:
        if todo.claim_id is None:
            continue
        row = connection.execute(
            "SELECT status FROM claims WHERE claim_id = ?", (todo.claim_id,)
        ).fetchone()
        if row is None:
            problems.append(f"{todo.claim_id} is not a claim")
        elif row["status"] not in TODO_RULES[todo.status]:
            status = row["status"].replace("_", " ")
            problems.append(f"{todo.claim_id} can't be {todo.status}: it is {status}")
    if problems:
        raise WorkflowConflict("; ".join(problems))


def write_todos(store: Store, run_id: str, todos: list[Todo]) -> Run:
    """Replace a running run's to-do list after checking it against the claims."""
    with store.connect(write=True) as connection:
        _require_running(_run_row(connection, run_id))
        _check_todos(connection, todos)
        connection.execute("DELETE FROM run_todos WHERE run_id = ?", (run_id,))
        connection.executemany(
            "INSERT INTO run_todos VALUES (?, ?, ?, ?, ?)",
            (
                (run_id, position, todo.claim_id, todo.content, todo.status)
                for position, todo in enumerate(todos)
            ),
        )
        touch_run(store, connection, run_id)
        return _run(connection, run_id)


def finish_run(store: Store, run_id: str, summary: str) -> Run:
    """Finish a run once nothing is missed, in progress or left on its list."""
    with store.connect(write=True) as connection:
        run = _run_row(connection, run_id)
        _require_running(run)
        missed = _missed(connection, run)
        if missed:
            raise WorkflowConflict(f"Claims still to work: {', '.join(missed)}")
        statuses = [row["status"] for row in _run_claims(connection, run_id)]
        if "in_progress" in statuses:
            raise WorkflowConflict("A claim of this run is still in progress")
        if any(
            todo.status in {"pending", "in_progress"}
            for todo in _todos(connection, run_id)
        ):
            raise WorkflowConflict("The to-do list still has unfinished items")
        _close(store, connection, run, "finished", summary)
        return _run(connection, run_id)


def interrupt_run(store: Store, run_id: str, summary: str) -> Run:
    """Stop a run that cannot finish, releasing its in-progress claims."""
    with store.connect(write=True) as connection:
        run = _run_row(connection, run_id)
        if run["status"] == "finished":
            raise WorkflowConflict("The run is finished")
        if run["status"] == "running":
            _interrupt(store, connection, run, summary)
        return _run(connection, run_id)
