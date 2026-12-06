"""Run the real agents with scripted model replies for browser tests."""

import argparse
from collections.abc import Iterator
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from agent import api, queue
from agent.main import run

QUEUE_ORDER = ["CLM-1001", "CLM-1013", "CLM-1015", "CLM-1002"]

CASES = {
    "CLM-1001": (
        "approve",
        42000,
        3,
        [
            "The carrier confirmed a qualifying delay.",
            "The submitted receipts support a payout of $420.00.",
        ],
    ),
    "CLM-1002": (
        "approve",
        100000,
        5,
        [
            "The carrier's documents establish the loss.",
            "The eligible items total $1,000.00 after policy limits.",
        ],
    ),
    "CLM-1003": (
        "approve",
        100001,
        7,
        [
            "The medical bill supports emergency treatment on the covered trip.",
            "Eligible charges after the deductible are $1,000.01.",
        ],
    ),
    "CLM-1013": (
        "refer",
        0,
        3,
        [
            "The policy requires evidence of departure and delay.",
            "A handler should confirm the departure times with the carrier.",
        ],
    ),
    "CLM-1015": (
        "decline",
        0,
        2,
        [
            "The trip interruption was for a reason outside the named cover.",
            "The wording limits this benefit to the specified events.",
        ],
    ),
    "CLM-1016": (
        "approve",
        190000,
        7,
        [
            "The medical evidence establishes eligible emergency treatment.",
            "The eligible payout after the deductible is $1,900.00.",
        ],
    ),
}


class BrowserModel(GenericFakeChatModel):
    """Return the scripted decision through LangChain's tool interface."""

    def bind_tools(self, tools, **kwargs):
        return self


def call(name: str, **args) -> AIMessage:
    """Ask for one tool call."""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


def wait(gate: Path | None) -> None:
    """Wait until the browser test releases the gate."""
    if gate is None:
        return
    deadline = monotonic() + 30
    while not gate.exists():
        if monotonic() >= deadline:
            raise TimeoutError("The browser did not release the agent fixture")
        sleep(0.05)


def replies(claim_id: str, gate: Path | None) -> Iterator[AIMessage]:
    """Read the claim and the cited section, then wait for the browser if gated."""
    outcome, payout, section, reason = CASES[claim_id]
    yield call("get_claim")
    yield call("read_section", document="policy_wording", number=section)
    if claim_id == "CLM-1001":
        yield call("read_section", document="claims_manual", number=10)
    wait(gate)
    yield AIMessage(
        content="",
        tool_calls=[
            {
                "name": "record_decision",
                "args": {
                    "outcome": outcome,
                    "payout_cents": payout,
                    "policy_section": section,
                    "reason_sentences": reason,
                },
                "id": "browser-decision",
            }
        ],
    )
    yield AIMessage(content="Decision saved.")


def todos(claims: list[str], done: int, working: bool) -> AIMessage:
    """Write the to-do list with the first claims done and the next in progress."""
    items = [
        {
            "claim_id": claim_id,
            "content": f"Work {claim_id}",
            "status": "completed"
            if index < done
            else "in_progress"
            if index == done and working
            else "pending",
        }
        for index, claim_id in enumerate(claims)
    ]
    return call("write_todos", todos=items)


def queue_replies(
    claims: list[str], gate: Path | None, delay: float
) -> Iterator[AIMessage]:
    """Plan the claims, pause for the browser, then work and tick off each one."""
    yield call("list_waiting_claims")
    yield todos(claims, 0, working=False)
    wait(gate)
    for index, claim_id in enumerate(claims):
        sleep(delay)
        yield todos(claims, index, working=True)
        sleep(delay)
        yield call("work_claim", claim_id=claim_id)
    yield todos(claims, len(claims), working=False)
    yield call("finish_run", summary=f"Decided {len(claims)} claims in a scripted run.")
    yield AIMessage(content="Finished.")


def run_scripted_queue(max_claims: int, gate: Path | None, delay: float) -> None:
    """Run the queue agent over the first claims of the scripted order."""
    claims = QUEUE_ORDER[:max_claims]
    run_id = str(uuid4())
    with api.backend() as client:
        api.open_run(client, run_id, max_claims, None)
    models = queue.Models(
        BrowserModel(messages=queue_replies(claims, gate, delay)),
        lambda claim_id, attempt: BrowserModel(messages=replies(claim_id, None)),
    )
    queue.run_queue(max_claims, run_id, models)


def main() -> None:
    """Run one scripted test claim, or a scripted queue run, through the API."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("claim_id", nargs="?", choices=sorted(CASES))
    parser.add_argument("--gate", type=Path)
    parser.add_argument("--queue", action="store_true")
    parser.add_argument("--max", type=int, default=2)
    parser.add_argument("--delay", type=float, default=0)
    args = parser.parse_args()
    if args.queue:
        run_scripted_queue(args.max, args.gate, args.delay)
        return
    model = BrowserModel(messages=replies(args.claim_id, args.gate))
    run_id = str(uuid4())
    with api.backend() as client:
        api.open_run(client, run_id, 1, args.claim_id)
        run(args.claim_id, str(uuid4()), run_id, model)
        api.close_run(client, run_id, "Worked one claim.")


if __name__ == "__main__":
    main()
