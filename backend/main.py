"""The UnderCover backend."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from backend import runs, workflow
from backend.instructions import CLAIM, QUEUE
from backend.schemas import (
    ClaimDetail,
    ClaimState,
    ClaimSummary,
    DecisionInput,
    DecisionResult,
    Handler,
    Instructions,
    Payment,
    PaymentInput,
    ReleaseInput,
    Run,
    RunInput,
    SearchInput,
    SearchResult,
    SectionInput,
    SectionList,
    SectionText,
    SignOffInput,
    SignOffResult,
    StartInput,
    SummaryInput,
    ThreadInput,
    TodosInput,
)
from backend.store import ROOT, MissingRecord, Store


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Prepare the SQLite database for API requests."""
    path = Path(os.getenv("UNDERCOVER_DB") or ROOT / "undercover.sqlite3")
    store = Store(path)
    store.initialize()
    application.state.store = store
    yield


app = FastAPI(title="UnderCover", lifespan=lifespan)


@app.exception_handler(MissingRecord)
async def missing_record(_request: Request, error: MissingRecord) -> JSONResponse:
    """Report an unknown record."""
    return JSONResponse({"detail": str(error)}, status_code=404)


def get_store(request: Request) -> Store:
    """Access the initialized store."""
    return request.app.state.store


Database = Annotated[Store, Depends(get_store)]


@app.get("/api/health", operation_id="health")
def health() -> dict[str, str]:
    """Check that the backend is running."""
    return {"status": "ok"}


@app.get("/api/claims", operation_id="list_claims")
def list_claims(store: Database) -> list[ClaimSummary]:
    """List the claims in queue order."""
    return store.list_claims()


@app.get("/api/claims/{claim_id}", operation_id="get_claim")
def get_claim(claim_id: str, store: Database) -> ClaimDetail:
    """Read a claim and its supporting records."""
    return store.get_claim(claim_id)


@app.get("/api/documents/{document}/sections", operation_id="list_document_sections")
def list_document_sections(document: str, store: Database) -> SectionList:
    """List the numbered sections of the policy wording or the claims manual."""
    source = store.documents.get(document)
    if source is None:
        raise MissingRecord("Document not found")
    return source.listing()


@app.exception_handler(workflow.WorkflowConflict)
async def conflict(_request: Request, error: workflow.WorkflowConflict) -> JSONResponse:
    """Report an action blocked by the current state."""
    return JSONResponse({"detail": str(error)}, status_code=409)


@app.exception_handler(workflow.InvalidDecision)
async def invalid_decision(
    _request: Request, error: workflow.InvalidDecision
) -> JSONResponse:
    """Report an invalid policy citation."""
    return JSONResponse({"detail": str(error)}, status_code=422)


@app.post("/api/claims/{claim_id}/start", operation_id="start_claim")
def start_claim(claim_id: str, body: StartInput, store: Database) -> ClaimState:
    """Assign a waiting claim to an agent thread of a running run."""
    return workflow.start(store, claim_id, body.run_id, body.thread_id)


@app.post("/api/claims/{claim_id}/release", operation_id="release_claim")
def release_claim(claim_id: str, body: ReleaseInput, store: Database) -> ClaimState:
    """Return a failed claim to the queue, or leave it for a handler."""
    return workflow.release(store, claim_id, body.thread_id, body.reason)


@app.post("/api/claims/{claim_id}/decision", operation_id="record_decision")
def record_decision(
    claim_id: str, body: DecisionInput, store: Database
) -> DecisionResult:
    """Record an agent decision against the policy wording."""
    return workflow.decide(store, claim_id, body)


@app.get("/api/handlers", operation_id="list_handlers")
def list_handlers(store: Database) -> list[Handler]:
    """List claims handlers and their sign-off eligibility."""
    return workflow.handlers(store)


@app.post("/api/claims/{claim_id}/sign-off", operation_id="sign_off_claim")
def sign_off_claim(claim_id: str, body: SignOffInput, store: Database) -> SignOffResult:
    """Sign off on an approved payout above the limit."""
    return workflow.sign_off(store, claim_id, body.handler_id)


@app.post("/api/claims/{claim_id}/payment", operation_id="pay_claim")
def pay_claim(claim_id: str, body: PaymentInput, store: Database) -> Payment:
    """Simulate a payment for the approved amount."""
    return workflow.pay(store, claim_id, body.amount_cents)


@app.get("/api/agent-instructions", operation_id="get_agent_instructions")
def get_agent_instructions() -> Instructions:
    """Read the instructions for running the queue and for working a claim."""
    return Instructions(queue=QUEUE, claim=CLAIM)


@app.post("/api/claims/{claim_id}/read", operation_id="read_claim")
def read_claim(claim_id: str, body: ThreadInput, store: Database) -> ClaimDetail:
    """Read a claim for the agent thread that holds it."""
    return workflow.read_claim(store, claim_id, body.thread_id)


@app.post("/api/claims/{claim_id}/search", operation_id="search_documents")
def search_documents(
    claim_id: str, body: SearchInput, store: Database
) -> list[SearchResult]:
    """Search the policy wording and the claims manual while working a claim."""
    return workflow.search_documents(store, claim_id, body.thread_id, body.query)


@app.post("/api/claims/{claim_id}/sections", operation_id="read_section")
def read_section(claim_id: str, body: SectionInput, store: Database) -> SectionText:
    """Read one section of a document while working a claim."""
    return workflow.read_section(
        store, claim_id, body.thread_id, body.document, body.number
    )


@app.post("/api/runs", operation_id="start_run", status_code=201)
def start_run(body: RunInput, store: Database) -> Run:
    """Open a run of the agent, capped at a number of claims."""
    return runs.start_run(store, body)


@app.get("/api/runs/current", operation_id="get_current_run")
def get_current_run(store: Database) -> Run:
    """Read the latest run with its to-do list."""
    return runs.current_run(store)


@app.get("/api/runs/{run_id}", operation_id="get_run")
def get_run(run_id: str, store: Database) -> Run:
    """Read a run with its to-do list, claims and missed claims."""
    return runs.get_run(store, run_id)


@app.put("/api/runs/{run_id}/todos", operation_id="write_run_todos")
def write_run_todos(run_id: str, body: TodosInput, store: Database) -> Run:
    """Replace the to-do list of a running run."""
    return runs.write_todos(store, run_id, body.todos)


@app.post("/api/runs/{run_id}/finish", operation_id="finish_run")
def finish_run(run_id: str, body: SummaryInput, store: Database) -> Run:
    """Finish a run once every claim within its cap is dealt with."""
    return runs.finish_run(store, run_id, body.summary)


@app.post("/api/runs/{run_id}/interrupt", operation_id="interrupt_run")
def interrupt_run(run_id: str, body: SummaryInput, store: Database) -> Run:
    """Stop a run that cannot finish and release its claims."""
    return runs.interrupt_run(store, run_id, body.summary)
