"""The claim agent: works one claim from a clean start through the claims API."""

import json
import os
from collections.abc import Callable, Sequence
from time import monotonic
from typing import Any, Literal, NamedTuple
from urllib.parse import quote
from uuid import uuid4

import httpx
import openai
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.errors import GraphRecursionError
from pydantic import SecretStr

from agent import api

load_dotenv()

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash"
MODEL_TIMEOUT = 90
MODEL_RETRIES = 2
CLAIM_CALL_LIMIT = 20
CLAIM_ATTEMPT_BUDGET = 300
STEPS_PER_MODEL_CALL = 6
REASON_LIMIT = 200
RUN_ENDING_CODES = {"run_not_running", "run_budget_spent"}
SETUP_ERRORS = (
    openai.AuthenticationError,
    openai.PermissionDeniedError,
    openai.NotFoundError,
)

EVIDENCE_FIELDS = (
    "claim_id",
    "claim_type",
    "submitted_on",
    "incident_date",
    "incident_location",
    "summary",
    "story",
    "amount_claimed_cents",
    "items",
    "documents",
    "policy",
    "plan",
    "add_ons",
)
DocumentName = Literal["policy_wording", "claims_manual"]
Clock = Callable[[], float]
OutcomeKind = Literal["decided", "unpaid", "refused", "failed", "left_for_handler"]


class RunError(Exception):
    """Report an agent run that could not finish."""


class SetupError(RunError):
    """Report a model that can't be used: no key, a bad key, model or permission."""


class ClaimRefused(RunError):
    """Report a claim the backend would not start."""

    def __init__(self, refused: api.Refused) -> None:
        super().__init__(refused.detail)
        self.code = refused.code


class ClaimFailed(RunError):
    """Report a claim that failed before a decision and was released."""

    def __init__(self, reason: str, left_for_handler: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.left_for_handler = left_for_handler


class RunInterrupted(RunError):
    """Report that this thread no longer holds the claim: its run was stopped."""


class RunEnded(Exception):
    """Report that the run can't go on: stopped, out of budget or unreachable."""


class BudgetExceeded(Exception):
    """Report a claim attempt that ran out of time."""


class Outcome(NamedTuple):
    """What one attempt at a claim came to, with the detail for its report."""

    claim_id: str
    kind: OutcomeKind
    detail: str

    @property
    def line(self) -> str:
        """Report the outcome in one line."""
        if self.kind == "refused":
            return f"{self.claim_id}: not started, {self.detail}"
        if self.kind == "failed":
            return f"{self.claim_id}: failed ({self.detail}), back in the queue"
        if self.kind == "left_for_handler":
            return f"{self.claim_id}: failed ({self.detail}), left for a handler"
        return f"{self.claim_id}: {self.detail}"


class ClaimBudget(AgentMiddleware):
    """Stop a claim attempt once its wall-clock budget is spent."""

    def __init__(self, seconds: float, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.deadline = clock() + seconds

    def before_model(self, state, runtime) -> None:
        """Refuse another model call after the deadline."""
        if self.clock() > self.deadline:
            raise BudgetExceeded("claim budget spent")


def model() -> ChatOpenAI:
    """Return the configured OpenRouter model with its timeout and retries."""
    key = os.getenv("OPENROUTER_API_KEY")
    if not key:
        raise SetupError("Set OPENROUTER_API_KEY in .env to use the OpenRouter model")
    name = os.getenv("MODEL_NAME")
    return ChatOpenAI(
        model=name or DEFAULT_MODEL,
        base_url=OPENROUTER_BASE_URL,
        api_key=SecretStr(key),
        reasoning_effort=None if name else "low",
        timeout=MODEL_TIMEOUT,
        max_retries=MODEL_RETRIES,
    )


def claim_middleware(clock: Clock) -> Sequence[AgentMiddleware[Any, Any]]:
    """Bound one claim attempt in time and in model calls."""
    return [
        ClaimBudget(CLAIM_ATTEMPT_BUDGET, clock),
        ModelCallLimitMiddleware(run_limit=CLAIM_CALL_LIMIT, exit_behavior="error"),
    ]


def _tools(client: httpx.Client, path: str, thread_id: str) -> list:
    thread = {"thread_id": thread_id}

    @tool
    def get_claim() -> str:
        """Read the claim: story, items, documents, policy, plan, add-ons, history."""
        claim = api.post(client, f"{path}/read", thread, retry=True)
        evidence = {key: claim[key] for key in EVIDENCE_FIELDS}
        evidence["customer_name"] = claim["customer"]["name"]
        evidence["previous_claims"] = claim["customer"]["previous_claims"]
        return "Money fields ending in _cents are integer USD cents.\n" + json.dumps(
            evidence, ensure_ascii=False
        )

    @tool
    def list_sections(document: DocumentName) -> str:
        """List the numbered sections of a document with the topics they cover."""
        return json.dumps(api.get(client, f"/api/documents/{document}/sections"))

    @tool
    def search_documents(query: str) -> str:
        """Search the policy wording and the claims manual for sections on a topic."""
        body = {**thread, "query": query}
        return json.dumps(api.post(client, f"{path}/search", body, retry=True))

    @tool
    def read_section(document: DocumentName, number: int) -> str:
        """Read one numbered section of the policy wording or the claims manual."""
        body = {**thread, "document": document, "number": number}
        try:
            section = api.post(client, f"{path}/sections", body, retry=True)
        except api.Refused as refused:
            if refused.status != httpx.codes.NOT_FOUND:
                raise
            return f"There is no section {number} in {document}."
        return f"{document} {number}. {section['title']}\n\n{section['text']}"

    @tool
    def record_decision(
        outcome: Literal["approve", "decline", "refer"],
        payout_cents: int,
        reason_sentences: list[str],
        policy_section: int,
    ) -> str:
        """Save this claim's decision, explanation, payout and cited wording section."""
        body = {
            **thread,
            "outcome": outcome,
            "payout_cents": payout_cents,
            "reason_sentences": reason_sentences,
            "policy_section": policy_section,
        }
        try:
            api.post(client, f"{path}/decision", body)
        except api.Refused as refused:
            if refused.status == httpx.codes.CONFLICT:
                return f"Decision refused: {refused.detail}"
            return f"Decision rejected. Correct the fields and try again. {refused}"
        return "Decision saved."

    return [get_claim, list_sections, search_documents, read_section, record_decision]


def _invoke(
    claim_id: str, tools: list, llm: BaseChatModel, instructions: str, clock: Clock
) -> None:
    agent = create_agent(
        llm,
        tools=tools,
        system_prompt=instructions,
        middleware=claim_middleware(clock),
    )
    agent.invoke(
        {"messages": [{"role": "user", "content": f"Decide claim {claim_id}."}]},
        config={"recursion_limit": STEPS_PER_MODEL_CALL * (CLAIM_CALL_LIMIT + 1)},
    )


def failure_reason(error: Exception) -> str:
    """Name why a claim attempt failed, briefly."""
    if isinstance(error, openai.APITimeoutError | httpx.TimeoutException):
        return "timeout"
    if isinstance(error, BudgetExceeded):
        return "claim budget spent"
    if isinstance(error, ModelCallLimitExceededError):
        return "model call limit reached"
    if isinstance(error, GraphRecursionError):
        return "step limit reached"
    return (str(error) or type(error).__name__)[:REASON_LIMIT]


def _by_thread(claim: dict, event_type: str, thread_id: str) -> bool:
    return any(
        event["event_type"] == event_type and event["thread_id"] == thread_id
        for event in claim["activity"]
    )


def _owned_decision(client: httpx.Client, path: str, thread_id: str) -> dict | None:
    """Read the claim if this thread decided it; a decision by another is refused."""
    claim = api.get(client, path)
    if claim["decision"] is None:
        return None
    if not _by_thread(claim, "decided", thread_id):
        raise RunInterrupted("Another thread decided this claim")
    return claim


def _release(client: httpx.Client, path: str, thread_id: str, reason: str) -> str:
    """Release the claim with a failure; if the response is lost, read what happened."""
    body = {"thread_id": thread_id, "reason": reason}
    try:
        try:
            return api.post(client, f"{path}/release", body)["status"]
        except httpx.TransportError:
            claim = api.get(client, path)
            if _by_thread(claim, "failed", thread_id) and claim["status"] != (
                "in_progress"
            ):
                return claim["status"]
            return api.post(client, f"{path}/release", body)["status"]
    except api.Refused as refused:
        raise RunInterrupted(refused.detail) from refused


def _decision(
    client: httpx.Client, path: str, thread_id: str, attempt: Callable[[], None]
) -> dict:
    try:
        attempt()
        claim = _owned_decision(client, path, thread_id)
        if claim is None:
            raise RunError("The agent finished without recording a decision")
    except SETUP_ERRORS as error:
        raise SetupError(str(error)) from error
    except RunInterrupted:
        raise
    except Exception as error:
        claim = _owned_decision(client, path, thread_id)
        if claim is not None:
            return claim
        reason = failure_reason(error)
        status = _release(client, path, thread_id, reason)
        raise ClaimFailed(reason, status == "needs_handler") from error
    return claim


def _pay(client: httpx.Client, path: str, amount_cents: int):
    body = {"amount_cents": amount_cents}
    try:
        return api.post(client, f"{path}/payment", body)
    except httpx.TransportError:
        saved = api.get(client, path)["payment"]
        return saved if saved is not None else api.post(client, f"{path}/payment", body)


def _start(client: httpx.Client, path: str, body: dict[str, str]) -> None:
    try:
        api.post(client, f"{path}/start", body, retry=True)
    except api.Refused as refused:
        raise ClaimRefused(refused) from refused


def _path(claim_id: str) -> str:
    return f"/api/claims/{quote(claim_id, safe='')}"


def run(
    claim_id: str,
    thread_id: str,
    run_id: str,
    llm: BaseChatModel | None = None,
    clock: Clock = monotonic,
) -> dict:
    """Work one claim within a run from a clean thread and return its saved result."""
    path = _path(claim_id)
    with api.backend() as client:
        instructions = api.get(client, "/api/agent-instructions")["claim"]
        chat = llm or model()
        _start(client, path, {"thread_id": thread_id, "run_id": run_id})
        tools = _tools(client, path, thread_id)
        claim = _decision(
            client,
            path,
            thread_id,
            lambda: _invoke(claim_id, tools, chat, instructions, clock),
        )
        decision = claim["decision"]
        if claim["status"] == "decided" and decision["outcome"] == "approve":
            claim["payment"] = _pay(client, path, decision["payout_cents"])
        return claim


def _unpaid(claim: dict) -> bool:
    return (
        claim["status"] == "decided"
        and claim["decision"]["outcome"] == "approve"
        and not claim["payment"]
    )


def _decided_detail(claim: dict) -> str:
    decision = claim["decision"]
    payout = decision["payout_cents"] / 100
    if claim["status"] == "waiting_for_sign_off":
        state = "waiting for sign-off"
    elif decision["outcome"] != "approve":
        state = "decided"
    elif _unpaid(claim):
        state = "payment failed, decision kept"
    else:
        state = "paid"
    return f"{decision['outcome']}, ${payout:,.2f} ({state})"


def report(claim: dict) -> str:
    """Report a decided claim in one line."""
    return f"{claim['claim_id']}: {_decided_detail(claim)}"


def _decided(claim: dict) -> Outcome:
    kind = "unpaid" if _unpaid(claim) else "decided"
    return Outcome(claim["claim_id"], kind, _decided_detail(claim))


def work(
    claim_id: str,
    run_id: str,
    llm: BaseChatModel | None = None,
    clock: Clock = monotonic,
) -> Outcome:
    """Make one attempt at a claim; raise `RunEnded` when the run can't go on."""
    thread_id = str(uuid4())
    try:
        return _decided(run(claim_id, thread_id, run_id, llm, clock))
    except ClaimRefused as refused:
        if refused.code in RUN_ENDING_CODES:
            raise RunEnded(str(refused).lower()) from refused
        return Outcome(claim_id, "refused", str(refused).lower())
    except ClaimFailed as failed:
        kind = "left_for_handler" if failed.left_for_handler else "failed"
        return Outcome(claim_id, kind, failed.reason)
    except (RunInterrupted, SetupError) as error:
        raise RunEnded(str(error)) from error
    except httpx.HTTPError as error:
        try:
            with api.backend() as client:
                claim = _owned_decision(client, _path(claim_id), thread_id)
        except RunInterrupted as interrupted:
            raise RunEnded(str(interrupted)) from error
        if claim is None:
            raise RunEnded(f"backend error: {error}") from error
        return _decided(claim)
