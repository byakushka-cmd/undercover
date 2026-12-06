# Status

The UnderCover claims pilot is implemented. A fresh SQLite database starts with 25 waiting claims. The dashboard shows claim evidence, decisions and citations, agent activity, and read-only instructions.

## Run locally

Use Python 3.12, uv, and Node 26. From the repo root, install dependencies and start the app.

```sh
uv sync
npm install
npm run dev
```

Open the dashboard at `http://localhost:5173`. The FastAPI operations are documented at `http://127.0.0.1:8000/docs`. SQLite defaults to `undercover.sqlite3` in the repo root. Set the `UNDERCOVER_DB` environment variable before starting the backend to use a different file.

## Harness build in progress

The harness from `docs/PLAN_HARNESS.md` is being built on `chana_Blinder/day_5`. Phase 1 is done: the backend records runs of the agent with a cap, a time budget and a to-do list, recovers a run that went silent, counts failed attempts and leaves a claim that fails twice for a handler (status `needs_handler`).

- `uv run -m backend.reseed` rebuilds the database from `data/`. It refuses while a run is still running. A database from the pilot is refused at startup until it is reseeded.
- Phase 2 is done: the policy wording and the claims manual are served by section (`GET /api/documents/{document}/sections`). The agent reads a claim, searches and reads sections only through recorded operations on the claim it holds, and a decision needs the claim and the cited wording section read by the same thread. The instructions page shows the instructions for running the queue and for working a claim.
- Phase 3 is done: the claim agent `run(claim_id, thread_id, run_id)` starts from the claim ID alone and uses five tools: `get_claim`, `list_sections`, `search_documents`, `read_section` and `record_decision`. It runs on `deepseek/deepseek-v4.1-flash` with low reasoning effort by default, with a 90-second timeout, 2 retries, a 5-minute budget for each attempt and a limit of 20 model calls. A failed attempt releases the claim with its reason.
- Phase 4 is done: `uv run -m agent` runs the queue agent, which plans a to-do list, hands each claim to a fresh claim agent, retries failures and finishes with a summary; `--max N` caps the run; `uv run -m agent CLM-1001` works only that claim, at most twice. Ctrl-C interrupts the run and returns its claim to the queue.
- Phase 5 is done: the queue page shows the current run, its to-do list, its summary and its counts, updated each second. "Left for a handler" is a status in the queue. The claim page shows each read and failure with its detail.

## Run the UnderCover Agent

Set `OPENROUTER_API_KEY` in the repo root's `.env`. The default is `openai/gpt-6-luna` with low reasoning effort. Set `MODEL_NAME` in `.env` to use another model, such as `openrouter/free`.

Run these commands from a second terminal while the app is up.

- `uv run -m agent CLM-1001` works one claim.
- `uv run -m agent` works all waiting claims in queue order.

The queue reports Approved, Declined or Referred after a decision is complete. An approval over $1,000 appears as Waiting for sign-off. Open the claim, choose an eligible handler, and select **Sign off and pay**. If payment fails after sign-off, the saved approval and sign-off stay visible and **Retry simulated payment** is available. All payments are simulated and recorded in SQLite.

## Verify

- `npm run check` runs Python and TypeScript checks and the Playwright suite.
- `npm run e2e` verifies the browser flow against isolated, temporary SQLite databases. Agent runs in tests use a scripted model.
- For a browser walkthrough through an MCP client, use `npx -y @playwright/mcp@latest --headless` as the Playwright MCP server command.

The pilot verification passed on macOS with 34 Python tests, 15 Vitest tests and 5 Playwright tests. Coverage was 97.71% for Python and 96.72% for TypeScript statements. The Playwright MCP walkthrough also verified live activity, completed outcomes, and sign-off with payment recovery.
