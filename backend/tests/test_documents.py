import re

import pytest
from fastapi.testclient import TestClient

from backend import store as store_module
from backend.instructions import CLAIM, QUEUE
from backend.main import app

PATH = "/api/claims/CLM-1001"
THREAD = {"thread_id": "t1"}
DECISION = {
    **THREAD,
    "outcome": "approve",
    "payout_cents": 42000,
    "reason_sentences": ["The delay is covered.", "Receipts support the amount."],
    "policy_section": 3,
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("UNDERCOVER_DB", str(tmp_path / "documents.sqlite3"))
    with TestClient(app) as client:
        client.post(
            "/api/runs", json={"run_id": "run-1", "max_claims": 25, "claim_id": None}
        )
        client.post(f"{PATH}/start", json={**THREAD, "run_id": "run-1"})
        yield client


def read(client, document, number, thread=THREAD):
    return client.post(
        f"{PATH}/sections", json={**thread, "document": document, "number": number}
    )


def search(client, query):
    return client.post(f"{PATH}/search", json={**THREAD, "query": query})


def test_sections_are_listed_with_topics(client):
    manual = client.get("/api/documents/claims_manual/sections").json()
    assert manual["version"] == "2026.2"
    assert [section["number"] for section in manual["sections"]] == list(range(1, 15))
    assert "Wild animals" in manual["sections"][6]["topics"]
    wording = client.get("/api/documents/policy_wording/sections").json()
    assert wording["version"] == "2026.1"
    assert len(wording["sections"]) == 12
    assert client.get("/api/documents/evals/sections").status_code == 404


def test_reading_a_section_records_it(client):
    section = read(client, "claims_manual", 9).json()
    assert section["title"] == "Repeat claims"
    assert "third claim within any 12 month period" in section["text"]
    reads = [
        event
        for event in client.get(PATH).json()["activity"]
        if event["event_type"] == "section_read"
    ]
    assert len(reads) == 1
    assert reads[0]["document"] == "claims_manual"
    assert reads[0]["section"] == 9
    assert reads[0]["detail"] == "Claims manual 9. Repeat claims"
    assert read(client, "claims_manual", 99).status_code == 404
    assert read(client, "evals", 1).status_code == 404


def test_search_ranks_sections(client):
    assert search(client, "monkey").json()[0] == {
        "document": "claims_manual",
        "number": 7,
        "title": "Interpretation notes",
        "snippet": search(client, "monkey").json()[0]["snippet"],
    }
    assert "Monkeys" in search(client, "monkey").json()[0]["snippet"]
    meals = search(client, "meals without receipts").json()
    assert (meals[0]["document"], meals[0]["number"]) == ("claims_manual", 10)
    assert len(meals) <= 5
    assert search(client, "").status_code == 422
    searched = client.get(PATH).json()["activity"][-1]
    assert searched["event_type"] == "document_searched"
    assert searched["detail"] == "meals without receipts"


def test_reads_need_the_thread_that_holds_the_claim(client):
    other = {"thread_id": "other"}
    assert read(client, "policy_wording", 3, other).status_code == 409
    assert client.post(f"{PATH}/read", json=other).status_code == 409
    client.post("/api/runs/run-1/interrupt", json={"summary": "Stopped"})
    assert read(client, "policy_wording", 3).status_code == 409
    assert (
        client.post(f"{PATH}/search", json={**THREAD, "query": "delay"}).status_code
        == 409
    )
    assert not [
        event
        for event in client.get(PATH).json()["activity"]
        if event["event_type"] in {"section_read", "claim_read", "document_searched"}
    ]


def test_decision_needs_the_claim_and_the_cited_section_read(client):
    unread = client.post(f"{PATH}/decision", json=DECISION)
    assert unread.status_code == 409
    assert unread.json()["detail"] == "Read the claim before deciding it"
    assert client.post(f"{PATH}/read", json=THREAD).status_code == 200
    read(client, "policy_wording", 5)
    wrong = client.post(f"{PATH}/decision", json=DECISION)
    assert wrong.status_code == 409
    assert "section 3" in wrong.json()["detail"]
    read(client, "claims_manual", 3)
    assert client.post(f"{PATH}/decision", json=DECISION).status_code == 409
    read(client, "policy_wording", 3)
    assert client.post(f"{PATH}/decision", json=DECISION).status_code == 200


def test_another_threads_reads_do_not_count(client):
    client.post(f"{PATH}/read", json=THREAD)
    read(client, "policy_wording", 3)
    client.post(f"{PATH}/release", json={**THREAD, "reason": "timeout"})
    client.post(f"{PATH}/start", json={"thread_id": "t2", "run_id": "run-1"})
    second = {**DECISION, "thread_id": "t2"}
    assert client.post(f"{PATH}/decision", json=second).status_code == 409
    client.post(f"{PATH}/read", json={"thread_id": "t2"})
    read(client, "policy_wording", 3, {"thread_id": "t2"})
    assert client.post(f"{PATH}/decision", json=second).status_code == 200


def test_instructions_for_both_agents(client):
    instructions = client.get("/api/agent-instructions").json()
    assert instructions == {"queue": QUEUE, "claim": CLAIM}
    assert QUEUE.strip()
    assert CLAIM.strip()
    assert not re.search(r"CLM-\d{4}", QUEUE + CLAIM)
    assert client.post("/api/agent-instructions", json={}).status_code == 405


def test_a_claim_read_that_fails_is_not_recorded(client, monkeypatch):
    class Broken:
        @staticmethod
        def model_validate(data):
            raise RuntimeError("evidence could not be built")

    monkeypatch.setattr(store_module, "ClaimDetail", Broken)
    with pytest.raises(RuntimeError):
        client.post(f"{PATH}/read", json=THREAD)
    monkeypatch.undo()
    events = [event["event_type"] for event in client.get(PATH).json()["activity"]]
    assert "claim_read" not in events
