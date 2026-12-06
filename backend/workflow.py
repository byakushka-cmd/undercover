"""Transactional claim transitions and the simulated payment guard."""

import sqlite3
from datetime import datetime
from typing import Literal, NamedTuple

from backend.documents import search
from backend.schemas import (
    Activity,
    ClaimDetail,
    ClaimState,
    ClaimStatus,
    Decision,
    DecisionInput,
    DecisionResult,
    EventType,
    Handler,
    Payment,
    SearchResult,
    SectionText,
    SignOff,
    SignOffResult,
)
from backend.store import SIGN_OFF_QUERY, MissingRecord, Store

ConflictCode = Literal[
    "run_not_running",
    "run_budget_spent",
    "run_scope",
    "cap_reached",
    "claim_not_waiting",
    "not_owner",
    "reads_missing",
    "run_exists",
    "run_busy",
    "run_finished",
    "run_unfinished",
    "todo_invalid",
    "sign_off_refused",
    "payment_refused",
]
STATUS_WORDS = {
    "waiting": "waiting",
    "in_progress": "in progress",
    "waiting_for_sign_off": "waiting for sign-off",
    "decided": "decided",
    "needs_handler": "left for a handler",
}


class WorkflowConflict(Exception):
    """Identify an action disallowed by the saved state, with a stable code."""

    def __init__(self, code: ConflictCode, detail: str) -> None:
        super().__init__(detail)
        self.code = code


class InvalidDecision(Exception):
    """Identify a decision that references unavailable policy wording."""


MAX_FAILED_ATTEMPTS = 2
CLAIM_QUERY = """
SELECT claims.status, claims.active_thread_id, claims.run_id,
       claims.failed_attempts, runs.status AS run_status
FROM claims LEFT JOIN runs ON runs.run_id = claims.run_id
WHERE claims.claim_id = ?
"""


def _claim_row(connection: sqlite3.Connection, claim_id: str) -> sqlite3.Row:
    row = connection.execute(CLAIM_QUERY, (claim_id,)).fetchone()
    if row is None:
        raise MissingRecord("Claim not found")
    return row


def _require_owner(row: sqlite3.Row, thread_id: str) -> None:
    if row["status"] != "in_progress" or row["active_thread_id"] != thread_id:
        raise WorkflowConflict(
            "not_owner", "This thread does not own an in-progress claim"
        )
    if row["run_status"] != "running":
        raise WorkflowConflict(
            "run_not_running", "The run that holds this claim is no longer running"
        )


def now(store: Store) -> str:
    """Return the store's current time as an ISO timestamp."""
    return store.now().isoformat()


def touch_run(store: Store, connection: sqlite3.Connection, run_id: str) -> None:
    """Record that a run is still working."""
    connection.execute(
        "UPDATE runs SET last_seen_at = ? WHERE run_id = ?", (now(store), run_id)
    )


class Event(NamedTuple):
    claim_id: str
    run_id: str | None
    thread_id: str | None
    event_type: EventType
    detail: str = ""
    document: str | None = None
    section: int | None = None


def add_event(store: Store, connection: sqlite3.Connection, event: Event) -> Activity:
    """Record one event on a claim's activity."""
    occurred_at = now(store)
    event_id = connection.execute(
        """INSERT INTO claim_activity
           (claim_id, run_id, thread_id, event_type, detail, document, section,
            occurred_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING event_id""",
        (*event, occurred_at),
    ).fetchone()[0]
    return Activity(
        event_id=event_id,
        run_id=event.run_id,
        thread_id=event.thread_id,
        event_type=event.event_type,
        detail=event.detail,
        document=event.document,
        section=event.section,
        occurred_at=occurred_at,
    )


def owned_claim(
    store: Store, connection: sqlite3.Connection, claim_id: str, thread_id: str
) -> sqlite3.Row:
    """Check that the thread holds the claim in a running run, and touch the run."""
    row = _claim_row(connection, claim_id)
    _require_owner(row, thread_id)
    touch_run(store, connection, row["run_id"])
    return row


def _set_status(
    connection: sqlite3.Connection, claim_id: str, status: ClaimStatus
) -> None:
    connection.execute(
        "UPDATE claims SET status = ?, active_thread_id = NULL WHERE claim_id = ?",
        (status, claim_id),
    )


def _check_run(
    store: Store,
    connection: sqlite3.Connection,
    claim: sqlite3.Row,
    claim_id: str,
    run_id: str,
) -> None:
    run = connection.execute(
        "SELECT * FROM runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    if run is None or run["status"] != "running":
        raise WorkflowConflict("run_not_running", "This run is not running")
    if run["claim_id"] is not None and run["claim_id"] != claim_id:
        raise WorkflowConflict("run_scope", f"This run is only for {run['claim_id']}")
    if budget_spent(store, run):
        raise WorkflowConflict("run_budget_spent", "Run budget spent")
    if claim["status"] != "waiting":
        raise WorkflowConflict(
            "claim_not_waiting", f"The claim is {STATUS_WORDS[claim['status']]}"
        )
    members = {
        row["claim_id"]
        for row in connection.execute(
            "SELECT claim_id FROM run_claims WHERE run_id = ?", (run_id,)
        )
    }
    if claim_id not in members and len(members) >= run["max_claims"]:
        raise WorkflowConflict("cap_reached", "The run has reached its cap")


def budget_spent(store: Store, run: sqlite3.Row) -> bool:
    """Tell whether a run is past its deadline."""
    return store.now() > datetime.fromisoformat(run["deadline_at"])


def start(store: Store, claim_id: str, run_id: str, thread_id: str) -> ClaimState:
    """Assign a waiting claim to a thread of a running run."""
    with store.connect(write=True) as connection:
        claim = _claim_row(connection, claim_id)
        if (
            claim["status"] == "in_progress"
            and claim["active_thread_id"] == thread_id
            and claim["run_id"] == run_id
            and claim["run_status"] == "running"
        ):
            return ClaimState(claim_id=claim_id, status="in_progress")
        _check_run(store, connection, claim, claim_id, run_id)
        connection.execute(
            """UPDATE claims SET status = 'in_progress', active_thread_id = ?,
                                 run_id = ?
               WHERE claim_id = ?""",
            (thread_id, run_id, claim_id),
        )
        connection.execute(
            "INSERT OR IGNORE INTO run_claims VALUES (?, ?)", (run_id, claim_id)
        )
        add_event(store, connection, Event(claim_id, run_id, thread_id, "started"))
        touch_run(store, connection, run_id)
        return ClaimState(claim_id=claim_id, status="in_progress")


def release(store: Store, claim_id: str, thread_id: str, reason: str) -> ClaimState:
    """Return a failed claim to the queue, or leave it for a handler."""
    with store.connect(write=True) as connection:
        row = owned_claim(store, connection, claim_id, thread_id)
        failed_attempts = row["failed_attempts"] + 1
        status: ClaimStatus = (
            "needs_handler" if failed_attempts >= MAX_FAILED_ATTEMPTS else "waiting"
        )
        connection.execute(
            "UPDATE claims SET failed_attempts = ? WHERE claim_id = ?",
            (failed_attempts, claim_id),
        )
        _set_status(connection, claim_id, status)
        run_id = row["run_id"]
        add_event(
            store, connection, Event(claim_id, run_id, thread_id, "failed", reason)
        )
        if status == "needs_handler":
            add_event(
                store,
                connection,
                Event(claim_id, run_id, thread_id, "left_for_handler"),
            )
        return ClaimState(claim_id=claim_id, status=status)


def interrupt_claims(
    store: Store, connection: sqlite3.Connection, run_id: str, reason: str
) -> None:
    """Return a run's in-progress claims to the queue without counting a failure."""
    claims = connection.execute(
        "SELECT claim_id, active_thread_id FROM claims"
        " WHERE run_id = ? AND status = 'in_progress'",
        (run_id,),
    ).fetchall()
    for claim in claims:
        _set_status(connection, claim["claim_id"], "waiting")
        add_event(
            store,
            connection,
            Event(
                claim["claim_id"],
                run_id,
                claim["active_thread_id"],
                "interrupted",
                reason,
            ),
        )


def decide(store: Store, claim_id: str, data: DecisionInput) -> DecisionResult:
    """Save one decision and move the claim to its next status."""
    policy_title = store.policy_sections.get(data.policy_section)
    if policy_title is None:
        raise InvalidDecision("Policy section is absent from the wording")
    decision = Decision(
        outcome=data.outcome,
        payout_cents=data.payout_cents,
        reason=" ".join(data.reason_sentences),
        policy_section=data.policy_section,
        policy_title=policy_title,
        policy_wording_version=store.wording.version,
        decided_at=now(store),
    )
    status = (
        "waiting_for_sign_off"
        if data.payout_cents > store.approval_limit_cents
        else "decided"
    )
    with store.connect(write=True) as connection:
        row = owned_claim(store, connection, claim_id, data.thread_id)
        _require_reads(connection, claim_id, data.thread_id, data.policy_section)
        connection.execute(
            """INSERT INTO decisions VALUES
               (:claim_id, :outcome, :payout_cents, :reason, :policy_section,
                :policy_title, :policy_wording_version, :decided_at)""",
            {"claim_id": claim_id, **decision.model_dump()},
        )
        _set_status(connection, claim_id, status)
        add_event(
            store, connection, Event(claim_id, row["run_id"], data.thread_id, "decided")
        )
        return DecisionResult(claim_id=claim_id, status=status, decision=decision)


def handlers(store: Store) -> list[Handler]:
    """List the seeded handlers and their sign-off permissions."""
    with store.connect() as connection:
        return [
            Handler.model_validate(dict(row))
            for row in connection.execute("SELECT * FROM handlers ORDER BY handler_id")
        ]


def sign_off(store: Store, claim_id: str, handler_id: str) -> SignOffResult:
    """Record sign-off for an approved payout that exceeds the limit."""
    with store.connect(write=True) as connection:
        row = _claim_row(connection, claim_id)
        if row["status"] != "waiting_for_sign_off":
            raise WorkflowConflict(
                "sign_off_refused", "This claim is not waiting for sign-off"
            )
        handler = connection.execute(
            "SELECT name, can_approve_over_limit FROM handlers WHERE handler_id = ?",
            (handler_id,),
        ).fetchone()
        if handler is None:
            raise MissingRecord("Handler not found")
        if not handler["can_approve_over_limit"]:
            raise WorkflowConflict(
                "sign_off_refused", "This handler cannot approve over-limit payouts"
            )
        signed_at = now(store)
        connection.execute(
            "INSERT INTO sign_offs VALUES (?, ?, ?)", (claim_id, handler_id, signed_at)
        )
        _set_status(connection, claim_id, "decided")
        add_event(store, connection, Event(claim_id, None, None, "signed_off"))
        return SignOffResult(
            claim_id=claim_id,
            status="decided",
            sign_off=SignOff(
                handler_id=handler_id, handler_name=handler["name"], signed_at=signed_at
            ),
        )


def pay(store: Store, claim_id: str, amount_cents: int) -> Payment:
    """Check the saved approval and simulate payment once."""
    with store.connect(write=True) as connection:
        row = _claim_row(connection, claim_id)
        decision = connection.execute(
            "SELECT outcome, payout_cents FROM decisions WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        if decision is None or decision["outcome"] != "approve":
            raise WorkflowConflict(
                "payment_refused", "Payment requires an approved decision"
            )
        if row["status"] == "waiting_for_sign_off" or (
            decision["payout_cents"] > store.approval_limit_cents
            and connection.execute(SIGN_OFF_QUERY, (claim_id,)).fetchone() is None
        ):
            raise WorkflowConflict(
                "payment_refused", "Payment requires handler sign-off"
            )
        if amount_cents != decision["payout_cents"]:
            raise WorkflowConflict(
                "payment_refused", "Payment amount must match the approved payout"
            )
        existing = connection.execute(
            "SELECT * FROM payments WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        if existing is not None:
            return Payment.model_validate(dict(existing))
        paid_at = now(store)
        connection.execute(
            "INSERT INTO payments VALUES (?, ?, ?)", (claim_id, amount_cents, paid_at)
        )
        add_event(store, connection, Event(claim_id, None, None, "paid"))
        return Payment(amount_cents=amount_cents, paid_at=paid_at)


def _require_reads(
    connection: sqlite3.Connection, claim_id: str, thread_id: str, section: int
) -> None:
    reads = connection.execute(
        """SELECT event_type, document, section FROM claim_activity
           WHERE claim_id = ? AND thread_id = ?""",
        (claim_id, thread_id),
    ).fetchall()
    if not any(read["event_type"] == "claim_read" for read in reads):
        raise WorkflowConflict("reads_missing", "Read the claim before deciding it")
    if not any(
        read["event_type"] == "section_read"
        and read["document"] == "policy_wording"
        and read["section"] == section
        for read in reads
    ):
        raise WorkflowConflict(
            "reads_missing", f"Read policy wording section {section} before citing it"
        )


def _record(store: Store, connection: sqlite3.Connection, event: Event) -> None:
    row = owned_claim(store, connection, event.claim_id, event.thread_id or "")
    add_event(store, connection, event._replace(run_id=row["run_id"]))


def read_claim(store: Store, claim_id: str, thread_id: str) -> ClaimDetail:
    """Read a claim for the thread that holds it, and record the read with it."""
    with store.connect(write=True) as connection:
        _record(store, connection, Event(claim_id, None, thread_id, "claim_read"))
        return store.claim_detail(connection, claim_id)


def search_documents(
    store: Store, claim_id: str, thread_id: str, query: str
) -> list[SearchResult]:
    """Search both documents for the thread that holds a claim, and record it."""
    with store.connect(write=True) as connection:
        event = Event(claim_id, None, thread_id, "document_searched", query)
        _record(store, connection, event)
    return search(list(store.documents.values()), query)


def read_section(
    store: Store, claim_id: str, thread_id: str, document: str, number: int
) -> SectionText:
    """Read one section for the thread that holds a claim, and record it."""
    source = store.documents.get(document)
    if source is None or number not in source.sections:
        raise MissingRecord("Section not found")
    with store.connect(write=True) as connection:
        event = Event(
            claim_id,
            None,
            thread_id,
            "section_read",
            source.label(number),
            document,
            number,
        )
        _record(store, connection, event)
    return source.section(number)
