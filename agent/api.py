"""The agents' client for the UnderCover backend, with typed refusals."""

import os
from typing import Any

import httpx

BACKEND_URL = "http://127.0.0.1:8000"
BACKEND_TIMEOUT = 10
REFUSALS = {
    httpx.codes.NOT_FOUND,
    httpx.codes.CONFLICT,
    httpx.codes.UNPROCESSABLE_ENTITY,
}


class Refused(Exception):
    """A request the backend refused, with its stable code and its reason."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


def backend() -> httpx.Client:
    """Return a client for the UnderCover backend."""
    url = os.getenv("UNDERCOVER_API", BACKEND_URL)
    return httpx.Client(base_url=url, timeout=BACKEND_TIMEOUT)


def _refusal(response: httpx.Response) -> Refused | None:
    """Read the backend's refusal, or None when the body isn't one, as from a proxy."""
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict) or "detail" not in data:
        return None
    detail = data["detail"]
    return Refused(
        response.status_code,
        data.get("code", "invalid_input"),
        detail if isinstance(detail, str) else response.text,
    )


def _send(
    client: httpx.Client, method: str, path: str, body: Any, *, retry: bool
) -> Any:
    try:
        response = client.request(method, path, json=body)
    except httpx.TransportError:
        if not retry:
            raise
        response = client.request(method, path, json=body)
    refused = _refusal(response) if response.status_code in REFUSALS else None
    if refused is not None:
        raise refused
    return response.raise_for_status().json()


def get(client: httpx.Client, path: str) -> Any:
    """Read a resource, trying once more if the response is lost."""
    return _send(client, "GET", path, None, retry=True)


def post(client: httpx.Client, path: str, body: Any, *, retry: bool = False) -> Any:
    """Send a write; `retry` only for writes that are safe to repeat."""
    return _send(client, "POST", path, body, retry=retry)


def put(client: httpx.Client, path: str, body: Any) -> Any:
    """Replace a resource; replacing it again has the same effect."""
    return _send(client, "PUT", path, body, retry=True)


def recover_stale_runs(client: httpx.Client) -> None:
    """Read the current run, which makes the backend interrupt a silent one."""
    try:
        get(client, "/api/runs/current")
    except Refused as refused:
        if refused.code != "not_found":
            raise


def waiting_claim_ids(client: httpx.Client) -> list[str]:
    """Read the currently waiting claim IDs in queue order."""
    return [
        claim["claim_id"]
        for claim in get(client, "/api/claims")
        if claim["status"] == "waiting"
    ]


def open_run(
    client: httpx.Client, run_id: str, max_claims: int, claim_id: str | None
) -> None:
    """Open a run in the backend."""
    body = {"run_id": run_id, "max_claims": max_claims, "claim_id": claim_id}
    post(client, "/api/runs", body)


def interrupt_run(client: httpx.Client, run_id: str, summary: str) -> dict | None:
    """Stop a run and release its claims, unless it finished or was never opened."""
    try:
        return post(
            client, f"/api/runs/{run_id}/interrupt", {"summary": summary}, retry=True
        )
    except Refused as refused:
        if refused.code not in {"run_finished", "not_found"}:
            raise
        return None


def shortfall(counts: dict) -> str:
    """Say what a run left undone, from the backend's counts."""
    not_reached = ", ".join(counts["not_reached"]) or "none"
    return f"Claims not reached: {not_reached}; slots unused: {counts['unused_slots']}."


def close_run(client: httpx.Client, run_id: str, summary: str) -> dict:
    """Finish the run, or interrupt it with the summary and what it left undone."""
    run = get(client, f"/api/runs/{run_id}")
    if run["status"] != "running":
        return run
    finish = f"/api/runs/{run_id}/finish"
    try:
        try:
            return post(client, finish, {"summary": summary})
        except httpx.TransportError:
            current = get(client, f"/api/runs/{run_id}")
            if current["status"] != "running":
                return current
            return post(client, finish, {"summary": summary})
    except Refused as refused:
        if refused.code != "run_unfinished":
            raise
    stopped = f"{summary} {shortfall(run['counts'])}"
    return interrupt_run(client, run_id, stopped) or get(client, f"/api/runs/{run_id}")
