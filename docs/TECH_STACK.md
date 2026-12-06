# Tech stack

- `backend/`: FastAPI and SQLite. Every API operation has an `operation_id`, a one-line docstring and no optional inputs. Paying a claim is a separate operation that takes the amount.
- `agent/`: LangChain's `create_agent` on OpenRouter, as two agents. The queue agent (`agent/queue.py`) plans a run as a to-do list and hands each claim to a fresh claim agent. The claim agent's entry point (`agent/main.py`) takes a claim id, a thread id and a run id. Both reach claims, documents and their instructions only through the backend's API. They use `deepseek/deepseek-v4.1-flash` with low reasoning effort by default, or the model in the environment variable `MODEL_NAME` if set, such as `openrouter/free`.
- Limits: each model call has a 90-second timeout and 2 retries. A claim attempt has 5 minutes and 20 model calls; a claim that fails twice is left for a handler. A run has a cap on claims, a budget of 10 minutes plus 20 per claim, and a queue-agent limit of 6 model calls per claim plus 10, enough for two attempts at each claim. The queue agent stops at its next model call once the run ends, or once its budget is spent while claims are still missed. The backend enforces the cap, the budget, ownership and the finish checks; one run goes at a time, and a run silent for 15 minutes is interrupted.
- `dashboard/`: React, Vite and TypeScript.
- `e2e/`: Playwright tests.
- `data/`: the business data the backend starts from. The agent never sees `data/evals/`, which holds the answer key.

Python 3.12 with uv, all in the root `pyproject.toml`. Node 26. The OpenRouter key is `OPENROUTER_API_KEY` in `.env`.
