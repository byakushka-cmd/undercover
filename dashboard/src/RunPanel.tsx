import { loadCurrentRun } from "./api";
import type { Run } from "./api";
import {
  displayTime,
  runClasses,
  runLabels,
  todoClasses,
  todoLabels,
} from "./display";
import { useResource } from "./useResource";

function Counts({ run }: Readonly<{ run: Run }>) {
  if (run.status === "running") return null;
  const { counts } = run;
  const rows = [
    ["Worked", counts.worked],
    ["Decided", counts.decided],
    ["Waiting for sign-off", counts.waiting_for_sign_off],
    ["Approved but unpaid", counts.approved_unpaid],
    ["Left for a handler", counts.left_for_handler],
  ] as const;
  return (
    <>
      <dl className="facts" aria-label="Run counts">
        {rows.map(([label, value]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd className="identifier">{value}</dd>
          </div>
        ))}
      </dl>
      {counts.not_reached.length > 0 && (
        <p>Not reached: {counts.not_reached.join(", ")}</p>
      )}
      {counts.unused_slots > 0 && (
        <p>
          {counts.unused_slots === 1
            ? "1 slot in the cap was not used."
            : `${String(counts.unused_slots)} slots in the cap were not used.`}
        </p>
      )}
    </>
  );
}

function RunDetails({ run }: Readonly<{ run: Run }>) {
  return (
    <>
      <div className="run-heading">
        <h2 id="run-heading">Current run</h2>
        <span className={`badge ${runClasses[run.status]}`}>
          {runLabels[run.status]}
        </span>
      </div>
      <p>
        {run.claim_id
          ? `Only ${run.claim_id}`
          : `Up to ${String(run.max_claims)} claims`}{" "}
        · {run.claim_ids.length} taken
        <time dateTime={run.started_at}>
          Started {displayTime(run.started_at)}
        </time>
      </p>
      {run.todos.length === 0 ? (
        <p>No to-do items yet.</p>
      ) : (
        <ol className="todo-list" aria-label="To-do list" aria-live="polite">
          {run.todos.map((todo, index) => (
            <li key={`${todo.content}-${String(index)}`}>
              <span className={`badge ${todoClasses[todo.status]}`}>
                {todoLabels[todo.status]}
              </span>
              {todo.content}
            </li>
          ))}
        </ol>
      )}
      {run.summary && <p className="run-summary">{run.summary}</p>}
      <Counts run={run} />
    </>
  );
}

export function RunPanel() {
  const { value: run, error } = useResource(loadCurrentRun, 1000);
  return (
    <section className="panel section run-panel" aria-labelledby="run-heading">
      {error && (
        <p className="notice" role="alert">
          Could not load the current run. {error}
        </p>
      )}
      {run === undefined && <h2 id="run-heading">Current run</h2>}
      {run === undefined && !error && <p>Loading the current run…</p>}
      {run === null && <h2 id="run-heading">No runs yet</h2>}
      {run && <RunDetails run={run} />}
    </section>
  );
}
