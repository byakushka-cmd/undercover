"""Command-line entry point for the UnderCover Agent."""

import argparse
import sys
from uuid import uuid4

import httpx

from agent import api
from agent.main import Outcome, RunEnded, work
from agent.queue import run_queue

MAX_SINGLE_ATTEMPTS = 2
PROBLEMS = {"failed", "left_for_handler", "unpaid"}


def positive(value: str) -> int:
    """Parse a cap of at least one claim."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("the cap must be at least 1")
    return number


def say(outcome: Outcome, line: str | None = None) -> None:
    """Print an outcome: decisions to stdout, everything else to stderr."""
    stream = sys.stdout if outcome.kind == "decided" else sys.stderr
    print(line or outcome.line, file=stream)


def work_one(claim_id: str, run_id: str) -> tuple[list[Outcome], dict]:
    """Work one named claim, at most twice, then close its run."""
    outcomes: list[Outcome] = []
    summary = f"{claim_id} was not decided."
    try:
        for attempt in range(1, MAX_SINGLE_ATTEMPTS + 1):
            outcome = work(claim_id, run_id)
            outcomes.append(outcome)
            retrying = outcome.kind == "failed" and attempt < MAX_SINGLE_ATTEMPTS
            say(
                outcome,
                f"{claim_id}: failed ({outcome.detail}), retrying"
                if retrying
                else None,
            )
            if outcome.kind != "failed":
                break
        if outcomes[-1].kind in {"decided", "unpaid"}:
            summary = f"{claim_id} was decided."
    except RunEnded as ended:
        print(f"{claim_id}: stopped, {ended}", file=sys.stderr)
        summary = f"{claim_id} was not decided: {ended}."
    with api.backend() as client:
        return outcomes, api.close_run(client, run_id, summary)


def stop(run_id: str, summary: str) -> None:
    """Interrupt the run; if the backend can't be reached, say so and carry on."""
    try:
        with api.backend() as client:
            api.interrupt_run(client, run_id, summary)
    except httpx.HTTPError as error:
        print(f"Could not interrupt the run {run_id}: {error}", file=sys.stderr)


def print_run(run: dict) -> None:
    """Print how the run ended, with the backend's counts."""
    counts = run["counts"]
    print(f"Run {run['status']}: {run['summary']}")
    print(
        f"Worked {counts['worked']}: {counts['decided']} decided, "
        f"{counts['waiting_for_sign_off']} waiting for sign-off, "
        f"{counts['approved_unpaid']} approved but unpaid, "
        f"{counts['left_for_handler']} left for a handler."
    )


def _open(client: httpx.Client, run_id: str, claim_id: str | None, cap: int | None):
    """Open the run and return its cap, or None when nothing is waiting."""
    if claim_id:
        api.open_run(client, run_id, 1, claim_id)
        return 1
    api.recover_stale_runs(client)
    waiting = api.waiting_claim_ids(client)
    if not waiting:
        return None
    max_claims = cap or len(waiting)
    api.open_run(client, run_id, max_claims, None)
    return max_claims


def main(argv: list[str] | None = None) -> int:
    """Work one named claim, or the waiting queue up to a cap."""
    parser = argparse.ArgumentParser(description="Work the UnderCover claims queue.")
    parser.add_argument("claim_id", nargs="?", help="Work only this claim ID.")
    parser.add_argument("--max", type=positive, help="Work at most this many claims.")
    args = parser.parse_args(argv)
    if args.claim_id and args.max:
        parser.error("--max applies to the queue, not to one claim")
    run_id = str(uuid4())
    try:
        with api.backend() as client:
            max_claims = _open(client, run_id, args.claim_id, args.max)
    except api.Refused as refused:
        print(f"{args.claim_id or 'Queue'}: {refused.detail.lower()}", file=sys.stderr)
        return 1
    except httpx.HTTPError as error:
        print(f"Could not reach the backend: {error}", file=sys.stderr)
        stop(run_id, "The run could not be opened cleanly.")
        return 1
    if max_claims is None:
        print("No waiting claims.")
        return 0

    try:
        if args.claim_id:
            outcomes, run = work_one(args.claim_id, run_id)
            clean = bool(outcomes) and outcomes[-1].kind == "decided"
        else:
            outcomes = []

            def report(outcome: Outcome) -> None:
                outcomes.append(outcome)
                say(outcome)

            run = run_queue(max_claims, run_id, report=report)
            clean = not any(outcome.kind in PROBLEMS for outcome in outcomes)
    except BaseException:
        stop(run_id, "Interrupted before the run could finish.")
        raise
    print_run(run)
    problems = run["status"] != "finished" or run["counts"]["left_for_handler"]
    return int(not clean or bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
