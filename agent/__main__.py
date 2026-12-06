"""Command-line entry point for the UnderCover Agent."""

import argparse
import sys
from uuid import uuid4

import httpx

from agent import main as claims
from agent.main import ClaimFailed, ClaimRefused, report
from agent.queue import run_queue

MAX_SINGLE_ATTEMPTS = 2


def positive(value: str) -> int:
    """Parse a cap of at least one claim."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("the cap must be at least 1")
    return number


def say(line: str) -> None:
    """Print a result line, failures and refusals to stderr."""
    failed = ": failed (" in line or ": not started," in line
    print(line, file=sys.stderr if failed else sys.stdout)


def work_one(claim_id: str, run_id: str) -> bool:
    """Work one named claim, at most twice. Return whether it was decided."""
    for _ in range(MAX_SINGLE_ATTEMPTS):
        try:
            say(report(claims.run(claim_id, str(uuid4()), run_id)))
            return True
        except ClaimRefused as refused:
            say(f"{claim_id}: not started, {str(refused).lower()}")
            return False
        except ClaimFailed as failed:
            where = "left for a handler" if failed.left_for_handler else "retrying"
            say(f"{claim_id}: failed ({failed.reason}), {where}")
            if failed.left_for_handler:
                return False
    return False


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


def main(argv: list[str] | None = None) -> int:
    """Work one named claim, or the waiting queue up to a cap."""
    parser = argparse.ArgumentParser(description="Work the UnderCover claims queue.")
    parser.add_argument("claim_id", nargs="?", help="Work only this claim ID.")
    parser.add_argument("--max", type=positive, help="Work at most this many claims.")
    args = parser.parse_args(argv)
    run_id = str(uuid4())
    max_claims = 1
    try:
        if args.claim_id:
            claims.open_run(run_id, max_claims, args.claim_id)
        else:
            waiting = claims.waiting_claim_ids()
            if not waiting:
                print("No waiting claims.")
                return 0
            max_claims = args.max or len(waiting)
            claims.open_run(run_id, max_claims, None)
    except httpx.HTTPStatusError as error:
        detail = error.response.json()["detail"]
        print(f"{args.claim_id or 'Queue'}: {detail.lower()}", file=sys.stderr)
        return 1
    except httpx.HTTPError as error:
        print(f"Could not reach the backend: {error}", file=sys.stderr)
        return 1

    lines: list[str] = []

    def record(line: str) -> None:
        lines.append(line)
        say(line)

    try:
        if args.claim_id:
            decided = work_one(args.claim_id, run_id)
            summary = f"{args.claim_id} was {'decided' if decided else 'not decided'}."
            run = claims.close_run(run_id, summary)
            clean = decided
        else:
            run = run_queue(max_claims, run_id, say=record)
            clean = not any(": failed (" in line for line in lines)
    except BaseException:
        with claims.backend() as client:
            client.post(
                f"/api/runs/{run_id}/interrupt",
                json={"summary": "Interrupted before the run could finish."},
            )
        raise
    print_run(run)
    problems = run["status"] != "finished" or run["counts"]["left_for_handler"]
    return int(not clean or bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
