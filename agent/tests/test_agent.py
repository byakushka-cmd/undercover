from itertools import count

import httpx
import httpx2
import openai
import pytest
from fastapi.testclient import TestClient
from langchain.agents.middleware import ModelCallLimitMiddleware, ModelRetryMiddleware
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from pydantic import Field

from agent import __main__ as cli
from agent import api, main, queue
from agent.tests import stubs
from backend.main import app


class StubModel(GenericFakeChatModel):
    """Give scripted replies in place of a real model."""

    observed: list[list[BaseMessage]] = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        assert [tool.name for tool in tools] == TOOLS
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.observed.append(messages)
        return super()._generate(messages, stop, run_manager, **kwargs)


RUN = "run-1"
TOOLS = [
    "get_claim",
    "list_sections",
    "search_documents",
    "read_section",
    "record_decision",
]


def call(name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


def reads(section=3):
    return [
        call("get_claim"),
        call("read_section", document="policy_wording", number=section),
    ]


def stub(payout=42000, outcome="approve", section=3, read_section=None):
    decision = {
        "outcome": outcome,
        "payout_cents": payout,
        "reason_sentences": [
            "The policy terms determine the claim outcome.",
            "The submitted evidence supports this decision.",
        ],
        "policy_section": section,
    }
    return StubModel(
        messages=iter(
            [
                *reads(read_section or section),
                call("record_decision", **decision),
                AIMessage(content="Done."),
            ]
        )
    )


def relay(client, request):
    response = client.request(
        request.method,
        str(request.url),
        headers=dict(request.headers),
        content=request.content,
    )
    return httpx.Response(response.status_code, content=response.content)


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("UNDERCOVER_DB", str(tmp_path / "pilot.sqlite3"))
    with TestClient(app) as client:
        client.post(
            "/api/runs", json={"run_id": RUN, "max_claims": 25, "claim_id": None}
        )

        def transport(request):
            assert request.url.path.startswith("/api/")
            return relay(client, request)

        monkeypatch.setattr(
            api,
            "backend",
            lambda: httpx.Client(
                base_url="http://testserver", transport=httpx.MockTransport(transport)
            ),
        )
        yield client


def test_run_fetches_context_and_pays(client):
    llm = stub()
    result = main.run("CLM-1001", "thread-1", RUN, llm)
    assert result["status"] == "decided"
    assert result["decision"]["payout_cents"] == 42000
    assert result["decision"]["policy_section"] == 3
    assert result["payment"]["amount_cents"] == 42000
    system, user = llm.observed[0]
    assert system.content == client.get("/api/agent-instructions").json()["claim"]
    assert "CLM-1001" in user.text
    assert "## " not in user.text
    assert "Trip Delay" not in user.text
    evidence = llm.observed[1][-1].text
    assert all(
        term in evidence
        for term in (
            '"previous_claims"',
            '"documents"',
            '"add_ons"',
            '"plan": "premium"',
            "Meridian Air",
        )
    )
    assert llm.observed[2][-1].text.startswith("policy_wording 3. Trip Delay")
    assert (
        client.post("/api/agent-instructions", json={"text": "Changed"}).status_code
        == 405
    )
    detail = client.get("/api/claims/CLM-1001").json()
    assert [event["event_type"] for event in detail["activity"]] == [
        "started",
        "claim_read",
        "section_read",
        "decided",
        "paid",
    ]


@pytest.mark.parametrize(
    ("payout", "outcome", "section", "status"),
    [
        (0, "decline", 9, "decided"),
        (0, "refer", 11, "decided"),
        (25000, "approve", 5, "decided"),
        (100001, "approve", 7, "waiting_for_sign_off"),
    ],
)
def test_dispositions(client, payout, outcome, section, status):
    result = main.run("CLM-1001", "thread-1", RUN, stub(payout, outcome, section))
    assert result["status"] == status
    assert result["decision"]["outcome"] == outcome
    assert result["decision"]["payout_cents"] == payout
    if outcome == "approve" and status == "decided":
        assert result["payment"]["amount_cents"] == payout
    else:
        assert result["payment"] is None


def test_bad_or_missing_decision_releases_claim(client):
    bad = stub(section=42, read_section=3)
    with pytest.raises(main.RunError, match="without recording a decision"):
        main.run("CLM-1001", "bad-section", RUN, bad)
    assert "Decision rejected" in bad.observed[-1][-1].text
    assert client.get("/api/claims/CLM-1001").json()["status"] == "waiting"


def test_model_failure_releases_claim(client):
    def fail():
        raise RuntimeError("model unavailable")
        yield

    with pytest.raises(main.RunError, match="model unavailable"):
        main.run("CLM-1001", "failed", RUN, StubModel(messages=fail()))
    assert client.get("/api/claims/CLM-1001").json()["status"] == "waiting"


@pytest.mark.parametrize("lost_response", [True, False])
def test_payment_failure_preserves_decision(client, monkeypatch, lost_response):
    def transport(request):
        if request.url.path.endswith("/payment"):
            if lost_response:
                assert relay(client, request).status_code == 200
                raise httpx.ReadTimeout("Response lost", request=request)
            return httpx.Response(503)
        return relay(client, request)

    monkeypatch.setattr(
        api,
        "backend",
        lambda: httpx.Client(
            base_url="http://testserver", transport=httpx.MockTransport(transport)
        ),
    )
    if lost_response:
        assert (
            main.run("CLM-1001", "thread-1", RUN, stub())["payment"]["amount_cents"]
            == 42000
        )
    else:
        with pytest.raises(httpx.HTTPStatusError):
            main.run("CLM-1001", "thread-1", RUN, stub())
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["decision"]["payout_cents"] == 42000
    assert bool(saved["payment"]) is lost_response


def test_cli_only_selected_claim_and_unknown(client, monkeypatch, capsys):
    client.post(f"/api/runs/{RUN}/interrupt", json={"summary": "Test setup"})
    monkeypatch.setattr(main, "model", stub)
    assert cli.main(["CLM-1001"]) == 0
    assert "CLM-1001: approve, $420.00 (paid)" in capsys.readouterr().out
    assert client.get("/api/claims/CLM-1002").json()["status"] == "waiting"
    assert cli.main(["unknown"]) == 1
    assert "unknown" in capsys.readouterr().err


def test_cli_waiting_order_continues_and_reports_empty(client, monkeypatch, capsys):
    client.post(f"/api/runs/{RUN}/interrupt", json={"summary": "Test setup"})
    monkeypatch.setattr(main, "model", stub)
    with client.app.state.store.connect(write=True) as connection:
        connection.execute(
            "UPDATE claims SET status = 'in_progress' WHERE queue_position >= 3"
        )
    seen = []

    def claim_model(claim_id, attempt):
        seen.append(claim_id)
        if claim_id == "CLM-1002" and attempt == 1:
            return stubs.fails("test failure")
        return stubs.decides()

    work = [
        stubs.ask(stubs.call("work_claim", claim_id=claim_id))
        for claim_id in ("CLM-1001", "CLM-1002", "CLM-1003", "CLM-1002")
    ]
    finish = stubs.ask(stubs.call("finish_run", summary="Three claims decided."))
    models = queue.Models(
        stubs.queue_model([*work, finish, AIMessage(content="Done.")]), claim_model
    )
    monkeypatch.setattr(
        cli,
        "run_queue",
        lambda max_claims, run_id, report: queue.run_queue(
            max_claims, run_id, models, report
        ),
    )
    assert cli.main([]) == 1
    assert seen == ["CLM-1001", "CLM-1002", "CLM-1003", "CLM-1002"]
    assert "CLM-1002: failed (test failure), back in the queue" in (
        capsys.readouterr().err
    )
    assert cli.main([]) == 0
    capsys.readouterr()
    assert cli.main([]) == 0
    assert capsys.readouterr().out == "No waiting claims.\n"


def test_model_settings(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    configured = main.model()
    assert configured.model_name == "deepseek/deepseek-v4.1-flash"
    assert configured.openai_api_base == "https://openrouter.ai/api/v1"
    assert configured.reasoning_effort == "low"
    assert configured.request_timeout == 90
    assert configured.max_retries == 2
    middleware = main.claim_middleware(lambda: 0.0)
    assert not any(isinstance(item, ModelRetryMiddleware) for item in middleware)
    assert any(isinstance(item, ModelCallLimitMiddleware) for item in middleware)
    monkeypatch.setenv("MODEL_NAME", "openrouter/free")
    assert main.model().model_name == "openrouter/free"
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(main.RunError, match="OPENROUTER_API_KEY"):
        main.model()


def script(*messages):
    return StubModel(messages=iter([*messages, AIMessage(content="Done.")]))


DECISION_ARGS = {
    "outcome": "approve",
    "payout_cents": 42000,
    "reason_sentences": ["The delay is covered.", "Receipts support the amount."],
    "policy_section": 3,
}


def activity(client, claim_id="CLM-1001"):
    return client.get(f"/api/claims/{claim_id}").json()["activity"]


def test_claim_agent_searches_and_reads_what_it_needs(client):
    llm = script(
        call("get_claim"),
        call("search_documents", query="meals without receipts"),
        call("read_section", document="policy_wording", number=3),
        call("read_section", document="claims_manual", number=10),
        call("record_decision", **DECISION_ARGS),
    )
    result = main.run("CLM-1001", "thread-1", RUN, llm)
    assert result["payment"]["amount_cents"] == 42000
    first = llm.observed[0][1].text
    assert "Meals without receipts" not in first
    assert "Trip Delay" not in first
    events = [(event["event_type"], event["detail"]) for event in activity(client)]
    assert events == [
        ("started", ""),
        ("claim_read", ""),
        ("document_searched", "meals without receipts"),
        ("section_read", "Policy wording 3. Trip Delay"),
        ("section_read", "Claims manual 10. Meals without receipts"),
        ("decided", ""),
        ("paid", ""),
    ]


def test_deciding_before_reading_is_refused_then_corrected(client):
    llm = script(
        call("record_decision", **DECISION_ARGS),
        *reads(),
        call("record_decision", **DECISION_ARGS),
    )
    result = main.run("CLM-1001", "thread-1", RUN, llm)
    assert result["status"] == "decided"
    assert "Decision refused: Read the claim" in llm.observed[1][-1].text


def test_deciding_twice_saves_one_decision(client):
    llm = script(
        *reads(),
        call("record_decision", **DECISION_ARGS),
        call("record_decision", **{**DECISION_ARGS, "payout_cents": 1}),
    )
    result = main.run("CLM-1001", "thread-1", RUN, llm)
    assert result["decision"]["payout_cents"] == 42000
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["failed_attempts"] == 0
    assert [event["event_type"] for event in saved["activity"]].count("decided") == 1


def never_reads():
    while True:
        yield call("record_decision", **DECISION_ARGS)


def raises(error):
    def messages():
        raise error
        yield

    return messages()


def stops_without_deciding():
    yield from reads()
    yield AIMessage(content="I am not sure.")


@pytest.mark.parametrize(
    ("messages", "clock", "reason"),
    [
        (raises(RuntimeError("model unavailable")), None, "model unavailable"),
        (
            raises(openai.APITimeoutError(request=httpx2.Request("POST", "https://x"))),
            None,
            "timeout",
        ),
        (stops_without_deciding(), count(step=1000).__next__, "claim budget spent"),
        (never_reads(), None, "model call limit reached"),
        (
            stops_without_deciding(),
            None,
            "The agent finished without recording a decision",
        ),
    ],
)
def test_failures_release_the_claim_with_a_reason(client, messages, clock, reason):
    llm = StubModel(messages=messages)
    options = {"clock": clock} if clock else {}
    with pytest.raises(main.ClaimFailed) as failed:
        main.run("CLM-1001", "thread-1", RUN, llm, **options)
    assert failed.value.reason == reason
    assert not failed.value.left_for_handler
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "waiting"
    assert saved["decision"] is None
    assert saved["failed_attempts"] == 1
    assert saved["activity"][-1]["detail"] == reason
    if reason == "model call limit reached":
        assert len(llm.observed) == main.CLAIM_CALL_LIMIT


def test_second_failure_leaves_the_claim_for_a_handler(client):
    for attempt in ("first", "second"):
        llm = StubModel(messages=raises(RuntimeError("model unavailable")))
        with pytest.raises(main.ClaimFailed) as failed:
            main.run("CLM-1001", attempt, RUN, llm)
    assert failed.value.left_for_handler
    assert client.get("/api/claims/CLM-1001").json()["status"] == "needs_handler"
    with pytest.raises(main.ClaimRefused, match="left for a handler"):
        main.run("CLM-1001", "third", RUN, stub())


def test_interrupted_run_stops_the_claim_agent(client):
    def interrupted():
        yield call("get_claim")
        client.post(f"/api/runs/{RUN}/interrupt", json={"summary": "Stopped"})
        yield call("read_section", document="policy_wording", number=3)
        yield call("record_decision", **DECISION_ARGS)

    with pytest.raises(main.RunInterrupted):
        main.run("CLM-1001", "thread-1", RUN, StubModel(messages=interrupted()))
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 0
    assert saved["decision"] is None


def test_refused_claims_are_not_started(client):
    main.run("CLM-1001", "thread-1", RUN, stub())
    with pytest.raises(main.ClaimRefused, match="decided"):
        main.run("CLM-1001", "thread-2", RUN, stub())
    with pytest.raises(main.ClaimRefused, match="Claim not found"):
        main.run("CLM-9999", "thread-3", RUN, stub())


@pytest.mark.parametrize(
    ("status", "outcome", "payout", "paid", "line"),
    [
        ("decided", "approve", 42000, True, "CLM-1001: approve, $420.00 (paid)"),
        ("decided", "decline", 0, False, "CLM-1001: decline, $0.00 (decided)"),
        ("decided", "refer", 0, False, "CLM-1001: refer, $0.00 (decided)"),
        (
            "waiting_for_sign_off",
            "approve",
            100001,
            False,
            "CLM-1001: approve, $1,000.01 (waiting for sign-off)",
        ),
        (
            "decided",
            "approve",
            42000,
            False,
            "CLM-1001: approve, $420.00 (payment failed, decision kept)",
        ),
    ],
)
def test_report_lines(status, outcome, payout, paid, line):
    claim = {
        "claim_id": "CLM-1001",
        "status": status,
        "decision": {"outcome": outcome, "payout_cents": payout},
        "payment": {"amount_cents": payout} if paid else None,
    }
    assert main.report(claim) == line


def test_failed_payment_keeps_the_decision_and_reports_it(client, monkeypatch):
    def transport(request):
        if request.url.path.endswith("/payment"):
            return httpx.Response(503)
        return relay(client, request)

    monkeypatch.setattr(
        api,
        "backend",
        lambda: httpx.Client(
            base_url="http://testserver", transport=httpx.MockTransport(transport)
        ),
    )
    with pytest.raises(httpx.HTTPStatusError):
        main.run("CLM-1001", "thread-1", RUN, stub())
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "decided"
    assert saved["failed_attempts"] == 0
    assert main.report(saved).endswith("(payment failed, decision kept)")


def answer(monkeypatch, client, ending, respond):
    """Route the agent's requests through the app, letting `respond` alter one path."""
    seen = []

    def transport(request):
        if request.method == "POST" and request.url.path.endswith(ending):
            seen.append(request.url.path)
            return respond(request)
        return relay(client, request)

    monkeypatch.setattr(
        api,
        "backend",
        lambda: httpx.Client(
            base_url="http://testserver", transport=httpx.MockTransport(transport)
        ),
    )
    return seen


def lost(client):
    def respond(request):
        assert relay(client, request).is_success
        raise httpx.ReadError("response lost", request=request)

    return respond


def events(client, claim_id="CLM-1001"):
    activity = client.get(f"/api/claims/{claim_id}").json()["activity"]
    return [event["event_type"] for event in activity]


def test_a_lost_decision_response_keeps_one_decision_and_pays_it(client, monkeypatch):
    seen = answer(monkeypatch, client, "/decision", lost(client))
    result = main.run("CLM-1001", "t1", RUN, stub())
    assert seen == ["/api/claims/CLM-1001/decision"]
    assert result["status"] == "decided"
    assert result["payment"]["amount_cents"] == 42000
    assert events(client).count("decided") == 1
    assert events(client).count("paid") == 1


def test_a_lost_release_response_still_reports_the_failure(client, monkeypatch):
    seen = answer(monkeypatch, client, "/release", lost(client))
    llm = StubModel(messages=raises(RuntimeError("model unavailable")))
    with pytest.raises(main.ClaimFailed) as failed:
        main.run("CLM-1001", "t1", RUN, llm)
    assert seen == ["/api/claims/CLM-1001/release"]
    assert failed.value.reason == "model unavailable"
    assert not failed.value.left_for_handler
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 1


def test_a_stale_worker_never_reports_or_pays_another_decision(client):
    other = {"thread_id": "other"}
    path = "/api/claims/CLM-1001"

    def stale():
        yield call("get_claim")
        client.post(f"/api/runs/{RUN}/interrupt", json={"summary": "Recovered"})
        client.post(
            "/api/runs", json={"run_id": "run-2", "max_claims": 1, "claim_id": None}
        )
        client.post(f"{path}/start", json={**other, "run_id": "run-2"})
        client.post(f"{path}/read", json=other)
        section = {**other, "document": "policy_wording", "number": 3}
        client.post(f"{path}/sections", json=section)
        decision = {
            **other,
            "outcome": "approve",
            "payout_cents": 42000,
            "reason_sentences": ["Covered.", "Documented."],
            "policy_section": 3,
        }
        assert client.post(f"{path}/decision", json=decision).is_success
        raise RuntimeError("model unavailable")

    with pytest.raises(main.RunInterrupted):
        main.run("CLM-1001", "t1", RUN, StubModel(messages=stale()))
    saved = client.get(path).json()
    assert saved["payment"] is None
    assert saved["failed_attempts"] == 0
    assert [
        event["thread_id"]
        for event in saved["activity"]
        if event["event_type"] == "decided"
    ] == ["other"]


def stop_fixture_run(client):
    client.post(f"/api/runs/{RUN}/interrupt", json={"summary": "Test setup"})


def test_cli_one_claim_with_no_key_leaves_the_claim_waiting(
    client, monkeypatch, capsys
):
    stop_fixture_run(client)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert cli.main(["CLM-1001"]) == 1
    assert "OPENROUTER_API_KEY" in capsys.readouterr().err
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 0
    assert client.get("/api/runs/current").json()["status"] == "interrupted"


def test_cli_one_claim_reports_a_failed_payment(client, monkeypatch, capsys):
    stop_fixture_run(client)
    monkeypatch.setattr(main, "model", stub)
    answer(monkeypatch, client, "/payment", lambda request: httpx.Response(503))
    assert cli.main(["CLM-1001"]) == 1
    captured = capsys.readouterr()
    assert "CLM-1001: approve, $420.00 (payment failed, decision kept)" in captured.err
    assert client.get("/api/runs/current").json()["status"] == "finished"
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["decision"]["payout_cents"] == 42000
    assert saved["payment"] is None


def test_cli_one_claim_stopped_by_its_run_ending(client, monkeypatch, capsys):
    stop_fixture_run(client)

    def interrupted():
        yield call("get_claim")
        current = client.get("/api/runs/current").json()["run_id"]
        client.post(f"/api/runs/{current}/interrupt", json={"summary": "Stopped"})
        yield AIMessage(content="Stopping.")

    monkeypatch.setattr(main, "model", lambda: StubModel(messages=interrupted()))
    assert cli.main(["CLM-1001"]) == 1
    assert "CLM-1001: stopped, " in capsys.readouterr().err
    saved = client.get("/api/claims/CLM-1001").json()
    assert saved["status"] == "waiting"
    assert saved["failed_attempts"] == 0


def test_cli_refuses_a_cap_for_one_claim(client, capsys):
    with pytest.raises(SystemExit) as exited:
        cli.main(["CLM-1001", "--max", "2"])
    assert exited.value.code == 2
    assert "--max" in capsys.readouterr().err


def test_cli_a_lost_finish_response_still_reports_the_finished_run(
    client, monkeypatch, capsys
):
    stop_fixture_run(client)
    monkeypatch.setattr(main, "model", stub)
    answer(monkeypatch, client, "/finish", lost(client))
    assert cli.main(["CLM-1001"]) == 0
    assert "Run finished" in capsys.readouterr().out


def test_cli_a_lost_open_response_leaves_no_run_running(client, monkeypatch, capsys):
    stop_fixture_run(client)
    answer(monkeypatch, client, "/api/runs", lost(client))
    assert cli.main(["CLM-1001"]) == 1
    assert "Could not reach the backend" in capsys.readouterr().err
    assert client.get("/api/runs/current").json()["status"] == "interrupted"
