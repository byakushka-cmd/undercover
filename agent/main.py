"""The claim agent: works one claim from a clean start through the claims API."""

import json
import os
from collections.abc import Callable, Sequence
from time import monotonic
from typing import Any, Literal
from urllib.parse import quote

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

load_dotenv()

BACKEND_URL = "http://127.0.0.1:8000"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash"
MODEL_TIMEOUT = 90
MODEL_RETRIES = 2
CLAIM_CALL_LIMIT = 20
CLAIM_ATTEMPT_BUDGET = 300
STEPS_PER_MODEL_CALL = 6
REASON_LIMIT = 200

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


class RunError(Exception):
    """Report an agent run that could not finish."""


class ClaimRefused(RunError):
    """Report a claim the backend would not start."""


class ClaimFailed(RunError):
    """Report a claim that failed before a decision and was released."""

    def __init__(self, reason: str, left_for_handler: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.left_for_handler = left_for_handler


class RunInterrupted(RunError):
    """Report that the run holding the claim is no longer running."""


class BudgetExceeded(Exception):
    """Report a claim attempt that ran out of time."""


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


def backend() -> httpx.Client:
    """Return a client for the UnderCover backend."""
    return httpx.Client(base_url=os.getenv("UNDERCOVER_API", BACKEND_URL), timeout=10)


def model() -> ChatOpenAI:
    """Return the configured OpenRouter model with its timeout and retries."""
    key = os.getenv("OPENROUTER_API_KEY")
    if not key:
        raise RunError("Set OPENROUTER_API_KEY in .env to use the OpenRouter model")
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


def _get(client: httpx.Client, path: str):
    return client.get(path).raise_for_status().json()


def _post(client: httpx.Client, path: str, data: dict):
    return client.post(path, json=data).raise_for_status().json()


def waiting_claim_ids() -> list[str]:
    """Read the currently waiting claim IDs in queue order."""
    with backend() as client:
        return [
            claim["claim_id"]
            for claim in _get(client, "/api/claims")
            if claim["status"] == "waiting"
        ]


def open_run(run_id: str, max_claims: int, claim_id: str | None) -> None:
    """Open a run in the backend."""
    body = {"run_id": run_id, "max_claims": max_claims, "claim_id": claim_id}
    with backend() as client:
        _post(client, "/api/runs", body)


def close_run(run_id: str, summary: str) -> dict:
    """Finish the run, or interrupt it when the backend says it can't finish."""
    with backend() as client:
        response = client.post(f"/api/runs/{run_id}/finish", json={"summary": summary})
        if response.status_code == httpx.codes.CONFLICT:
            reason = response.json()["detail"]
            response = client.post(
                f"/api/runs/{run_id}/interrupt",
                json={"summary": f"{summary} Stopped: {reason}"},
            )
        return response.raise_for_status().json()


def _start(client: httpx.Client, path: str, body: dict[str, str]) -> None:
    try:
        response = client.post(f"{path}/start", json=body)
    except httpx.TransportError:
        response = client.post(f"{path}/start", json=body)
    if response.status_code in {httpx.codes.NOT_FOUND, httpx.codes.CONFLICT}:
        raise ClaimRefused(response.json()["detail"])
    response.raise_for_status()


def _tools(client: httpx.Client, path: str, thread_id: str) -> list:
    thread = {"thread_id": thread_id}

    @tool
    def get_claim() -> str:
        """Read the claim: story, items, documents, policy, plan, add-ons, history."""
        claim = _post(client, f"{path}/read", thread)
        evidence = {key: claim[key] for key in EVIDENCE_FIELDS}
        evidence["customer_name"] = claim["customer"]["name"]
        evidence["previous_claims"] = claim["customer"]["previous_claims"]
        return "Money fields ending in _cents are integer USD cents.\n" + json.dumps(
            evidence, ensure_ascii=False
        )

    @tool
    def list_sections(document: DocumentName) -> str:
        """List the numbered sections of a document with the topics they cover."""
        return json.dumps(_get(client, f"/api/documents/{document}/sections"))

    @tool
    def search_documents(query: str) -> str:
        """Search the policy wording and the claims manual for sections on a topic."""
        return json.dumps(_post(client, f"{path}/search", {**thread, "query": query}))

    @tool
    def read_section(document: DocumentName, number: int) -> str:
        """Read one numbered section of the policy wording or the claims manual."""
        body = {**thread, "document": document, "number": number}
        response = client.post(f"{path}/sections", json=body)
        if response.status_code == httpx.codes.NOT_FOUND:
            return f"There is no section {number} in {document}."
        section = response.raise_for_status().json()
        return f"{document} {number}. {section['title']}\n\n{section['text']}"

    @tool
    def record_decision(
        outcome: Literal["approve", "decline", "refer"],
        payout_cents: int,
        reason_sentences: list[str],
        policy_section: int,
    ) -> str:
        """Save this claim's decision, explanation, payout and cited wording section."""
        response = client.post(
            f"{path}/decision",
            json={
                **thread,
                "outcome": outcome,
                "payout_cents": payout_cents,
                "reason_sentences": reason_sentences,
                "policy_section": policy_section,
            },
        )
        if response.status_code == httpx.codes.UNPROCESSABLE_ENTITY:
            return (
                f"Decision rejected. Correct the fields and try again. {response.text}"
            )
        if response.status_code == httpx.codes.CONFLICT:
            return f"Decision refused: {response.json()['detail']}"
        response.raise_for_status()
        return "Decision saved."

    return [get_claim, list_sections, search_documents, read_section, record_decision]


def _invoke(
    client: httpx.Client,
    path: str,
    thread_id: str,
    llm: BaseChatModel | None,
    clock: Clock,
) -> None:
    instructions = _get(client, "/api/agent-instructions")["claim"]
    agent = create_agent(
        llm or model(),
        tools=_tools(client, path, thread_id),
        system_prompt=instructions,
        middleware=claim_middleware(clock),
    )
    claim_id = path.rsplit("/", 1)[-1]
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


def _decision(
    client: httpx.Client,
    path: str,
    thread_id: str,
    llm: BaseChatModel | None,
    clock: Clock,
) -> dict:
    try:
        _invoke(client, path, thread_id, llm, clock)
        claim = _get(client, path)
        if claim["decision"] is None:
            raise RunError("The agent finished without recording a decision")
    except Exception as error:
        claim = _get(client, path)
        if claim["decision"] is not None:
            return claim
        reason = failure_reason(error)
        response = client.post(
            f"{path}/release", json={"thread_id": thread_id, "reason": reason}
        )
        if response.status_code == httpx.codes.CONFLICT:
            raise RunInterrupted(response.json()["detail"]) from error
        released = response.raise_for_status().json()
        raise ClaimFailed(reason, released["status"] == "needs_handler") from error
    return claim


def _pay(client: httpx.Client, path: str, amount_cents: int):
    body = {"amount_cents": amount_cents}
    try:
        return _post(client, f"{path}/payment", body)
    except httpx.TransportError:
        saved = _get(client, path)["payment"]
        return saved if saved is not None else _post(client, f"{path}/payment", body)


def run(
    claim_id: str,
    thread_id: str,
    run_id: str,
    llm: BaseChatModel | None = None,
    clock: Clock = monotonic,
) -> dict:
    """Work one claim within a run from a clean thread and return its saved result."""
    path = f"/api/claims/{quote(claim_id, safe='')}"
    with backend() as client:
        _start(client, path, {"thread_id": thread_id, "run_id": run_id})
        claim = _decision(client, path, thread_id, llm, clock)
        decision = claim["decision"]
        if claim["status"] == "decided" and decision["outcome"] == "approve":
            claim["payment"] = _pay(client, path, decision["payout_cents"])
        return claim


def report(claim: dict) -> str:
    """Report a decided claim in one line."""
    decision = claim["decision"]
    payout = decision["payout_cents"] / 100
    if claim["status"] == "waiting_for_sign_off":
        state = "waiting for sign-off"
    elif decision["outcome"] != "approve":
        state = "decided"
    elif claim["payment"]:
        state = "paid"
    else:
        state = "payment failed, decision kept"
    return f"{claim['claim_id']}: {decision['outcome']}, ${payout:,.2f} ({state})"
