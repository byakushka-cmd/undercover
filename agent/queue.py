"""The queue agent: plans a run as a to-do list and hands claims to claim agents."""

import json
from collections.abc import Callable
from threading import Lock
from time import monotonic
from typing import Any, Literal, NamedTuple
from uuid import uuid4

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

from agent import main
from agent.main import (
    STEPS_PER_MODEL_CALL,
    ClaimFailed,
    ClaimRefused,
    Clock,
    RunInterrupted,
    failure_reason,
    report,
)

QUEUE_CALLS_PER_CLAIM = 4
QUEUE_BASE_CALLS = 10
RUN_ENDING_REFUSALS = ("This run is not running", "Run budget spent")
ClaimModels = Callable[[str, int], BaseChatModel]
Print = Callable[[str], None]


class Models(NamedTuple):
    """The models and clock for a run; tests replace them with stubs."""

    queue: BaseChatModel | None = None
    claims: ClaimModels | None = None
    clock: Clock = monotonic


REAL_MODELS = Models()


class RunEnded(Exception):
    """Report that the run can't go on: interrupted, out of budget or unreachable."""


class TodoItem(BaseModel):
    claim_id: str | None
    content: str
    status: Literal["pending", "in_progress", "completed", "left_for_handler"]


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
        run = self.client.get(f"/api/runs/{self.run_id}").raise_for_status().json()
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
    """Bound the queue agent's model calls by the size of the run."""
    return QUEUE_CALLS_PER_CLAIM * max_claims + QUEUE_BASE_CALLS


def _tools(client: httpx.Client, run_id: str, models: Models, say: Print) -> list:
    lock = Lock()
    attempts: dict[str, int] = {}

    @tool
    def list_waiting_claims() -> str:
        """List the waiting claims and how many claims this run may still take."""
        with lock:
            run = client.get(f"/api/runs/{run_id}").raise_for_status().json()
            claims = client.get("/api/claims").raise_for_status().json()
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
        with lock:
            response = client.put(
                f"/api/runs/{run_id}/todos",
                json={"todos": [todo.model_dump() for todo in todos]},
            )
            if response.is_client_error:
                return f"To-do list not saved: {response.json()['detail']}"
            response.raise_for_status()
            return "To-do list saved."

    @tool
    def work_claim(claim_id: str) -> str:
        """Hand one claim to a fresh claim agent and get its one-line report."""
        with lock:
            attempts[claim_id] = attempts.get(claim_id, 0) + 1
            claims = models.claims
            llm = claims(claim_id, attempts[claim_id]) if claims else None
            line = _work(client, claim_id, run_id, llm, models.clock)
            say(line)
            return line

    @tool
    def finish_run(summary: str) -> str:
        """Finish the run with a short summary for the handlers."""
        with lock:
            response = client.post(
                f"/api/runs/{run_id}/finish", json={"summary": summary}
            )
            if response.status_code == httpx.codes.CONFLICT:
                return f"Not finished: {response.json()['detail']}"
            response.raise_for_status()
            return "Run finished."

    return [list_waiting_claims, write_todos, work_claim, finish_run]


def _work(
    client: httpx.Client,
    claim_id: str,
    run_id: str,
    llm: BaseChatModel | None,
    clock: Clock,
) -> str:
    try:
        return report(main.run(claim_id, str(uuid4()), run_id, llm, clock))
    except ClaimRefused as refused:
        if str(refused) in RUN_ENDING_REFUSALS:
            raise RunEnded(str(refused)) from refused
        return f"{claim_id}: not started, {str(refused).lower()}"
    except ClaimFailed as failed:
        where = "left for a handler" if failed.left_for_handler else "back in the queue"
        return f"{claim_id}: failed ({failed.reason}), {where}"
    except RunInterrupted as interrupted:
        raise RunEnded(str(interrupted)) from interrupted
    except httpx.HTTPError as error:
        claim = client.get(f"/api/claims/{claim_id}").raise_for_status().json()
        if claim["decision"] is None:
            raise RunEnded(f"backend error: {error}") from error
        return report(claim)


def close_run(client: httpx.Client, run_id: str, reason: str) -> dict:
    """End a run the agent left open, without bypassing the finish checks."""
    run = client.get(f"/api/runs/{run_id}").raise_for_status().json()
    if run["status"] != "running":
        return run
    missed = ", ".join(run["missed"]) or "none"
    summary = (
        f"The agent stopped before finishing the run: {reason}. "
        f"Claims not reached: {missed}."
    )
    response = client.post(f"/api/runs/{run_id}/finish", json={"summary": summary})
    if response.status_code == httpx.codes.CONFLICT:
        response = client.post(
            f"/api/runs/{run_id}/interrupt", json={"summary": summary}
        )
    return response.raise_for_status().json()


def run_queue(
    max_claims: int, run_id: str, models: Models = REAL_MODELS, say: Print = print
) -> dict:
    """Work the waiting claims of an open run and return the run as it ended."""
    with main.backend() as client:
        instructions = client.get("/api/agent-instructions").raise_for_status()
        limit = queue_call_limit(max_claims)
        middleware: list[AgentMiddleware[Any, Any]] = [
            FinishCheck(client, run_id),
            ModelCallLimitMiddleware(run_limit=limit, exit_behavior="error"),
        ]
        agent = create_agent(
            models.queue or main.model(),
            tools=_tools(client, run_id, models, say),
            system_prompt=instructions.json()["queue"],
            middleware=middleware,
        )
        request = f"Run {run_id}: work the waiting claims, at most {max_claims}."
        reason = "it stopped without finishing"
        try:
            agent.invoke(
                {"messages": [{"role": "user", "content": request}]},
                config={"recursion_limit": STEPS_PER_MODEL_CALL * (limit + 1)},
            )
        except RunEnded as ended:
            reason = str(ended).lower()
        except Exception as error:
            reason = failure_reason(error)
        return close_run(client, run_id, reason)
