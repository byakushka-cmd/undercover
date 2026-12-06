import { fireEvent } from "@testing-library/react";
import { vi } from "vitest";
import type { ClaimDetail, ClaimSummary } from "./api";

export const id = "CLM-1001";
export const waiting: ClaimSummary = {
  claim_id: id,
  summary: "Flight canceled",
  amount_claimed_cents: 42000,
  status: "waiting",
  outcome: null,
  failed_attempts: 0,
  run_id: null,
};

export function serve(claims: () => Response, run?: () => Response) {
  vi.stubGlobal(
    "fetch",
    vi.fn((path: string) =>
      Promise.resolve(
        path === "/api/runs/current"
          ? (run?.() ??
              Response.json({ detail: "No runs yet" }, { status: 404 }))
          : claims(),
      ),
    ),
  );
}

export const claim = {
  ...waiting,
  claim_type: "trip_delay",
  incident_date: "2026-06-18",
  submitted_on: "2026-06-24",
  incident_location: "Rome, Italy",
  story: "Our flight from Rome was canceled.",
  items: [{ description: "Hotel", category: "hotel", amount_cents: 42000 }],
  documents: [
    { name: "Carrier notice", type: "notice", content: "Departure canceled." },
  ],
  customer: {
    customer_id: "CUS-3001",
    name: "Maya Patel",
    email: "maya@example.test",
    phone: "555-0123",
    date_of_birth: "1990-01-01",
    customer_since: "2020-01-01",
    address: { street: "1 Main St", city: "Austin", state: "TX", zip: "78701" },
    previous_claims: [
      {
        claim_id: "CLM-001",
        claim_type: "baggage_delay",
        filed_on: "2025-05-22",
        incident_date: "2025-05-21",
        outcome: "approved",
        summary: "Baggage arrived a day late",
        amount_paid_cents: 4500,
      },
    ],
  },
  policy: {
    policy_id: "POL-2001",
    purchased_on: "2026-06-01",
    status: "active",
    sold_through: "Website",
    travelers: ["Maya Patel"],
    trip: {
      destination: "Rome, Italy",
      departs_on: "2026-06-10",
      returns_on: "2026-06-18",
      trip_cost_cents: 115000,
    },
  },
  plan: { name: "UnderCover Premium" },
  add_ons: [],
  decision: {
    outcome: "approve",
    payout_cents: 42000,
    reason: "The carrier confirmed the delay. Hotel costs are eligible.",
    policy_section: 3,
    policy_title: "Trip Delay",
    policy_wording_version: "2026.1",
    decided_at: "2026-06-24T11:30:00Z",
  },
  sign_off: null,
  payment: { amount_cents: 42000, paid_at: "2026-06-24T11:31:00Z" },
  activity: [
    {
      event_id: 1,
      run_id: "run-1",
      thread_id: "run",
      event_type: "claim_read",
      detail: "",
      document: null,
      section: null,
      occurred_at: "2026-06-24T11:29:00Z",
    },
  ],
} satisfies ClaimDetail;

export function go(route: string) {
  window.history.replaceState(null, "", route);
  fireEvent(window, new Event("hashchange"));
}
