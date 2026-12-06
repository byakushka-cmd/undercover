"""Runs of the UnderCover Agent: ownership, the cap, the budget and the to-do list."""

import json
import sqlite3
from collections import Counter
from datetime import datetime, timedelta

from backend.schemas import Run, RunCounts, RunInput, Todo
from backend.store import MissingRecord, Store
from backend.workflow import (
    STATUS_WORDS,
    WorkflowConflict,
    budget_spent,
    interrupt_claims,
    now,
    touch_run,
)

RUN_STALE_AFTER = timedelta(minutes=15)
RUN_BUDGET_BASE = timedelta(minutes=10)
RUN_BUDGET_PER_CLAIM = timedelta(minutes=20)
STALE_SUMMARY = (
    f"Interrupted: no activity for {RUN_STALE_AFTER // timedelta(minutes=1)} minutes"
)
TODO_RULES = {
    "pending": ("waiting",),
    "in_progress": ("waiting", "in_progress"),
    "completed": ("waiting_for_sign_off", "decided"),
    "left_for_handler": ("needs_handler",),
}
FINISHED_TODOS = {"completed", "left_for_handler"}


def _run_row(connection: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    if row is None:
        raise MissingRecord("Run not found")
    return row


def _require_running(row: sqlite3.Row) -> None:
    if row["status"] != "running":
        raise WorkflowConflict("run_not_running", f"The run is {row['status']}")


def _run_claims(connection: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return connection.execute(
        """SELECT claims.claim_id, claims.status, decisions.outcome,
                  payments.claim_id IS NOT NULL AS paid
           FROM run_claims
           JOIN claims USING (claim_id)
           LEFT JOIN decisions USING (claim_id)
           LEFT JOIN payments USING (claim_id)
           WHERE run_claims.run_id = ? ORDER BY claims.queue_position""",
        (run_id,),
    ).fetchall()


def _waiting(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT claim_id FROM claims WHERE status = 'waiting' ORDER BY queue_position"
    )
    return [row["claim_id"] for row in rows]


def _missed(connection: sqlite3.Connection, run: sqlite3.Row) -> list[str]:
    """List the claims the run must still work before it may finish."""
    waiting = _waiting(connection)
    if run["claim_id"] is not None:
        return [claim_id for claim_id in waiting if claim_id == run["claim_id"]]
    taken = _run_claims(connection, run["run_id"])
    if len(taken) < run["max_claims"]:
        return waiting
    return [row["claim_id"] for row in taken if row["status"] == "waiting"]


def _counts(connection: sqlite3.Connection, run: sqlite3.Row) -> RunCounts:
    taken = _run_claims(connection, run["run_id"])
    statuses = Counter(row["status"] for row in taken)
    waiting = _waiting(connection)
    if run["claim_id"] is not None:
        not_reached = [claim_id for claim_id in waiting if claim_id == run["claim_id"]]
        unused_slots = 0
    else:
        members = {row["claim_id"] for row in taken}
        not_reached = [row["claim_id"] for row in taken if row["status"] == "waiting"]
        others = sum(claim_id not in members for claim_id in waiting)
        unused_slots = min(run["max_claims"] - len(taken), others)
    return RunCounts(
        worked=len(taken),
        decided=statuses["decided"],
        waiting_for_sign_off=statuses["waiting_for_sign_off"],
        approved_unpaid=sum(
            row["status"] == "decided"
            and row["outcome"] == "approve"
            and not row["paid"]
            for row in taken
        ),
        left_for_handler=statuses["needs_handler"],
        not_reached=not_reached,
        unused_slots=unused_slots,
    )


def _todos(connection: sqlite3.Connection, run_id: str) -> list[Todo]:
    rows = connection.execute(
        "SELECT claim_id, content, status FROM run_todos"
        " WHERE run_id = ? ORDER BY position",
        (run_id,),
    )
    return [Todo.model_validate(dict(row)) for row in rows]


def _run(store: Store, connection: sqlite3.Connection, run_id: str) -> Run:
    row = _run_row(connection, run_id)
    running = row["status"] == "running"
    return Run.model_validate(
        {
            **dict(row),
            "counts": _counts(connection, row)
            if running
            else json.loads(row["counts"]),
            "budget_spent": running and budget_spent(store, row),
            "todos": _todos(connection, run_id),
            "claim_ids": [
                claim["claim_id"] for claim in _run_claims(connection, run_id)
            ],
            "missed": _missed(connection, row) if running else [],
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


def _stale(store: Store, run: sqlite3.Row) -> bool:
    return store.now() - datetime.fromisoformat(run["last_seen_at"]) >= RUN_STALE_AFTER


def _live_run(store: Store, connection: sqlite3.Connection) -> sqlite3.Row | None:
    """Interrupt every stale running run and return the one still alive, if any."""
    live = None
    for run in connection.execute(
        "SELECT * FROM runs WHERE status = 'running'"
    ).fetchall():
        if _stale(store, run):
            _interrupt(store, connection, run, STALE_SUMMARY)
        else:
            live = run
    return live


def _refuse_while_live(store: Store, connection: sqlite3.Connection) -> None:
    live = _live_run(store, connection)
    if live is not None:
        raise WorkflowConflict("run_busy", f"Run {live['run_id']} is still running")


def start_run(store: Store, data: RunInput) -> Run:
    """Open a run, after recovering an earlier run that went silent."""
    with store.connect(write=True) as connection:
        if connection.execute(
            "SELECT 1 FROM runs WHERE run_id = ?", (data.run_id,)
        ).fetchone():
            raise WorkflowConflict("run_exists", "A run with this ID already exists")
        if (
            data.claim_id is not None
            and not connection.execute(
                "SELECT 1 FROM claims WHERE claim_id = ?", (data.claim_id,)
            ).fetchone()
        ):
            raise MissingRecord("Claim not found")
        _refuse_while_live(store, connection)
        current = store.now()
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
        return _run(store, connection, data.run_id)


def get_run(store: Store, run_id: str) -> Run:
    """Read a run with its to-do list, its claims and the claims it has missed."""
    with store.connect() as connection:
        return _run(store, connection, run_id)


def current_run(store: Store) -> Run:
    """Read the latest run, recovering it first if it went silent."""
    with store.connect(write=True) as connection:
        _live_run(store, connection)
        row = connection.execute(
            "SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise MissingRecord("No runs yet")
        return _run(store, connection, row["run_id"])


def reseed(store: Store) -> None:
    """Rebuild the database unless a run is still alive, checked in one step."""

    def check(connection: sqlite3.Connection) -> None:
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runs'"
        ).fetchone():
            _refuse_while_live(store, connection)

    store.reseed(check)


def _check_todos(
    connection: sqlite3.Connection, run_id: str, todos: list[Todo]
) -> None:
    members = {row["claim_id"] for row in _run_claims(connection, run_id)}
    repeated = Counter(todo.claim_id for todo in todos if todo.claim_id)
    problems = [
        f"{claim_id} is listed twice" for claim_id, n in repeated.items() if n > 1
    ]
    for todo in todos:
        if todo.claim_id is None:
            continue
        row = connection.execute(
            "SELECT status FROM claims WHERE claim_id = ?", (todo.claim_id,)
        ).fetchone()
        if row is None:
            problems.append(f"{todo.claim_id} is not a claim")
        elif row["status"] not in TODO_RULES[todo.status]:
            status = STATUS_WORDS[row["status"]]
            problems.append(f"{todo.claim_id} can't be {todo.status}: it is {status}")
        elif todo.status in FINISHED_TODOS and todo.claim_id not in members:
            problems.append(f"{todo.claim_id} is not a claim of this run")
    if problems:
        raise WorkflowConflict("todo_invalid", "; ".join(problems))


def write_todos(store: Store, run_id: str, todos: list[Todo]) -> Run:
    """Replace a running run's to-do list after checking it against the claims."""
    with store.connect(write=True) as connection:
        _require_running(_run_row(connection, run_id))
        _check_todos(connection, run_id, todos)
        connection.execute("DELETE FROM run_todos WHERE run_id = ?", (run_id,))
        connection.executemany(
            "INSERT INTO run_todos VALUES (?, ?, ?, ?, ?)",
            (
                (run_id, position, todo.claim_id, todo.content, todo.status)
                for position, todo in enumerate(todos)
            ),
        )
        touch_run(store, connection, run_id)
        return _run(store, connection, run_id)


def finish_run(store: Store, run_id: str, summary: str) -> Run:
    """Finish a run once nothing is missed, in progress or left on its list."""
    with store.connect(write=True) as connection:
        run = _run_row(connection, run_id)
        _require_running(run)
        missed = _missed(connection, run)
        if missed:
            raise WorkflowConflict(
                "run_unfinished", f"Claims still to work: {', '.join(missed)}"
            )
        statuses = [row["status"] for row in _run_claims(connection, run_id)]
        if "in_progress" in statuses:
            raise WorkflowConflict(
                "run_unfinished", "A claim of this run is still in progress"
            )
        todos = _todos(connection, run_id)
        if any(todo.status in {"pending", "in_progress"} for todo in todos):
            raise WorkflowConflict(
                "run_unfinished", "The to-do list still has unfinished items"
            )
        if run["claim_id"] is None:
            ticked = {todo.claim_id for todo in todos if todo.status in FINISHED_TODOS}
            unticked = [
                row["claim_id"]
                for row in _run_claims(connection, run_id)
                if row["claim_id"] not in ticked
            ]
            if unticked:
                raise WorkflowConflict(
                    "run_unfinished",
                    f"No finished to-do item for {', '.join(unticked)}",
                )
        _close(store, connection, run, "finished", summary)
        return _run(store, connection, run_id)


def interrupt_run(store: Store, run_id: str, summary: str) -> Run:
    """Stop a run that cannot finish, releasing its in-progress claims."""
    with store.connect(write=True) as connection:
        run = _run_row(connection, run_id)
        if run["status"] == "finished":
            raise WorkflowConflict("run_finished", "The run is finished")
        if run["status"] == "running":
            _interrupt(store, connection, run, summary)
        return _run(store, connection, run_id)
