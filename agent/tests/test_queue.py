from datetime import UTC, datetime, timedelta

import httpx
import httpx2
import openai
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from agent import __main__ as cli
from agent import api, main, queue
from agent.tests.stubs import ask, call, decides, fails, queue_model
from backend.main import app

RUN = "run-1"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("UNDERCOVER_DB", str(tmp_path / "queue.sqlite3"))
    with TestClient(app) as client:

        def transport(request):
            response = client.request(
                request.method,
                str(request.url),
                headers=dict(request.headers),
                content=request.content,
            )
            return httpx.Response(response.status_code, content=response.content)

        monkeypatch.setattr(
            api,
            "backend",
            lambda: httpx.Client(
                base_url="http://testserver", transport=httpx.MockTransport(transport)
            ),
        )
        yield client
        assert_one_decision_and_payment(client)


def open_run(client, max_claims, claim_id=None):
    response = client.post(
        "/api/runs",
        json={"run_id": RUN, "max_claims": max_claims, "claim_id": claim_id},
    )
    assert response.status_code == 201


def work(claim_id):
    return ask(call("work_claim", claim_id=claim_id))


def todos(*items):
    return ask(
        call(
            "write_todos",
            todos=[
                {"claim_id": claim_id, "content": f"Work {claim_id}", "status": status}
                for claim_id, status in items
            ],
        )
    )


def finish(summary="Done."):
    return ask(call("finish_run", summary=summary))


DONE = AIMessage(content="Finished.")


def always_decides(claim_id, attempt):
    return decides()


def run_queue(client, max_claims, messages, claims=always_decides, lines=None):
    if client.get("/api/runs/current").status_code == 404:
        open_run(client, max_claims)
    models = queue.Models(queue_model(messages), claims)
    if lines is None:
        return queue.run_queue(max_claims, RUN, models)
    return queue.run_queue(max_claims, RUN, models, lambda o: lines.append(o.line))


def statuses(client):
    return {
        claim["claim_id"]: claim["status"] for claim in client.get("/api/claims").json()
    }


def assert_one_decision_and_payment(client):
    for summary in client.get("/api/claims").json():
        claim = client.get(f"/api/claims/{summary['claim_id']}").json()
        events = [event["event_type"] for event in claim["activity"]]
        assert events.count("decided") <= 1
        assert events.count("paid") <= 1
        if "paid" in events:
            assert events.index("decided") < events.index("paid")
            assert claim["payment"]["amount_cents"] == claim["decision"]["payout_cents"]


def test_todo_list_is_stored_and_the_agent_chooses_the_order(client):
    snapshots = []

    def claims(claim_id, attempt):
        snapshots.append(client.get("/api/runs/current").json()["todos"])
        return decides()

    run = run_queue(
        client,
        2,
        [
            ask(call("list_waiting_claims")),
            todos(("CLM-1010", "pending"), ("CLM-1002", "pending")),
            todos(("CLM-1010", "in_progress"), ("CLM-1002", "pending")),
            work("CLM-1010"),
            todos(("CLM-1010", "completed"), ("CLM-1002", "in_progress")),
            work("CLM-1002"),
            todos(("CLM-1010", "completed"), ("CLM-1002", "completed")),
            finish("Two claims decided."),
            DONE,
        ],
        claims,
    )
    assert run["status"] == "finished"
    assert run["summary"] == "Two claims decided."
    assert [todo["status"] for todo in snapshots[0]] == ["in_progress", "pending"]
    assert [todo["status"] for todo in snapshots[1]] == ["completed", "in_progress"]
    assert [todo["status"] for todo in run["todos"]] == ["completed", "completed"]
    decided = {
        claim_id: client.get(f"/api/claims/{claim_id}").json()["decision"]["decided_at"]
        for claim_id in ("CLM-1010", "CLM-1002")
    }
    assert decided["CLM-1010"] < decided["CLM-1002"]


def test_false_todo_items_are_refused(client):
    model = queue_model(
        [
            todos(("CLM-1001", "completed")),
            work("CLM-1001"),
            todos(("CLM-1001", "left_for_handler")),
            todos(("CLM-1001", "completed")),
            finish(),
            DONE,
        ]
    )
    open_run(client, 1)
    run = queue.run_queue(1, RUN, queue.Models(model, always_decides))
    assert "CLM-1001 can't be completed: it is waiting" in model.observed[1][-1].text
    assert "can't be left_for_handler" in model.observed[3][-1].text
    assert run["status"] == "finished"
    assert run["todos"][0]["status"] == "completed"


def test_cap_stops_new_claims(client):
    lines = []
    run = run_queue(
        client,
        2,
        [
            work("CLM-1001"),
            work("CLM-1002"),
            work("CLM-1003"),
            todos(("CLM-1001", "completed"), ("CLM-1002", "completed")),
            finish(),
            DONE,
        ],
        lines=lines,
    )
    assert lines[2] == "CLM-1003: not started, the run has reached its cap"
    assert run["status"] == "finished"
    assert run["claim_ids"] == ["CLM-1001", "CLM-1002"]
    assert list(statuses(client).values()).count("waiting") == 23


def test_cap_of_one(client):
    run = run_queue(client, 1, [work("CLM-1001"), finish(), DONE])
    assert run["claim_ids"] == ["CLM-1001"]
    assert list(statuses(client).values()).count("waiting") == 24


def test_cap_above_the_queue_works_every_claim(client):
    ids = [f"CLM-{number}" for number in range(1001, 1026)]
    run = run_queue(
        client,
        30,
        [
            *(work(claim_id) for claim_id in ids),
            todos(*((claim_id, "completed") for claim_id in ids)),
            finish(),
            DONE,
        ],
    )
    assert run["status"] == "finished"
    assert run["counts"]["worked"] == 25
    assert "waiting" not in statuses(client).values()
    assert_one_decision_and_payment(client)


def test_refusals_use_no_slot_and_count_no_failure(client):
    with client.app.state.store.connect(write=True) as connection:
        for claim_id, status in [
            ("CLM-1001", "decided"),
            ("CLM-1002", "waiting_for_sign_off"),
            ("CLM-1003", "needs_handler"),
        ]:
            connection.execute(
                "UPDATE claims SET status = ? WHERE claim_id = ?", (status, claim_id)
            )
    lines = []
    run = run_queue(
        client,
        1,
        [
            work("CLM-1001"),
            work("CLM-1002"),
            work("CLM-1003"),
            work("CLM-9999"),
            work("CLM-1004"),
            finish(),
            DONE,
        ],
        lines=lines,
    )
    assert lines[:4] == [
        "CLM-1001: not started, the claim is decided",
        "CLM-1002: not started, the claim is waiting for sign-off",
        "CLM-1003: not started, the claim is left for a handler",
        "CLM-9999: not started, claim not found",
    ]
    assert run["claim_ids"] == ["CLM-1004"]
    assert {claim["failed_attempts"] for claim in client.get("/api/claims").json()} == {
        0
    }


def test_failed_claim_is_retried_without_a_second_slot(client):
    def claims(claim_id, attempt):
        return fails() if (claim_id, attempt) == ("CLM-1001", 1) else decides()

    lines = []
    run = run_queue(
        client,
        2,
        [
            work("CLM-1001"),
            work("CLM-1002"),
            work("CLM-1001"),
            todos(("CLM-1001", "completed"), ("CLM-1002", "completed")),
            finish(),
            DONE,
        ],
        claims,
        lines,
    )
    assert lines == [
        "CLM-1001: failed (model unavailable), back in the queue",
        "CLM-1002: approve, $420.00 (paid)",
        "CLM-1001: approve, $420.00 (paid)",
    ]
    assert run["status"] == "finished"
    assert run["claim_ids"] == ["CLM-1001", "CLM-1002"]
    assert_one_decision_and_payment(client)


def test_two_failures_leave_the_claim_for_a_handler(client):
    lines = []
    run = run_queue(
        client,
        1,
        [
            work("CLM-1001"),
            work("CLM-1001"),
            todos(("CLM-1001", "left_for_handler")),
            finish(),
            DONE,
        ],
        lambda claim_id, attempt: fails(),
        lines,
    )
    assert lines[1] == "CLM-1001: failed (model unavailable), left for a handler"
    assert statuses(client)["CLM-1001"] == "needs_handler"
    assert run["status"] == "finished"
    assert run["counts"]["left_for_handler"] == 1


def test_finishing_early_is_refused_and_stopping_is_sent_back(client):
    model = queue_model(
        [
            work("CLM-1001"),
            finish("Too early."),
            AIMessage(content="I am done."),
            work("CLM-1002"),
            todos(("CLM-1001", "completed"), ("CLM-1002", "completed")),
            finish("Two decided."),
            DONE,
        ]
    )
    open_run(client, 2)
    run = queue.run_queue(2, RUN, queue.Models(model, always_decides))
    refused = model.observed[2][-1].text
    assert refused.startswith("Not finished: Claims still to work: CLM-1002")
    assert "The run is not finished" in model.observed[3][-1].text
    assert run["status"] == "finished"
    assert run["summary"] == "Two decided."


def test_a_model_that_keeps_stopping_is_interrupted_with_a_true_summary(client):
    def stopping():
        while True:
            yield AIMessage(content="Nothing to do.")

    model = queue_model(stopping())
    open_run(client, 1)
    run = queue.run_queue(1, RUN, queue.Models(model, always_decides))
    assert len(model.observed) == queue.queue_call_limit(1)
    assert run["status"] == "interrupted"
    assert run["summary"] == (
        "The agent stopped before finishing the run: model call limit reached."
        " Claims not reached: none; slots unused: 1."
    )
    assert run["counts"]["worked"] == 0
    assert run["counts"]["not_reached"] == []
    assert run["counts"]["unused_slots"] == 1
    assert "in_progress" not in statuses(client).values()


def test_parallel_work_calls_respect_the_cap(client):
    lines = []
    run = run_queue(
        client,
        1,
        [
            ask(
                call("work_claim", claim_id="CLM-1001"),
                call("work_claim", claim_id="CLM-1002"),
            ),
            finish(),
            DONE,
        ],
        lines=lines,
    )
    assert len(run["claim_ids"]) == 1
    assert (
        sum("not started, the run has reached its cap" in line for line in lines) == 1
    )


def test_work_and_finish_together_never_finish_early(client):
    run = run_queue(
        client,
        2,
        [
            ask(
                call("work_claim", claim_id="CLM-1001"), call("finish_run", summary="x")
            ),
            work("CLM-1002"),
            todos(("CLM-1001", "completed"), ("CLM-1002", "completed")),
            finish("Two decided."),
            DONE,
        ],
    )
    assert run["status"] == "finished"
    assert run["summary"] == "Two decided."
    assert run["counts"]["worked"] == 2


def test_todos_and_work_together_never_store_a_false_item(client):
    item = {"claim_id": "CLM-1001", "content": "Work CLM-1001", "status": "completed"}
    during = []
    calls = [
        call("write_todos", todos=[item]),
        call("work_claim", claim_id="CLM-1001"),
    ]

    def claims(claim_id, attempt):
        during.append(client.get("/api/runs/current").json()["todos"])
        return decides()

    model = queue_model(
        [
            ask(*calls),
            todos(("CLM-1001", "completed")),
            finish(),
            DONE,
        ]
    )
    open_run(client, 1)
    run = queue.run_queue(1, RUN, queue.Models(model, claims))
    replies = {
        message.name: message.content
        for message in model.observed[1]
        if isinstance(message, ToolMessage)
    }
    assert during == [[]]
    if replies["write_todos"] == "To-do list saved.":
        assert replies["work_claim"] == "CLM-1001: approve, $420.00 (paid)"
    else:
        assert str(replies["write_todos"]).startswith("To-do list not saved: CLM-1001")
    assert run["status"] == "finished"
    assert run["todos"] == [item]


def test_two_todo_writes_together_store_one_list(client):
    first = [{"claim_id": None, "content": "First", "status": "completed"}]
    second = [{"claim_id": None, "content": "Second", "status": "completed"}]
    snapshot = []

    def claims(claim_id, attempt):
        snapshot.append(client.get("/api/runs/current").json()["todos"])
        return decides()

    run_queue(
        client,
        1,
        [
            ask(call("write_todos", todos=first), call("write_todos", todos=second)),
            work("CLM-1001"),
            finish(),
            DONE,
        ],
        claims,
    )
    assert snapshot[0] in (first, second)


def advance(client, minutes):
    later = datetime.now(UTC) + timedelta(minutes=minutes)
    client.app.state.store.now = lambda: later


def test_spent_budget_interrupts_a_run_with_claims_missed(client):
    def messages():
        yield work("CLM-1001")
        advance(client, 60)
        yield work("CLM-1002")
        yield finish()

    lines = []
    run = run_queue(client, 2, messages(), lines=lines)
    assert run["status"] == "interrupted"
    assert "run budget spent" in run["summary"]
    assert run["counts"]["not_reached"] == []
    assert run["counts"]["unused_slots"] == 1
    assert run["counts"]["worked"] == 1
    assert lines == ["CLM-1001: approve, $420.00 (paid)"]


def test_spent_budget_with_nothing_missed_finishes(client):
    def messages():
        yield work("CLM-1001")
        advance(client, 60)
        yield todos(("CLM-1001", "completed"))
        yield finish("One decided.")
        yield DONE

    run = run_queue(client, 1, messages())
    assert run["status"] == "finished"
    assert run["summary"] == "One decided."


def test_recovered_run_cannot_resume(client):
    def claims(claim_id, attempt):
        def messages():
            yield ask(call("get_claim"))
            advance(client, 16)
            client.post(
                "/api/runs",
                json={"run_id": "run-2", "max_claims": 1, "claim_id": "CLM-1025"},
            )
            yield ask(call("read_section", document="policy_wording", number=3))
            yield ask(
                call(
                    "record_decision",
                    **{
                        "outcome": "approve",
                        "payout_cents": 42000,
                        "reason_sentences": ["Covered.", "Documented."],
                        "policy_section": 3,
                    },
                )
            )

        model = decides()
        model.messages = messages()
        return model

    run = run_queue(
        client, 2, [work("CLM-1001"), work("CLM-1002"), finish(), DONE], claims
    )
    assert run["status"] == "interrupted"
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 0
    assert saved["decision"] is None
    assert client.get("/api/claims/CLM-1002").json()["activity"] == []
    item = [{"claim_id": None, "content": "Late", "status": "completed"}]
    assert client.put(f"/api/runs/{RUN}/todos", json={"todos": item}).status_code == 409
    assert (
        client.post(f"/api/runs/{RUN}/finish", json={"summary": "x"}).status_code == 409
    )
    late = {"run_id": RUN, "thread_id": "late"}
    assert client.post("/api/claims/CLM-1002/start", json=late).status_code == 409


def patch_queue(monkeypatch, messages, claims=always_decides):
    models = queue.Models(queue_model(messages), claims)
    monkeypatch.setattr(
        cli,
        "run_queue",
        lambda max_claims, run_id, report: queue.run_queue(
            max_claims, run_id, models, report
        ),
    )


def test_cli_cap_and_summary(client, monkeypatch, capsys):
    patch_queue(
        monkeypatch,
        [
            work("CLM-1001"),
            work("CLM-1002"),
            todos(("CLM-1001", "completed"), ("CLM-1002", "completed")),
            finish("Two."),
            DONE,
        ],
    )
    assert cli.main(["--max", "2"]) == 0
    out = capsys.readouterr().out
    assert "CLM-1002: approve, $420.00 (paid)" in out
    assert "Run finished: Two." in out
    assert "Worked 2: 2 decided" in out
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--max", "0"])
    assert stopped.value.code == 2


def test_ctrl_c_interrupts_the_run_without_counting_a_failure(client, monkeypatch):
    def claims(claim_id, attempt):
        def messages():
            yield ask(call("get_claim"))
            raise KeyboardInterrupt

        model = decides()
        model.messages = messages()
        return model

    patch_queue(monkeypatch, [work("CLM-1001")], claims)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["--max", "1"])
    run = client.get("/api/runs/current").json()
    assert run["status"] == "interrupted"
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 0


def test_cli_one_claim_retries_once(client, monkeypatch, capsys):
    models = iter([fails(), decides()])
    monkeypatch.setattr(main, "model", lambda: next(models))
    assert cli.main(["CLM-1001"]) == 0
    captured = capsys.readouterr()
    assert "CLM-1001: failed (model unavailable), retrying" in captured.err
    assert "CLM-1001: approve, $420.00 (paid)" in captured.out
    assert statuses(client)["CLM-1001"] == "decided"
    assert client.get("/api/runs/current").json()["status"] == "finished"


def untouched(client, claim_id="CLM-1001"):
    return all(
        claim["status"] == "waiting" and claim["run_id"] is None
        for claim in client.get("/api/claims").json()
        if claim["claim_id"] != claim_id
    ) and all(
        client.get(f"/api/claims/{other}").json()["activity"] == []
        for other in ("CLM-1002", "CLM-1003")
    )


def test_cli_one_claim_never_touches_other_claims(client, monkeypatch, capsys):
    assert cli.main(["CLM-9999"]) == 1
    assert "CLM-9999: claim not found" in capsys.readouterr().err
    assert client.get("/api/runs/current").status_code == 404

    monkeypatch.setattr(main, "model", fails)
    assert cli.main(["CLM-1001"]) == 1
    assert "left for a handler" in capsys.readouterr().err
    assert statuses(client)["CLM-1001"] == "needs_handler"
    assert untouched(client)

    assert cli.main(["CLM-1001"]) == 1
    assert (
        "CLM-1001: not started, the claim is left for a handler"
        in capsys.readouterr().err
    )
    assert untouched(client)


def test_cli_one_claim_already_decided(client, monkeypatch, capsys):
    monkeypatch.setattr(main, "model", decides)
    assert cli.main(["CLM-1001"]) == 0
    capsys.readouterr()
    assert cli.main(["CLM-1001"]) == 1
    assert "not started, the claim is decided" in capsys.readouterr().err
    assert untouched(client)


def test_cli_empty_queue_and_second_run(client, capsys):
    open_run(client, 1)
    assert cli.main(["CLM-1002"]) == 1
    assert "still running" in capsys.readouterr().err
    with client.app.state.store.connect(write=True) as connection:
        connection.execute("UPDATE claims SET status = 'decided'")
    assert cli.main([]) == 0
    assert capsys.readouterr().out == "No waiting claims.\n"


def test_a_provider_rejection_ends_the_run_without_counting_a_failure(client):
    request = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    rejection = openai.AuthenticationError(
        "Invalid API key", response=httpx2.Response(401, request=request), body=None
    )
    seen = []

    def rejected(claim_id, attempt):
        seen.append(claim_id)

        def messages():
            raise rejection
            yield

        model = decides()
        model.messages = messages()
        return model

    open_run(client, 2)
    run = run_queue(client, 2, [work("CLM-1001"), work("CLM-1002"), DONE], rejected)
    assert seen == ["CLM-1001"]
    assert run["status"] == "interrupted"
    assert "invalid api key" in run["summary"].lower()
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 0


def test_a_spent_budget_stops_the_queue_agent_at_its_next_call(client):
    def messages():
        yield work("CLM-1001")
        advance(client, 60)
        while True:
            yield todos(("CLM-1001", "completed"))

    model = queue_model(messages())
    open_run(client, 2)
    run = queue.run_queue(2, RUN, queue.Models(model, always_decides))
    assert len(model.observed) == 2
    assert run["status"] == "interrupted"
    assert "run budget spent" in run["summary"]


def plan_states(claims, done, current=None):
    return todos(
        *[
            (claim_id, "completed" if claim_id in done else "in_progress")
            if claim_id in done or claim_id == current
            else (claim_id, "pending")
            for claim_id in claims
        ]
    )


def test_every_claim_can_fail_once_and_be_retried_within_the_call_limit(client):
    claims = [f"CLM-{number}" for number in range(1001, 1006)]

    def messages():
        yield ask(call("list_waiting_claims"))
        yield plan_states(claims, [])
        done = []
        for claim_id in claims:
            for _ in ("first", "retry"):
                yield plan_states(claims, done, claim_id)
                yield work(claim_id)
                if _ == "first":
                    yield plan_states(claims, done, claim_id)
            done.append(claim_id)
            yield plan_states(claims, done)
        yield ask(call("list_waiting_claims"))
        yield finish("Five decided after one retry each.")
        yield DONE

    def fails_first(claim_id, attempt):
        return fails() if attempt == 1 else decides()

    run = run_queue(client, 5, messages(), fails_first)
    assert run["status"] == "finished"
    assert run["counts"]["decided"] == 5


def test_the_implicit_cap_counts_claims_freed_from_a_stale_run(client, monkeypatch):
    open_run(client, 1)
    client.post("/api/claims/CLM-1001/start", json={"thread_id": "t", "run_id": RUN})
    advance(client, 20)
    caps = []

    def queue_run(max_claims, run_id, report):
        caps.append(max_claims)
        return client.post(
            f"/api/runs/{run_id}/interrupt", json={"summary": "Test"}
        ).json()

    monkeypatch.setattr(cli, "run_queue", queue_run)
    cli.main([])
    assert caps == [25]


def test_a_failed_cleanup_does_not_hide_ctrl_c(client, monkeypatch, capsys):
    def interrupted(max_claims, run_id, report):
        raise KeyboardInterrupt

    def transport(request):
        if request.url.path.endswith("/interrupt"):
            raise httpx.ConnectError("backend down", request=request)
        response = client.request(
            request.method,
            str(request.url),
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(response.status_code, content=response.content)

    monkeypatch.setattr(cli, "run_queue", interrupted)
    monkeypatch.setattr(
        api,
        "backend",
        lambda: httpx.Client(
            base_url="http://testserver", transport=httpx.MockTransport(transport)
        ),
    )
    with pytest.raises(KeyboardInterrupt):
        cli.main(["--max", "1"])
    assert "Could not interrupt the run" in capsys.readouterr().err
    client.post(
        f"/api/runs/{client.get('/api/runs/current').json()['run_id']}/interrupt",
        json={"summary": "Test cleanup"},
    )


def test_a_refusal_without_a_json_body_is_an_http_error():
    def transport(request):
        return httpx.Response(404, text="<html>Not here</html>")

    with (
        httpx.Client(
            base_url="http://testserver", transport=httpx.MockTransport(transport)
        ) as proxy,
        pytest.raises(httpx.HTTPStatusError),
    ):
        api.get(proxy, "/api/runs/x")


def test_a_backend_that_is_down_is_reported_without_a_traceback(
    client, monkeypatch, capsys
):
    def down(request):
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(
        api,
        "backend",
        lambda: httpx.Client(
            base_url="http://testserver", transport=httpx.MockTransport(down)
        ),
    )
    assert cli.main(["--max", "1"]) == 1
    assert "Could not reach the backend" in capsys.readouterr().err
