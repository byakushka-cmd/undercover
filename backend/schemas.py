"""Models exposed by the UnderCover API."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, JsonValue, StringConstraints, model_validator

ClaimStatus = Literal[
    "waiting", "in_progress", "waiting_for_sign_off", "decided", "needs_handler"
]
RunStatus = Literal["running", "finished", "interrupted"]
TodoStatus = Literal["pending", "in_progress", "completed", "left_for_handler"]
Outcome = Literal["approve", "decline", "refer"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Cents = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
EventType = Literal[
    "started",
    "claim_read",
    "document_searched",
    "section_read",
    "decided",
    "failed",
    "interrupted",
    "left_for_handler",
    "signed_off",
    "paid",
]


class ClaimState(BaseModel):
    claim_id: str
    status: ClaimStatus


class Decision(BaseModel):
    outcome: Outcome
    payout_cents: Cents
    reason: str
    policy_section: int
    policy_title: str
    policy_wording_version: str
    decided_at: str


class SignOff(BaseModel):
    handler_id: str
    handler_name: str
    signed_at: str


class Payment(BaseModel):
    amount_cents: Cents
    paid_at: str


class Activity(BaseModel):
    event_id: int
    run_id: str | None
    thread_id: str | None
    event_type: EventType
    detail: str
    document: str | None
    section: int | None
    occurred_at: str


class ClaimSummary(ClaimState):
    summary: str
    amount_claimed_cents: int
    outcome: Outcome | None
    failed_attempts: int
    run_id: str | None


class ClaimDetail(ClaimSummary):
    claim_type: str
    submitted_on: str
    incident_date: str
    incident_location: str
    story: str
    items: list[dict[str, JsonValue]]
    documents: list[dict[str, JsonValue]]
    customer: dict[str, JsonValue]
    policy: dict[str, JsonValue]
    plan: dict[str, JsonValue]
    add_ons: list[dict[str, JsonValue]]
    decision: Decision | None
    sign_off: SignOff | None
    payment: Payment | None
    activity: list[Activity]


class Handler(BaseModel):
    handler_id: str
    name: str
    can_approve_over_limit: bool


class ThreadInput(BaseModel):
    thread_id: Text


class StartInput(ThreadInput):
    run_id: Text


class ReleaseInput(ThreadInput):
    reason: Text


class DecisionInput(ThreadInput):
    outcome: Outcome
    payout_cents: Cents
    reason_sentences: Annotated[list[Text], Field(min_length=2, max_length=3)]
    policy_section: Annotated[int, Field(strict=True, gt=0)]

    @model_validator(mode="after")
    def validate_payout(self) -> "DecisionInput":
        """Require positive payouts only for approvals."""
        if (self.outcome == "approve") != (self.payout_cents > 0):
            raise ValueError(
                "Approvals require a positive payout and other decisions require zero"
            )
        return self


class SignOffInput(BaseModel):
    handler_id: Text


class PaymentInput(BaseModel):
    amount_cents: Cents


class DecisionResult(ClaimState):
    decision: Decision


class SignOffResult(ClaimState):
    sign_off: SignOff


class Instructions(BaseModel):
    queue: str
    claim: str


class SectionHeading(BaseModel):
    number: int
    title: str
    topics: list[str]


class SectionList(BaseModel):
    document: str
    version: str
    sections: list[SectionHeading]


class SectionText(BaseModel):
    document: str
    version: str
    number: int
    title: str
    text: str


class SearchResult(BaseModel):
    document: str
    number: int
    title: str
    snippet: str


class SearchInput(ThreadInput):
    query: Text


class SectionInput(ThreadInput):
    document: Text
    number: int


class RunInput(BaseModel):
    run_id: Text
    max_claims: Annotated[int, Field(strict=True, ge=1)]
    claim_id: Text | None

    @model_validator(mode="after")
    def validate_scope(self) -> "RunInput":
        """Limit a run scoped to one claim to that claim."""
        if self.claim_id is not None and self.max_claims != 1:
            raise ValueError("A run scoped to one claim has max_claims 1")
        return self


class Todo(BaseModel):
    claim_id: Text | None
    content: Text
    status: TodoStatus


class TodosInput(BaseModel):
    todos: list[Todo]


class SummaryInput(BaseModel):
    summary: Text


class RunCounts(BaseModel):
    worked: int
    decided: int
    waiting_for_sign_off: int
    approved_unpaid: int
    left_for_handler: int
    not_reached: list[str]
    unused_slots: int


class Run(BaseModel):
    run_id: str
    claim_id: str | None
    max_claims: int
    status: RunStatus
    summary: str | None
    counts: RunCounts
    budget_spent: bool
    started_at: str
    last_seen_at: str
    deadline_at: str
    finished_at: str | None
    todos: list[Todo]
    claim_ids: list[str]
    missed: list[str]
