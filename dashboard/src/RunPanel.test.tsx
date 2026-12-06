import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ClaimDetail, Run } from "./api";
import { App } from "./App";
import { claim, go, serve, waiting } from "./fixtures";

afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
});

const run: Run = {
  run_id: "run-1",
  claim_id: null,
  max_claims: 5,
  status: "running",
  summary: null,
  counts: {
    worked: 3,
    decided: 1,
    waiting_for_sign_off: 0,
    approved_unpaid: 0,
    left_for_handler: 1,
    not_reached: [],
    unused_slots: 0,
  },
  budget_spent: false,
  started_at: "2026-12-06T10:00:00Z",
  finished_at: null,
  todos: [
    { claim_id: "CLM-1001", content: "Work CLM-1001", status: "completed" },
    { claim_id: "CLM-1002", content: "Work CLM-1002", status: "in_progress" },
    { claim_id: "CLM-1003", content: "Work CLM-1003", status: "pending" },
    {
      claim_id: "CLM-1004",
      content: "Work CLM-1004",
      status: "left_for_handler",
    },
  ],
  claim_ids: ["CLM-1001", "CLM-1002", "CLM-1004"],
  missed: [],
};

it("shows no run yet", async () => {
  serve(() => Response.json([]));
  render(<App />);
  expect(
    await screen.findByRole("heading", { name: "No runs yet" }),
  ).toBeTruthy();
});

it("shows the running run's to-do list with each status", async () => {
  serve(
    () => Response.json([{ ...waiting, status: "needs_handler" }]),
    () => Response.json(run),
  );
  render(<App />);
  const list = await screen.findByRole("list", { name: "To-do list" });
  const items = within(list).getAllByRole("listitem");
  expect(items.map((item) => item.textContent)).toEqual([
    "DoneWork CLM-1001",
    "In progressWork CLM-1002",
    "To doWork CLM-1003",
    "Left for a handlerWork CLM-1004",
  ]);
  expect(screen.getByText("Running")).toBeTruthy();
  expect(screen.getByText(/Up to 5 claims · 3 taken/)).toBeTruthy();
  const row = screen.getByRole("row", { name: /CLM-1001/ });
  expect(within(row).getByText("Left for a handler")).toBeTruthy();
});

it("shows a finished run's summary and counts", async () => {
  const finished: Run = {
    ...run,
    status: "finished",
    summary: "Five claims decided. CLM-1004 needs a handler.",
    counts: {
      worked: 5,
      decided: 3,
      waiting_for_sign_off: 1,
      approved_unpaid: 0,
      left_for_handler: 1,
      not_reached: [],
      unused_slots: 0,
    },
  };
  serve(
    () => Response.json([]),
    () => Response.json(finished),
  );
  render(<App />);
  expect(
    await screen.findByText("Five claims decided. CLM-1004 needs a handler."),
  ).toBeTruthy();
  expect(screen.getByText("Finished")).toBeTruthy();
  const counts = screen.getByLabelText("Run counts");
  expect(counts.textContent).toContain("Worked5");
  expect(counts.textContent).toContain("Waiting for sign-off1");
});

it("shows an interrupted run with the claims it did not reach", async () => {
  const interrupted: Run = {
    ...run,
    claim_id: "CLM-1001",
    max_claims: 1,
    status: "interrupted",
    todos: [],
    summary: "The agent stopped before finishing the run: run budget spent.",
    counts: {
      worked: 0,
      decided: 0,
      waiting_for_sign_off: 0,
      approved_unpaid: 0,
      left_for_handler: 0,
      not_reached: ["CLM-1001"],
      unused_slots: 0,
    },
  };
  serve(
    () => Response.json([]),
    () => Response.json(interrupted),
  );
  render(<App />);
  expect(await screen.findByText("Interrupted")).toBeTruthy();
  expect(screen.getByText("Not reached: CLM-1001")).toBeTruthy();
  expect(screen.getByText(/Only CLM-1001/)).toBeTruthy();
  expect(screen.getByText("No to-do items yet.")).toBeTruthy();
});

it("shows a run that fails to load", async () => {
  serve(
    () => Response.json([]),
    () => new Response(null, { status: 500 }),
  );
  render(<App />);
  expect((await screen.findByRole("alert")).textContent).toContain(
    "Could not load the current run.",
  );
});

it("shows each read and failure with its detail", async () => {
  const event = {
    run_id: "run-1",
    thread_id: "t1",
    document: null,
    section: null,
  };
  const detailed: ClaimDetail = {
    ...claim,
    status: "needs_handler",
    activity: [
      {
        ...event,
        event_id: 1,
        event_type: "document_searched",
        detail: "wild animal",
        occurred_at: "2026-06-24T11:29:00Z",
      },
      {
        ...event,
        event_id: 2,
        event_type: "section_read",
        detail: "Claims manual 9. Repeat claims",
        document: "claims_manual",
        section: 9,
        occurred_at: "2026-06-24T11:29:10Z",
      },
      {
        ...event,
        event_id: 3,
        event_type: "failed",
        detail: "timeout",
        occurred_at: "2026-06-24T11:29:20Z",
      },
      {
        ...event,
        event_id: 4,
        event_type: "left_for_handler",
        detail: "",
        occurred_at: "2026-06-24T11:29:30Z",
      },
    ],
  };
  go("#/claims/CLM-1001");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(detailed)));
  render(<App />);
  expect(
    await screen.findByText("Searched the documents for “wild animal”"),
  ).toBeTruthy();
  expect(screen.getByText("Read Claims manual 9. Repeat claims")).toBeTruthy();
  expect(screen.getByText("Attempt failed: timeout")).toBeTruthy();
  expect(
    screen.getByText("Left for a handler after two failed attempts"),
  ).toBeTruthy();
  expect(screen.getAllByText("Left for a handler").length).toBeGreaterThan(0);
});

it("keeps the counts for the end of the run and names unused slots", async () => {
  const stopped: Run = {
    ...run,
    status: "interrupted",
    summary: "The agent stopped before finishing the run: run budget spent.",
    counts: { ...run.counts, not_reached: ["CLM-1002"], unused_slots: 2 },
  };
  const responses = [run, stopped];
  serve(
    () => Response.json([]),
    () => Response.json(responses.shift() ?? stopped),
  );
  render(<App />);
  expect(await screen.findByText("Running")).toBeTruthy();
  expect(screen.queryByLabelText("Run counts")).toBeNull();
  expect(
    await screen.findByText("Interrupted", {}, { timeout: 3000 }),
  ).toBeTruthy();
  expect(screen.getByLabelText("Run counts").textContent).toContain("Worked3");
  expect(screen.getByText("Not reached: CLM-1002")).toBeTruthy();
  expect(screen.getByText("2 slots in the cap were not used.")).toBeTruthy();
});

it("labels the run panel while it loads", () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(() => new Promise<Response>(() => undefined)),
  );
  render(<App />);
  expect(screen.getByRole("region", { name: "Current run" })).toBeTruthy();
});
