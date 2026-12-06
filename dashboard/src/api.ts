export type Status =
  | "waiting"
  | "in_progress"
  | "waiting_for_sign_off"
  | "decided"
  | "needs_handler";
export type Outcome = "approve" | "decline" | "refer";

export interface ClaimSummary {
  claim_id: string;
  summary: string;
  amount_claimed_cents: number;
  status: Status;
  outcome: Outcome | null;
  failed_attempts: number;
  run_id: string | null;
}

export type TodoStatus =
  "pending" | "in_progress" | "completed" | "left_for_handler";
export type RunStatus = "running" | "finished" | "interrupted";

export interface Todo {
  claim_id: string | null;
  content: string;
  status: TodoStatus;
}

export interface RunCounts {
  worked: number;
  decided: number;
  waiting_for_sign_off: number;
  approved_unpaid: number;
  left_for_handler: number;
  not_reached: string[];
  unused_slots: number;
}

export interface Run {
  run_id: string;
  claim_id: string | null;
  max_claims: number;
  status: RunStatus;
  summary: string | null;
  counts: RunCounts;
  budget_spent: boolean;
  started_at: string;
  finished_at: string | null;
  todos: Todo[];
  claim_ids: string[];
  missed: string[];
}

export interface Decision {
  outcome: Outcome;
  payout_cents: number;
  reason: string;
  policy_section: number;
  policy_title: string;
  policy_wording_version: string;
  decided_at: string;
}

export interface SignOff {
  handler_id: string;
  handler_name: string;
  signed_at: string;
}

export interface Payment {
  amount_cents: number;
  paid_at: string;
}

export interface Handler {
  handler_id: string;
  name: string;
  can_approve_over_limit: boolean;
}

export type EventType =
  | "started"
  | "claim_read"
  | "document_searched"
  | "section_read"
  | "decided"
  | "failed"
  | "interrupted"
  | "left_for_handler"
  | "signed_off"
  | "paid";

export interface Activity {
  event_id: number;
  run_id: string | null;
  thread_id: string | null;
  event_type: EventType;
  detail: string;
  document: string | null;
  section: number | null;
  occurred_at: string;
}

export interface Instructions {
  queue: string;
  claim: string;
}

interface ClaimItem {
  description: string;
  category: string;
  amount_cents: number;
}

interface ClaimDocument {
  name: string;
  type: string;
  content: string;
}

interface Policy {
  policy_id: string;
  purchased_on: string;
  status: string;
  sold_through: string;
  travelers: string[];
  trip: {
    destination: string;
    departs_on: string;
    returns_on: string;
    trip_cost_cents: number;
  };
}

interface PriorClaim {
  claim_id: string;
  claim_type: string;
  filed_on: string;
  incident_date: string;
  outcome: string;
  summary: string;
  amount_paid_cents: number;
}

interface Customer {
  customer_id: string;
  name: string;
  email: string;
  phone: string;
  date_of_birth: string;
  customer_since: string;
  address: { street: string; city: string; state: string; zip: string };
  previous_claims: PriorClaim[];
}

export interface ClaimDetail extends ClaimSummary {
  claim_type: string;
  submitted_on: string;
  incident_date: string;
  incident_location: string;
  story: string;
  items: ClaimItem[];
  documents: ClaimDocument[];
  customer: Customer;
  policy: Policy;
  plan: { name: string };
  add_ons: { add_on: string; name: string; effect: string }[];
  decision: Decision | null;
  sign_off: SignOff | null;
  payment: Payment | null;
  activity: Activity[];
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

async function request<T>(path: string, options: RequestInit): Promise<T> {
  const response = await fetch(path, options);
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    const detail =
      body &&
      typeof body === "object" &&
      "detail" in body &&
      typeof body.detail === "string"
        ? body.detail
        : `The backend returned ${String(response.status)}.`;
    throw new ApiError(detail, response.status);
  }
  return (await response.json()) as T;
}

export function loadQueue(signal: AbortSignal): Promise<ClaimSummary[]> {
  return request("/api/claims", { signal });
}

export async function loadCurrentRun(signal: AbortSignal): Promise<Run | null> {
  try {
    return await request<Run>("/api/runs/current", { signal });
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

export function loadClaim(
  id: string,
  signal: AbortSignal,
): Promise<ClaimDetail> {
  return request(`/api/claims/${encodeURIComponent(id)}`, { signal });
}

export function loadInstructions(signal: AbortSignal): Promise<Instructions> {
  return request("/api/agent-instructions", { signal });
}

export function loadHandlers(signal: AbortSignal): Promise<Handler[]> {
  return request("/api/handlers", { signal });
}

function submit<T>(
  id: string,
  operation: string,
  body: Record<string, string | number>,
) {
  return request<T>(`/api/claims/${encodeURIComponent(id)}/${operation}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function signOff(id: string, handlerId: string) {
  return submit<{ sign_off: SignOff }>(id, "sign-off", {
    handler_id: handlerId,
  });
}

export function pay(id: string, amountCents: number) {
  return submit<Payment>(id, "payment", { amount_cents: amountCents });
}
