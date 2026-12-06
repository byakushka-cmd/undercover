# Status

The UnderCover claims pilot and the agent's harness are implemented. A fresh SQLite database starts with 25 waiting claims. The dashboard shows claim evidence, decisions and citations, agent activity, and read-only instructions.

## Run locally

Use Python 3.12, uv, and Node 26. From the repo root, install dependencies and start the app.

```sh
uv sync
npm install
npm run dev
```

Open the dashboard at `http://localhost:5173`. The FastAPI operations are documented at `http://127.0.0.1:8000/docs`. SQLite defaults to `undercover.sqlite3` in the repo root. Set the `UNDERCOVER_DB` environment variable before starting the backend to use a different file.

## The harness

The harness from `docs/PLAN_HARNESS.md` is built on `chana_Blinder/day_5`.

- **Runs:** every agent run is recorded with its cap, time budget, to-do list, summary and counts. One run goes at a time; a run silent for 15 minutes is interrupted. A claim that fails twice is left for a handler (status `needs_handler`).
- **Claim history:** a customer's history lists their earlier claims from the data and any of their claims in the queue filed before this one, as open, approved, declined or referred.
- **Documents:** the policy wording and the claims manual are served by section. The agent reads a claim, searches and reads sections only through recorded operations on the claim it holds, and a decision needs the claim and the cited wording section read by the same thread.
- **Dashboard:** the queue page shows the current run, its to-do list, summary and counts, updated each second. The claim page shows each read and failure with its detail. The instructions page shows the instructions for running the queue and for working a claim.

### Reseed

`uv run -m backend.reseed` rebuilds the database from `data/` in one transaction. It refuses while a run is still running, including one being opened at the same moment; a run silent for 15 minutes is interrupted first. Restarting the backend keeps the data. A database from the pilot is refused at startup until it is reseeded.

## Run the UnderCover Agent

Set `OPENROUTER_API_KEY` in the repo root's `.env`. The default is `deepseek/deepseek-v4.1-flash` with low reasoning effort. Set `MODEL_NAME` in `.env` to use another model, such as `openrouter/free`.

Run these commands from a second terminal while the app is up.

- `uv run -m agent` runs the queue agent over every waiting claim: it plans a to-do list, hands each claim to a fresh claim agent, retries failures and finishes with a summary.
- `uv run -m agent --max 5` caps the run at five claims.
- `uv run -m agent CLM-1001` works only that claim, at most twice. It never touches another claim, even when that one is refused. `--max` can't be combined with a claim ID.

Ctrl-C interrupts the run and returns its claim to the queue. A missing or rejected `OPENROUTER_API_KEY` stops the run without counting a failure against the claim. A failed payment is reported as `payment failed, decision kept`. The command exits with 1 when a claim failed, was left for a handler, was approved but unpaid, or the run did not finish. A run that stops early is interrupted with a summary naming the claims not reached and the slots unused. A queue run finishes only when each of its claims is ticked off on its to-do list. The implicit cap of `uv run -m agent` counts claims freed from a stale run.

The queue reports Approved, Declined or Referred after a decision is complete. An approval over $1,000 appears as Waiting for sign-off. Open the claim, choose an eligible handler, and select **Sign off and pay**. If payment fails after sign-off, the saved approval and sign-off stay visible and **Retry simulated payment** is available. All payments are simulated and recorded in SQLite.

## Verify

- `npm run check` runs Python and TypeScript checks and the Playwright suite.
- `npm run e2e` verifies the browser flow against isolated, temporary SQLite databases. Agent runs in tests use a scripted model.
- For a browser walkthrough through an MCP client, use `npx -y @playwright/mcp@latest --headless` as the Playwright MCP server command.

The pilot verification passed on macOS with 34 Python tests, 15 Vitest tests and 5 Playwright tests. Coverage was 97.71% for Python and 96.72% for TypeScript statements. The Playwright MCP walkthrough also verified live activity, completed outcomes, and sign-off with payment recovery.

The harness verification passed on macOS with 100 Python tests, 21 Vitest tests and 6 Playwright tests. Coverage was 98% for Python and 97.45% for TypeScript statements. A live run, `uv run -m agent --max 5` on the default model after a reseed, decided five claims with no help: four paid and one waiting for sign-off, with the cited wording section read for each. The Playwright MCP walkthrough watched its to-do list tick off.

The integrity fixes after the code-quality audits passed with 127 Python tests, 23 Vitest tests and 6 Playwright tests. Coverage was 98% for Python and 98.08% for TypeScript statements. A live run after them, `uv run -m agent --max 5` on the default model after a reseed, finished in about 90 seconds with exit 0: four claims paid and one waiting for sign-off, no failures, each claim ticked off on the to-do list and each cited wording section read.
