import type { Activity, EventType, Outcome, Status } from "./api";

export const statusLabels = {
  waiting: "Waiting",
  in_progress: "In progress",
  waiting_for_sign_off: "Waiting for sign-off",
  decided: "Decided",
} satisfies Record<Status, string>;

export const outcomeLabels = {
  approve: "Approved",
  decline: "Declined",
  refer: "Referred",
} satisfies Record<Outcome, string>;

export const eventLabels = {
  started: "Started working the claim",
  claim_read: "Read claim, policy and customer history",
  document_searched: "Searched the documents for",
  section_read: "Read",
  decided: "Recorded the decision",
  failed: "Attempt failed",
  interrupted: "Run interrupted; returned to the queue",
  left_for_handler: "Left for a handler after two failed attempts",
  signed_off: "Handler signed off",
  paid: "Recorded simulated payment",
} satisfies Record<EventType, string>;

export function eventText(event: Activity) {
  const label = eventLabels[event.event_type];
  if (!event.detail) return label;
  if (event.event_type === "document_searched")
    return `${label} “${event.detail}”`;
  if (event.event_type === "section_read") return `${label} ${event.detail}`;
  return `${label}: ${event.detail}`;
}

const dollars = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
});
const date = new Intl.DateTimeFormat("en-US", {
  dateStyle: "medium",
  timeZone: "UTC",
});
const timestamp = new Intl.DateTimeFormat("en-US", {
  dateStyle: "medium",
  timeStyle: "short",
  timeZone: "UTC",
});

export const money = (cents: number) => dollars.format(cents / 100);
export const displayDate = (value: string) => date.format(new Date(value));
export const displayTime = (value: string) =>
  `${timestamp.format(new Date(value))} UTC`;

export function readable(value: string) {
  return value
    .replaceAll("_", " ")
    .replace(/^./, (letter) => letter.toUpperCase());
}
