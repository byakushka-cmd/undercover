"""SQLite storage for the claims pilot."""

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from backend.documents import Document
from backend.schemas import ClaimDetail, ClaimSummary

ROOT = Path(__file__).resolve().parents[1]
SEED_FILES = (
    "company.json",
    "plans.json",
    "customers.json",
    "policies.json",
    "handlers.json",
    "claims.json",
    "policy_wording.md",
    "claims_manual.md",
)
MONEY_FIELDS = {
    "amount",
    "amount_claimed",
    "amount_paid",
    "trip_cost",
    "trip_cancellation_max",
    "trip_delay_max",
    "baggage_delay_max",
    "baggage_max",
    "per_item_limit",
    "passport_max",
    "emergency_medical_max",
    "deductible",
    "electronics_per_item_limit",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS add_ons (
    add_on_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS policies (
    policy_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers,
    plan_id TEXT NOT NULL REFERENCES plans,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handlers (
    handler_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    can_approve_over_limit INTEGER NOT NULL CHECK (can_approve_over_limit IN (0, 1))
);
CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT PRIMARY KEY,
    policy_id TEXT NOT NULL REFERENCES policies,
    customer_id TEXT NOT NULL REFERENCES customers,
    queue_position INTEGER NOT NULL UNIQUE,
    summary TEXT NOT NULL,
    amount_claimed_cents INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting'
        CHECK (status IN ('waiting', 'in_progress', 'waiting_for_sign_off',
                          'decided', 'needs_handler')),
    active_thread_id TEXT,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    run_id TEXT REFERENCES runs,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    claim_id TEXT REFERENCES claims,
    max_claims INTEGER NOT NULL CHECK (max_claims >= 1),
    status TEXT NOT NULL CHECK (status IN ('running', 'finished', 'interrupted')),
    summary TEXT,
    counts TEXT,
    started_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS run_claims (
    run_id TEXT NOT NULL REFERENCES runs,
    claim_id TEXT NOT NULL REFERENCES claims,
    PRIMARY KEY (run_id, claim_id)
);
CREATE TABLE IF NOT EXISTS run_todos (
    run_id TEXT NOT NULL REFERENCES runs,
    position INTEGER NOT NULL,
    claim_id TEXT REFERENCES claims,
    content TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'in_progress', 'completed', 'left_for_handler')),
    PRIMARY KEY (run_id, position)
);
CREATE TABLE IF NOT EXISTS decisions (
    claim_id TEXT PRIMARY KEY REFERENCES claims,
    outcome TEXT NOT NULL CHECK (outcome IN ('approve', 'decline', 'refer')),
    payout_cents INTEGER NOT NULL CHECK (payout_cents >= 0),
    reason TEXT NOT NULL,
    policy_section INTEGER NOT NULL,
    policy_title TEXT NOT NULL,
    policy_wording_version TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sign_offs (
    claim_id TEXT PRIMARY KEY REFERENCES decisions,
    handler_id TEXT NOT NULL REFERENCES handlers,
    signed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    claim_id TEXT PRIMARY KEY REFERENCES decisions,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    paid_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claim_activity (
    event_id INTEGER PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES claims,
    run_id TEXT REFERENCES runs,
    thread_id TEXT,
    event_type TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    document TEXT,
    section INTEGER,
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS claim_activity_claim ON claim_activity(claim_id)
"""
REQUIRED_COLUMNS = {
    "claims": "failed_attempts",
    "claim_activity": "run_id",
    "run_claims": "claim_id",
}
DETAIL_QUERY = """
SELECT claims.*, customers.payload AS customer, policies.payload AS policy,
       plans.payload AS plan, decisions.outcome
FROM claims
JOIN policies ON policies.policy_id = claims.policy_id
JOIN customers ON customers.customer_id = claims.customer_id
JOIN plans ON plans.plan_id = policies.plan_id
LEFT JOIN decisions ON decisions.claim_id = claims.claim_id
WHERE claims.claim_id = ?
"""
EARLIER_CLAIMS_QUERY = """
SELECT claims.payload, claims.queue_position, decisions.outcome,
       payments.amount_cents AS paid
FROM claims
LEFT JOIN decisions USING (claim_id)
LEFT JOIN payments USING (claim_id)
WHERE claims.customer_id = ? AND claims.claim_id != ?
ORDER BY claims.queue_position
"""
HISTORY_OUTCOMES = {"approve": "approved", "decline": "declined", "refer": "referred"}
SIGN_OFF_QUERY = """
SELECT sign_offs.handler_id, handlers.name AS handler_name, sign_offs.signed_at
FROM sign_offs JOIN handlers USING (handler_id) WHERE sign_offs.claim_id = ?
"""


def _earlier_claims(connection: sqlite3.Connection, row: sqlite3.Row) -> list[dict]:
    """Describe the customer's claims in the queue filed before this one."""
    filed = (json.loads(row["payload"])["submitted_on"], row["queue_position"])
    history = []
    for other in connection.execute(
        EARLIER_CLAIMS_QUERY, (row["customer_id"], row["claim_id"])
    ):
        claim = json.loads(other["payload"])
        if (claim["submitted_on"], other["queue_position"]) >= filed:
            continue
        history.append(
            {
                "claim_id": claim["claim_id"],
                "filed_on": claim["submitted_on"],
                "incident_date": claim["incident_date"],
                "claim_type": claim["claim_type"],
                "summary": claim["summary"],
                "outcome": HISTORY_OUTCOMES.get(other["outcome"], "open"),
                "amount_paid_cents": other["paid"] or 0,
            }
        )
    return history


class MissingRecord(Exception):
    """Identify an unknown claim or related record."""


class OutdatedDatabase(Exception):
    """Identify a database created before the current schema."""


def database_path() -> Path:
    """Locate the SQLite file, from `UNDERCOVER_DB` or the repo root."""
    return Path(os.getenv("UNDERCOVER_DB") or ROOT / "undercover.sqlite3")


def row_dict(row: sqlite3.Row | None) -> dict | None:
    """Convert an optional SQLite row to a response record."""
    return dict(row) if row is not None else None


def _cents(amount: int | Decimal) -> int:
    return int(amount * 100)


def _normalize(value: object) -> object:
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    if isinstance(value, dict):
        return {
            f"{key}_cents" if key in MONEY_FIELDS else key: (
                _cents(item) if key in MONEY_FIELDS else _normalize(item)
            )
            for key, item in value.items()
        }
    return value


class Store:
    """Load operational records and keep workflow data in SQLite."""

    def __init__(self, path: Path, data_dir: Path = ROOT / "data") -> None:
        self.path = path
        self.data_dir = data_dir
        self.now = lambda: datetime.now(UTC)
        company = self._read("company.json")
        self.approval_limit_cents = _cents(company["payout_approval_limit"])
        self.wording = Document.parse(
            "policy_wording",
            company["policy_wording_version"],
            self._read_text("policy_wording.md"),
        )
        self.manual = Document.parse(
            "claims_manual",
            company["claims_manual_version"],
            self._read_text("claims_manual.md"),
        )
        self.documents = {"policy_wording": self.wording, "claims_manual": self.manual}
        self.policy_sections = {
            number: section.title for number, section in self.wording.sections.items()
        }

    def _read_text(self, name: str) -> str:
        if name not in SEED_FILES:
            raise ValueError(f"Unexpected seed file {name}")
        return (self.data_dir / name).read_text(encoding="utf-8")

    def _read(self, name: str):
        return json.loads(self._read_text(name), parse_float=Decimal)

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """Open one transaction: a consistent read, or a serialized write."""
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection

    def initialize(self) -> None:
        """Create the schema and seed a new database."""
        with self.connect(write=True) as connection:
            if self._outdated(connection):
                raise OutdatedDatabase(
                    "Database predates the current schema:"
                    " run `uv run -m backend.reseed`"
                )
            self._create(connection)
        with self.connect(write=True) as connection:
            self._seed_if_empty(connection)

    def reseed(self, check: Callable[[sqlite3.Connection], None]) -> None:
        """Rebuild the database in one transaction, once `check` allows it."""
        with self.connect(write=True) as connection:
            check(connection)
            connection.execute("PRAGMA defer_foreign_keys = ON")
            for name in self._tables(connection):
                connection.execute(f'DROP TABLE "{name}"')
            self._create(connection)
            self._seed_if_empty(connection)

    @staticmethod
    def _tables(connection: sqlite3.Connection) -> set[str]:
        return {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name NOT LIKE 'sqlite_%'"
            )
        }

    def _outdated(self, connection: sqlite3.Connection) -> bool:
        if "claims" not in self._tables(connection):
            return False
        return any(
            column
            not in {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            for table, column in REQUIRED_COLUMNS.items()
        )

    def _create(self, connection: sqlite3.Connection) -> None:
        for statement in SCHEMA.split(";"):
            connection.execute(statement)

    def _seed_if_empty(self, connection: sqlite3.Connection) -> None:
        if connection.execute("SELECT 1 FROM claims LIMIT 1").fetchone() is None:
            self._seed(connection)

    def _seed(self, connection: sqlite3.Connection) -> None:
        plans = self._read("plans.json")
        connection.executemany(
            "INSERT INTO plans VALUES (?, ?)",
            ((item["plan"], json.dumps(_normalize(item))) for item in plans["plans"]),
        )
        connection.executemany(
            "INSERT INTO add_ons VALUES (?, ?)",
            (
                (item["add_on"], json.dumps(_normalize(item)))
                for item in plans["add_ons"]
            ),
        )
        connection.executemany(
            "INSERT INTO customers VALUES (?, ?)",
            (
                (item["customer_id"], json.dumps(_normalize(item)))
                for item in self._read("customers.json")
            ),
        )
        connection.executemany(
            "INSERT INTO policies VALUES (?, ?, ?, ?)",
            (
                (
                    item["policy_id"],
                    item["customer_id"],
                    item["plan"],
                    json.dumps(_normalize(item)),
                )
                for item in self._read("policies.json")
            ),
        )
        connection.executemany(
            "INSERT INTO handlers VALUES (?, ?, ?)",
            (
                (item["handler_id"], item["name"], item["can_approve_over_limit"])
                for item in self._read("handlers.json")
            ),
        )
        connection.executemany(
            """INSERT INTO claims
               (claim_id, policy_id, customer_id, queue_position, summary,
                amount_claimed_cents, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                (
                    item["claim_id"],
                    item["policy_id"],
                    item["customer_id"],
                    position,
                    item["summary"],
                    _cents(item["amount_claimed"]),
                    json.dumps(_normalize(item)),
                )
                for position, item in enumerate(self._read("claims.json"))
            ),
        )

    def list_claims(self) -> list[ClaimSummary]:
        """Read claim summaries in queue order."""
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT claims.claim_id, summary, amount_claimed_cents,
                              status, outcome, failed_attempts, run_id
                       FROM claims LEFT JOIN decisions USING (claim_id)
                       ORDER BY queue_position"""
            )
            return [ClaimSummary.model_validate(dict(row)) for row in rows]

    def get_claim(self, claim_id: str) -> ClaimDetail:
        """Read full claim evidence with its policy and customer."""
        with self.connect() as connection:
            return self.claim_detail(connection, claim_id)

    @staticmethod
    def claim_detail(connection: sqlite3.Connection, claim_id: str) -> ClaimDetail:
        """Read full claim evidence within the caller's transaction."""
        row = connection.execute(DETAIL_QUERY, (claim_id,)).fetchone()
        if row is None:
            raise MissingRecord("Claim not found")
        policy = json.loads(row["policy"])
        customer = json.loads(row["customer"])
        add_ons = {
            item["add_on_id"]: json.loads(item["payload"])
            for item in connection.execute("SELECT add_on_id, payload FROM add_ons")
        }
        decision = connection.execute(
            "SELECT * FROM decisions WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        sign_off = connection.execute(SIGN_OFF_QUERY, (claim_id,)).fetchone()
        payment = connection.execute(
            "SELECT * FROM payments WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        activity = connection.execute(
            "SELECT * FROM claim_activity WHERE claim_id = ? ORDER BY event_id",
            (claim_id,),
        )
        return ClaimDetail.model_validate(
            {
                **json.loads(row["payload"]),
                "status": row["status"],
                "outcome": row["outcome"],
                "failed_attempts": row["failed_attempts"],
                "run_id": row["run_id"],
                "customer": {
                    **customer,
                    "previous_claims": [
                        *customer["previous_claims"],
                        *_earlier_claims(connection, row),
                    ],
                },
                "policy": policy,
                "plan": json.loads(row["plan"]),
                "add_ons": [add_ons[key] for key in policy["add_ons"]],
                "decision": row_dict(decision),
                "sign_off": row_dict(sign_off),
                "payment": row_dict(payment),
                "activity": [dict(event) for event in activity],
            }
        )
