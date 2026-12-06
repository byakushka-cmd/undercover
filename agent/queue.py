"""The queue agent: plans a run as a to-do list and hands claims to claim agents."""

import json
from collections.abc import Callable
from threading import Lock
from time import monotonic
from typing import Any, Literal, NamedTuple

import httpx
from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    hook_config,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from pydantic import BaseModel

from agent import api, main
from agent.main import (
    STEPS_PER_MODEL_CALL,
    Clock,
    Outcome,
    RunEnded,
    SetupError,
    failure_reason,
)

ATTEMPTS_PER_CLAIM = 2
CALLS_PER_ATTEMPT = 3
QUEUE_BASE_CALLS = 10
ClaimModels = Callable[[str, int], BaseChatModel]
Report = Callable[[Outcome], None]


class Models(NamedTuple):
    """The models and clock for a run; tests replace them with stubs."""

    queue: BaseChatModel | None = None
    claims: ClaimModels | None = None
    clock: Clock = monotonic


REAL_MODELS = Models()


class TodoItem(BaseModel):
    claim_id: str | None
    content: str
    status: Literal["pending", "in_progress", "completed", "left_for_handler"]


class RunCheck(AgentMiddleware):
    """Stop the queue agent once its run ends, or its budget is spent with work left."""

    def __init__(self, client: httpx.Client, run_id: str) -> None:
        super().__init__()
        self.client = client
        self.run_id = run_id

    def before_model(self, state, runtime) -> None:
        """Check the run before every model call."""
        run = api.get(self.client, f"/api/runs/{self.run_id}")
        if run["status"] != "running":
            raise RunEnded(f"the run is {run['status']}")
        if run["budget_spent"] and run["missed"]:
            raise RunEnded("run budget spent")


class FinishCheck(AgentMiddleware):
    """Send the queue agent back while its run is unfinished."""

    def __init__(self, client: httpx.Client, run_id: str) -> None:
        super().__init__()
        self.client = client
        self.run_id = run_id

    @hook_config(can_jump_to=["model"])
    def after_model(self, state, runtime) -> dict | None:
        """Refuse to stop until the run is finished."""
        last = state["messages"][-1]
        if isinstance(last, AIMessage) and last.tool_calls:
            return None
        run = api.get(self.client, f"/api/runs/{self.run_id}")
        if run["status"] != "running":
            return None
        unfinished = [
            todo["content"]
            for todo in run["todos"]
            if todo["status"] in {"pending", "in_progress"}
        ]
        message = (
            "The run is not finished. "
            f"Claims still to work: {', '.join(run['missed']) or 'none'}. "
            f"Unfinished to-do items: {'; '.join(unfinished) or 'none'}. "
            "Work the missed claims, keep the to-do list true, then call finish_run."
        )
        return {"messages": [HumanMessage(content=message)], "jump_to": "model"}


def queue_call_limit(max_claims: int) -> int:
    """Allow two attempts per claim, each marked, worked and reported, plus a base."""
    return ATTEMPTS_PER_CLAIM * CALLS_PER_ATTEMPT * max_claims + QUEUE_BASE_CALLS


def _refusal(refused: api.Refused, accepted: str, prefix: str) -> str:
    if refused.code != accepted:
        raise RunEnded(refused.detail.lower()) from refused
    return f"{prefix}: {refused.detail}"


def _tools(client: httpx.Client, run_id: str, models: Models, report: Report) -> list:
    lock = Lock()
    attempts: dict[str, int] = {}

    @tool
    def list_waiting_claims() -> str:
        """List the waiting claims and how many claims this run may still take."""
        with lock:
            run = api.get(client, f"/api/runs/{run_id}")
            claims = api.get(client, "/api/claims")
            waiting = [
                {key: claim[key] for key in ("claim_id", "summary", "failed_attempts")}
                for claim in claims
                if claim["status"] == "waiting"
            ]
            return json.dumps(
                {
                    "cap": run["max_claims"],
                    "taken": run["claim_ids"],
                    "waiting": waiting,
                }
            )

    @tool
    def write_todos(todos: list[TodoItem]) -> str:
        """Replace the run's to-do list. Give each claim's item its claim_id."""
        body = {"todos": [todo.model_dump() for todo in todos]}
        with lock:
            try:
                api.put(client, f"/api/runs/{run_id}/todos", body)
            except api.Refused as refused:
                return _refusal(refused, "todo_invalid", "To-do list not saved")
            return "To-do list saved."

    @tool
    def work_claim(claim_id: str) -> str:
        """Hand one claim to a fresh claim agent and get its one-line report."""
        with lock:
            attempts[claim_id] = attempts.get(claim_id, 0) + 1
            claims = models.claims
            llm = claims(claim_id, attempts[claim_id]) if claims else None
            outcome = main.work(claim_id, run_id, llm, models.clock)
            report(outcome)
            return outcome.line

    @tool
    def finish_run(summary: str) -> str:
        """Finish the run with a short summary for the handlers."""
        with lock:
            try:
                api.post(client, f"/api/runs/{run_id}/finish", {"summary": summary})
            except api.Refused as refused:
                return _refusal(refused, "run_unfinished", "Not finished")
            return "Run finished."

    return [list_waiting_claims, write_todos, work_claim, finish_run]


def run_queue(
    max_claims: int,
    run_id: str,
    models: Models = REAL_MODELS,
    report: Report = lambda outcome: print(outcome.line),
) -> dict:
    """Work the waiting claims of an open run and return the run as it ended."""
    with api.backend() as client:
        instructions = api.get(client, "/api/agent-instructions")["queue"]
        limit = queue_call_limit(max_claims)
        middleware: list[AgentMiddleware[Any, Any]] = [
            RunCheck(client, run_id),
            FinishCheck(client, run_id),
            ModelCallLimitMiddleware(run_limit=limit, exit_behavior="error"),
        ]
        request = f"Run {run_id}: work the waiting claims, at most {max_claims}."
        reason = "it stopped without finishing"
        try:
            agent = create_agent(
                models.queue or main.model(),
                tools=_tools(client, run_id, models, report),
                system_prompt=instructions,
                middleware=middleware,
            )
            agent.invoke(
                {"messages": [{"role": "user", "content": request}]},
                config={"recursion_limit": STEPS_PER_MODEL_CALL * (limit + 1)},
            )
        except (RunEnded, SetupError) as ended:
            reason = str(ended)
        except Exception as error:
            reason = failure_reason(error)
        summary = f"The agent stopped before finishing the run: {reason}."
        return api.close_run(client, run_id, summary)
