import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend import reseed, runs, workflow
from backend.main import app

DECISION = {
    "outcome": "approve",
    "payout_cents": 42000,
    "reason_sentences": ["The delay is covered.", "Receipts support the amount."],
    "policy_section": 3,
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("UNDERCOVER_DB", str(tmp_path / "runs.sqlite3"))
    with TestClient(app) as client:
        yield client


@pytest.fixture
def clock(client):
    moments = [datetime.now(UTC)]
    client.app.state.store.now = lambda: moments[-1]

    def advance(**delta):
        moments.append(moments[-1] + timedelta(**delta))

    return advance


def tick(client, run_id, *claim_ids):
    todos = [
        {"claim_id": claim_id, "content": f"Work {claim_id}", "status": "completed"}
        for claim_id in claim_ids
    ]
    client.put(f"/api/runs/{run_id}/todos", json={"todos": todos})


def open_run(client, run_id="run-1", max_claims=25, claim_id=None):
    return client.post(
        "/api/runs",
        json={"run_id": run_id, "max_claims": max_claims, "claim_id": claim_id},
    )


def start(client, claim_id, run_id="run-1", thread_id="t1"):
    return client.post(
        f"/api/claims/{claim_id}/start", json={"run_id": run_id, "thread_id": thread_id}
    )


def release(client, claim_id, thread_id="t1", reason="timeout"):
    return client.post(
        f"/api/claims/{claim_id}/release",
        json={"thread_id": thread_id, "reason": reason},
    )


def decide(client, claim_id, thread_id="t1", **changes):
    section = changes.get("policy_section", DECISION["policy_section"])
    client.post(f"/api/claims/{claim_id}/read", json={"thread_id": thread_id})
    client.post(
        f"/api/claims/{claim_id}/sections",
        json={"thread_id": thread_id, "document": "policy_wording", "number": section},
    )
    return client.post(
        f"/api/claims/{claim_id}/decision",
        json={**DECISION, "thread_id": thread_id, **changes},
    )


def claim(client, claim_id):
    return client.get(f"/api/claims/{claim_id}").json()


def run(client, run_id="run-1"):
    return client.get(f"/api/runs/{run_id}").json()


def test_two_failures_leave_a_claim_for_a_handler(client):
    assert open_run(client).status_code == 201
    assert start(client, "CLM-1001").status_code == 200
    assert release(client, "CLM-1001").json()["status"] == "waiting"
    first = claim(client, "CLM-1001")
    assert first["failed_attempts"] == 1
    assert first["activity"][-1]["event_type"] == "failed"
    assert first["activity"][-1]["detail"] == "timeout"
    assert start(client, "CLM-1001", thread_id="t2").status_code == 200
    assert release(client, "CLM-1001", "t2").json()["status"] == "needs_handler"
    assert start(client, "CLM-1001", thread_id="t3").status_code == 409
    summary = client.get("/api/claims").json()[0]
    assert summary["status"] == "needs_handler"
    assert summary["failed_attempts"] == 2
    assert [event["event_type"] for event in claim(client, "CLM-1001")["activity"]][
        -2:
    ] == ["failed", "left_for_handler"]


@pytest.mark.parametrize(
    "body",
    [
        {"run_id": "r", "max_claims": 0, "claim_id": None},
        {"run_id": "r", "max_claims": -1, "claim_id": None},
        {"run_id": "r", "max_claims": 1},
        {"run_id": "r", "claim_id": None},
        {"run_id": "r", "max_claims": 2, "claim_id": "CLM-1001"},
    ],
)
def test_run_inputs(client, body):
    assert client.post("/api/runs", json=body).status_code == 422


def test_duplicate_run_and_unknown_scope(client):
    assert open_run(client, claim_id="CLM-9999", max_claims=1).status_code == 404
    assert client.get("/api/runs/current").status_code == 404
    assert open_run(client).status_code == 201
    assert open_run(client).status_code == 409


def test_cap_counts_distinct_claims(client):
    open_run(client, max_claims=2)
    assert start(client, "CLM-1001").status_code == 200
    assert start(client, "CLM-1002", thread_id="t2").status_code == 200
    capped = start(client, "CLM-1003", thread_id="t3")
    assert capped.status_code == 409
    assert "cap" in capped.json()["detail"]
    release(client, "CLM-1001")
    assert start(client, "CLM-1001", thread_id="t4").status_code == 200
    assert run(client)["claim_ids"] == ["CLM-1001", "CLM-1002"]


def test_cap_above_the_queue_lets_every_claim_start(client):
    open_run(client, max_claims=30)
    for number in range(1001, 1026):
        assert start(client, f"CLM-{number}", thread_id=str(number)).status_code == 200


def test_interrupted_run_cannot_resume(client):
    open_run(client, "run-a")
    start(client, "CLM-1001", "run-a")
    interrupted = client.post(
        "/api/runs/run-a/interrupt", json={"summary": "Stopped by the handler"}
    )
    assert interrupted.json()["status"] == "interrupted"
    saved = claim(client, "CLM-1001")
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 0
    assert saved["activity"][-1]["event_type"] == "interrupted"
    assert start(client, "CLM-1001", "run-a").status_code == 409
    assert decide(client, "CLM-1001").status_code == 409
    assert release(client, "CLM-1001").status_code == 409
    assert start(client, "CLM-1002", "no-such-run").status_code == 409
    repeated = client.post("/api/runs/run-a/interrupt", json={"summary": "Again"})
    assert repeated.json()["summary"] == "Stopped by the handler"

    open_run(client, "run-b", max_claims=1)
    start(client, "CLM-1002", "run-b")
    decide(client, "CLM-1002")
    tick(client, "run-b", "CLM-1002")
    assert client.post("/api/runs/run-b/finish", json={"summary": "Done"}).is_success
    assert start(client, "CLM-1003", "run-b").status_code == 409
    assert (
        client.post("/api/runs/run-b/interrupt", json={"summary": "Late"}).status_code
        == 409
    )


def test_one_run_at_a_time_and_stale_recovery(client, clock):
    open_run(client, "run-a")
    start(client, "CLM-1003", "run-a", "t3")
    decide(client, "CLM-1003", "t3", payout_cents=100001)
    start(client, "CLM-1001", "run-a")
    busy = open_run(client, "run-b")
    assert busy.status_code == 409
    assert "still running" in busy.json()["detail"]
    clock(minutes=16)
    assert open_run(client, "run-b").status_code == 201
    old = run(client, "run-a")
    assert old["status"] == "interrupted"
    assert old["counts"]["waiting_for_sign_off"] == 1
    assert claim(client, "CLM-1001")["status"] == "waiting"
    assert claim(client, "CLM-1001")["failed_attempts"] == 0
    assert claim(client, "CLM-1003")["status"] == "waiting_for_sign_off"
    assert client.get("/api/runs/current").json()["run_id"] == "run-b"


def test_deadline_stops_new_claims_and_retries(client, clock):
    open_run(client, max_claims=2)
    start(client, "CLM-1001")
    release(client, "CLM-1001")
    clock(minutes=51)
    for claim_id in ("CLM-1001", "CLM-1002"):
        spent = start(client, claim_id, thread_id="t2")
        assert spent.status_code == 409
        assert spent.json()["detail"] == "Run budget spent"
    assert (
        client.post("/api/runs/run-1/finish", json={"summary": "Done"}).status_code
        == 409
    )
    stopped = client.post(
        "/api/runs/run-1/interrupt", json={"summary": "Run budget spent"}
    ).json()
    assert stopped["status"] == "interrupted"
    assert stopped["counts"]["worked"] == 1
    assert stopped["counts"]["not_reached"][0] == "CLM-1001"


def test_run_scoped_to_one_claim(client):
    open_run(client, claim_id="CLM-1001", max_claims=1)
    other = start(client, "CLM-1002")
    assert other.status_code == 409
    assert "only for CLM-1001" in other.json()["detail"]
    assert run(client)["missed"] == ["CLM-1001"]
    start(client, "CLM-1001")
    decide(client, "CLM-1001")
    assert client.post("/api/runs/run-1/finish", json={"summary": "Done"}).is_success
    open_run(client, "run-2", claim_id="CLM-1001", max_claims=1)
    assert start(client, "CLM-1001", "run-2", "t2").status_code == 409
    assert run(client, "run-2")["missed"] == []
    finished = client.post("/api/runs/run-2/finish", json={"summary": "Nothing to do"})
    assert finished.json()["counts"]["worked"] == 0
    assert claim(client, "CLM-1002")["activity"] == []


def test_finish_requires_every_claim_dealt_with(client):
    open_run(client, max_claims=1)
    missed = client.post("/api/runs/run-1/finish", json={"summary": "Done"})
    assert missed.status_code == 409
    assert "CLM-1001" in missed.json()["detail"]
    start(client, "CLM-1001")
    busy = client.post("/api/runs/run-1/finish", json={"summary": "Done"})
    assert busy.json()["detail"] == "A claim of this run is still in progress"
    decide(client, "CLM-1001")
    todos = [{"claim_id": None, "content": "Write the summary", "status": "pending"}]
    client.put("/api/runs/run-1/todos", json={"todos": todos})
    unfinished = client.post("/api/runs/run-1/finish", json={"summary": "Done"})
    assert unfinished.json()["detail"] == "The to-do list still has unfinished items"
    worked = {"claim_id": "CLM-1001", "content": "Work CLM-1001", "status": "completed"}
    client.put(
        "/api/runs/run-1/todos",
        json={"todos": [worked, {**todos[0], "status": "completed"}]},
    )
    finished = client.post("/api/runs/run-1/finish", json={"summary": "Done"}).json()
    assert finished["status"] == "finished"
    assert finished["counts"] == {
        "worked": 1,
        "decided": 1,
        "waiting_for_sign_off": 0,
        "approved_unpaid": 1,
        "left_for_handler": 0,
        "not_reached": [],
        "unused_slots": 0,
    }
    assert (
        client.post("/api/runs/run-1/finish", json={"summary": "Again"}).status_code
        == 409
    )


def test_todo_list_is_replaced(client):
    open_run(client)
    first = [{"claim_id": None, "content": "Plan the run", "status": "completed"}]
    second = [
        {"claim_id": "CLM-1002", "content": "Work CLM-1002", "status": "pending"},
        {"claim_id": "CLM-1001", "content": "Work CLM-1001", "status": "pending"},
    ]
    client.put("/api/runs/run-1/todos", json={"todos": first})
    client.put("/api/runs/run-1/todos", json={"todos": second})
    assert client.get("/api/runs/current").json()["todos"] == second
    bad = [{**second[0], "status": "maybe"}]
    assert client.put("/api/runs/run-1/todos", json={"todos": bad}).status_code == 422
    client.post("/api/runs/run-1/interrupt", json={"summary": "Stopped"})
    assert client.put("/api/runs/run-1/todos", json={"todos": first}).status_code == 409


def test_release_is_one_transaction(client, monkeypatch):
    open_run(client)
    start(client, "CLM-1001")
    add_event = workflow.add_event

    def fail_on_failed(store, connection, event):
        if event.event_type == "failed":
            raise RuntimeError("event insert failed")
        return add_event(store, connection, event)

    monkeypatch.setattr(workflow, "add_event", fail_on_failed)
    with pytest.raises(RuntimeError):
        release(client, "CLM-1001")
    saved = claim(client, "CLM-1001")
    assert saved["status"] == "in_progress"
    assert saved["failed_attempts"] == 0


def test_reseed_refuses_during_a_run(client, capsys):
    open_run(client)
    start(client, "CLM-1001")
    decide(client, "CLM-1001")
    assert reseed.main() == 1
    assert "still running" in capsys.readouterr().err
    with client.app.state.store.connect(write=True) as connection:
        connection.execute("UPDATE runs SET last_seen_at = '2000-01-01T00:00:00+00:00'")
    assert reseed.main() == 0
    assert "25 waiting claims" in capsys.readouterr().out
    assert {item["status"] for item in client.get("/api/claims").json()} == {"waiting"}
    assert client.get("/api/runs/current").status_code == 404
    assert claim(client, "CLM-1001")["decision"] is None


def test_run_operations_are_published(client):
    operations = {
        operation["operationId"]
        for path in client.get("/openapi.json").json()["paths"].values()
        for operation in path.values()
    }
    assert {
        "start_run",
        "get_run",
        "get_current_run",
        "write_run_todos",
        "finish_run",
        "interrupt_run",
    } <= operations


def test_todo_list_must_match_the_claims(client):
    open_run(client, max_claims=2)
    start(client, "CLM-1001")
    decide(client, "CLM-1001")

    def write(claim_id, status):
        item = {"claim_id": claim_id, "content": f"Work {claim_id}", "status": status}
        return client.put("/api/runs/run-1/todos", json={"todos": [item]})

    assert write("CLM-1001", "completed").status_code == 200
    for claim_id, status in [
        ("CLM-1002", "completed"),
        ("CLM-1001", "left_for_handler"),
        ("CLM-1001", "pending"),
        ("CLM-9999", "pending"),
    ]:
        rejected = write(claim_id, status)
        assert rejected.status_code == 409
        assert claim_id in rejected.json()["detail"]
    assert run(client)["todos"][0]["status"] == "completed"
    assert write("CLM-1002", "in_progress").status_code == 200
    assert write("CLM-1002", "pending").status_code == 200


def test_conflicts_carry_a_code(client, clock):
    open_run(client, max_claims=1)
    assert start(client, "CLM-1001").status_code == 200
    assert start(client, "CLM-1002", thread_id="t2").json()["code"] == "cap_reached"
    assert release(client, "CLM-1001", "other").json()["code"] == "not_owner"
    assert start(client, "CLM-1001", "no-such-run").json()["code"] == "run_not_running"
    release(client, "CLM-1001")
    clock(minutes=31)
    assert (
        start(client, "CLM-1001", thread_id="t3").json()["code"] == "run_budget_spent"
    )
    assert run(client)["budget_spent"] is True


def test_a_run_keeps_its_claims_and_history_after_another_run(client):
    open_run(client, "run-a", max_claims=2)
    start(client, "CLM-1001", "run-a")
    release(client, "CLM-1001")
    client.post("/api/runs/run-a/interrupt", json={"summary": "Stopped"})
    open_run(client, "run-b", max_claims=1)
    start(client, "CLM-1001", "run-b", "t2")
    decide(client, "CLM-1001", "t2")
    assert run(client, "run-a")["claim_ids"] == ["CLM-1001"]
    assert run(client, "run-b")["claim_ids"] == ["CLM-1001"]
    events = [
        (event["event_type"], event["run_id"])
        for event in claim(client, "CLM-1001")["activity"]
    ]
    assert events == [
        ("started", "run-a"),
        ("failed", "run-a"),
        ("started", "run-b"),
        ("claim_read", "run-b"),
        ("section_read", "run-b"),
        ("decided", "run-b"),
    ]


def test_not_reached_names_only_what_the_run_left_undone(client):
    open_run(client, max_claims=3)
    start(client, "CLM-1001")
    decide(client, "CLM-1001")
    start(client, "CLM-1002", thread_id="t2")
    release(client, "CLM-1002", "t2")
    live = run(client)["counts"]
    assert live["worked"] == 2
    assert live["decided"] == 1
    stopped = client.post("/api/runs/run-1/interrupt", json={"summary": "Stopped"})
    counts = stopped.json()["counts"]
    assert counts["not_reached"] == ["CLM-1002"]
    assert counts["unused_slots"] == 1

    open_run(client, "run-2", claim_id="CLM-1003", max_claims=1)
    scoped = client.post("/api/runs/run-2/interrupt", json={"summary": "Stopped"})
    assert scoped.json()["counts"]["not_reached"] == ["CLM-1003"]
    assert scoped.json()["counts"]["unused_slots"] == 0


def test_reading_the_current_run_recovers_a_stale_run(client, clock):
    open_run(client)
    start(client, "CLM-1001")
    assert client.get("/api/runs/current").json()["status"] == "running"
    clock(minutes=16)
    current = client.get("/api/runs/current").json()
    assert current["status"] == "interrupted"
    assert current["summary"] == "Interrupted: no activity for 15 minutes"
    saved = claim(client, "CLM-1001")
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 0


def test_todo_items_must_belong_to_the_run(client):
    open_run(client, "run-a", max_claims=1)
    start(client, "CLM-1001", "run-a")
    decide(client, "CLM-1001")
    tick(client, "run-a", "CLM-1001")
    assert client.post("/api/runs/run-a/finish", json={"summary": "Done"}).is_success
    open_run(client, "run-b", max_claims=2)

    def write(*items):
        todos = [
            {"claim_id": claim_id, "content": f"Work {claim_id}", "status": status}
            for claim_id, status in items
        ]
        return client.put("/api/runs/run-b/todos", json={"todos": todos})

    other_run = write(("CLM-1001", "completed"))
    assert other_run.status_code == 409
    assert other_run.json()["code"] == "todo_invalid"
    assert "CLM-1001" in other_run.json()["detail"]
    twice = write(("CLM-1002", "pending"), ("CLM-1002", "in_progress"))
    assert twice.status_code == 409
    assert "CLM-1002" in twice.json()["detail"]
    assert write(("", "pending")).status_code == 422
    assert run(client, "run-b")["todos"] == []


def test_run_reads_are_one_snapshot(client, monkeypatch):
    open_run(client)
    store = client.app.state.store
    writes = []
    todos = runs._todos

    def write_meanwhile(connection, run_id):
        other = sqlite3.connect(store.path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("UPDATE claims SET status = 'decided'")
            other.commit()
            writes.append("committed")
        except sqlite3.OperationalError:
            other.rollback()
            writes.append("blocked")
        finally:
            other.close()
        return todos(connection, run_id)

    monkeypatch.setattr(runs, "_todos", write_meanwhile)
    seen = run(client)
    assert writes == ["blocked"]
    assert len(seen["missed"]) == 25


def test_reseed_waits_for_a_run_being_opened(client):
    store = client.app.state.store
    opening = threading.Event()

    def open_slowly():
        other = sqlite3.connect(store.path)
        other.execute("BEGIN IMMEDIATE")
        stamp = datetime.now(UTC).isoformat()
        other.execute(
            "INSERT INTO runs (run_id, max_claims, status, started_at, last_seen_at,"
            " deadline_at) VALUES ('run-x', 1, 'running', ?, ?, ?)",
            (stamp, stamp, stamp),
        )
        opening.set()
        time.sleep(0.3)
        other.commit()
        other.close()

    thread = threading.Thread(target=open_slowly)
    thread.start()
    opening.wait()
    assert reseed.main() == 1
    thread.join()
    assert run(client, "run-x")["status"] == "running"


def test_a_queue_run_finishes_only_with_each_claim_ticked_off(client):
    open_run(client, max_claims=1)
    start(client, "CLM-1001")
    decide(client, "CLM-1001")
    finish = {"summary": "Done"}
    unplanned = client.post("/api/runs/run-1/finish", json=finish)
    assert unplanned.status_code == 409
    assert unplanned.json() == {
        "detail": "No finished to-do item for CLM-1001",
        "code": "run_unfinished",
    }
    done = {"claim_id": "CLM-1001", "content": "Work CLM-1001", "status": "completed"}
    client.put("/api/runs/run-1/todos", json={"todos": [done]})
    note = {"claim_id": None, "content": "Summarize", "status": "completed"}
    client.put("/api/runs/run-1/todos", json={"todos": [note]})
    erased = client.post("/api/runs/run-1/finish", json=finish)
    assert erased.json()["detail"] == "No finished to-do item for CLM-1001"
    client.put("/api/runs/run-1/todos", json={"todos": [done, note]})
    assert client.post("/api/runs/run-1/finish", json=finish).status_code == 200
