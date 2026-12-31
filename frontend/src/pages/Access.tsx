import { useEffect, useState, type FormEvent } from "react";
import { api, type AccessOverview, type AccessRequest, type GrantLevel } from "../api";
import { DeptBadge, LevelBadge } from "../components/Badges";

const LEVELS: GrantLevel[] = ["public", "internal", "confidential"];

function when(ts: number | null) {
  return ts ? new Date(ts * 1000).toLocaleString() : "";
}

function remaining(expires: number | null) {
  if (!expires) return "";
  const s = expires - Date.now() / 1000;
  if (s <= 0) return "expired";
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  return d > 0 ? `${d} day${d === 1 ? "" : "s"} ${h} h left` : `${Math.max(1, Math.round(s / 3600))} h left`;
}

function StatusPill({ r }: { r: AccessRequest }) {
  return <span className={`pill access-${r.status}`}>{r.status}</span>;
}

function useAction(after: () => void) {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
      after();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };
  return { error, busy, run };
}

function RequestForm({ overview, onDone }: { overview: AccessOverview; onDone: () => void }) {
  const first = overview.requestable[0];
  const [department, setDepartment] = useState(first?.department ?? "");
  const options = overview.requestable.find((o) => o.department === department)?.classifications ?? [];
  const [level, setLevel] = useState<GrantLevel>("internal");
  const [days, setDays] = useState(overview.default_days);
  const [reason, setReason] = useState("");
  const { error, busy, run } = useAction(() => {
    setReason("");
    onDone();
  });
  const chosen = options.includes(level) ? level : options[options.length - 1];

  if (!first) return <p className="muted small">You can already read everything that can be requested.</p>;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    run(() => api.requestAccess({ department, classification: chosen, reason: reason.trim(), days }));
  };
  return (
    <form className="card access-form" onSubmit={submit}>
      <div className="access-grid">
        <label>Department
          <select value={department} onChange={(e) => setDepartment(e.target.value)}>
            {overview.requestable.map((o) => <option key={o.department} value={o.department}>{o.department}</option>)}
          </select>
        </label>
        <label>Up to
          <select value={chosen} onChange={(e) => setLevel(e.target.value as GrantLevel)}>
            {options.map((l) => <option key={l} value={l}>{l}</option>)}
          </select>
        </label>
        <label>For
          <span className="days">
            <input type="number" min={1} max={overview.max_days} value={days}
              onChange={(e) => setDays(Math.max(1, Math.min(overview.max_days, Number(e.target.value) || 1)))} />
            days
          </span>
        </label>
      </div>
      <label>Why do you need it?
        <textarea rows={2} minLength={10} maxLength={500} value={reason} required
          onChange={(e) => setReason(e.target.value)}
          placeholder="e.g. Preparing the Q4 budget review with Finance" />
      </label>
      {error && <div className="error">{error}</div>}
      <div className="row-actions">
        <button className="primary" disabled={busy || reason.trim().length < 10}>Send request</button>
        <span className="muted small">
          A manager of {department} or an admin decides. Restricted documents can't be requested.
        </span>
      </div>
    </form>
  );
}

function ReviewCard({ r, maxDays, onDone }: { r: AccessRequest; maxDays: number; onDone: () => void }) {
  const [level, setLevel] = useState<GrantLevel>(r.classification);
  const [days, setDays] = useState(r.days);
  const [note, setNote] = useState("");
  const { error, busy, run } = useAction(onDone);
  const allowed = LEVELS.slice(0, LEVELS.indexOf(r.classification) + 1);
  return (
    <div className="card access-review">
      <div className="item-head">
        <strong>{r.user.name ?? r.user.email}</strong>
        <span className="muted small">asks for</span>
        <DeptBadge dept={r.department} /> <span className="muted small">up to</span> <LevelBadge level={r.classification} />
        <span className="muted small">for {r.days} day{r.days === 1 ? "" : "s"}</span>
        <span className="muted small grow">{when(r.created_at)}</span>
        <StatusPill r={r} />
      </div>
      <blockquote>“{r.reason}”</blockquote>
      {r.can_decide && (
        <>
          <div className="access-grid">
            <label>Grant up to
              <select value={level} onChange={(e) => setLevel(e.target.value as GrantLevel)}>
                {allowed.map((l) => <option key={l} value={l}>{l}</option>)}
              </select>
            </label>
            <label>For
              <span className="days">
                <input type="number" min={1} max={maxDays} value={days}
                  onChange={(e) => setDays(Math.max(1, Math.min(maxDays, Number(e.target.value) || 1)))} />
                days
              </span>
            </label>
            <label>Note (optional)
              <input value={note} maxLength={500} onChange={(e) => setNote(e.target.value)} placeholder="shown to the requester" />
            </label>
          </div>
          {error && <div className="error">{error}</div>}
          <div className="row-actions">
            <button className="primary" disabled={busy}
              onClick={() => run(() => api.accessAction(r.id, "approve", { classification: level, days, note: note || undefined }))}>
              Approve
            </button>
            <button disabled={busy} onClick={() => run(() => api.accessAction(r.id, "deny", { note: note || undefined }))}>
              Deny
            </button>
          </div>
        </>
      )}
      {r.status !== "pending" && (
        <div className="muted small">
          {r.decided_by && <>Decided by {r.decided_by} · {when(r.decided_at)}</>}
          {r.granted_classification && <> · granted up to {r.granted_classification}</>}
          {r.status === "approved" && <> · {remaining(r.expires_at)}</>}
          {r.ended_by && <> · ended by {r.ended_by}</>}
          {r.decision_note && <> · “{r.decision_note}”</>}
        </div>
      )}
      {r.can_revoke && (
        <div className="row-actions">
          {error && <div className="error">{error}</div>}
          <button className="ghost danger" disabled={busy} onClick={() => run(() => api.accessAction(r.id, "revoke"))}>
            Revoke now
          </button>
        </div>
      )}
    </div>
  );
}

function Review({ onChange }: { onChange: () => void }) {
  const [tab, setTab] = useState<"pending" | "decided">("pending");
  const [items, setItems] = useState<AccessRequest[] | null>(null);
  const [maxDays, setMaxDays] = useState(30);
  const load = () =>
    api.accessReview(tab).then((r) => {
      setItems(r.items);
      setMaxDays(r.max_days);
    }).catch(() => setItems([]));
  useEffect(() => {
    load();
  }, [tab]);
  return (
    <section>
      <div className="page-head">
        <h3>Requests to review</h3>
        <div className="chips">
          {(["pending", "decided"] as const).map((t) => (
            <button key={t} className={tab === t ? "chip on" : "chip"} onClick={() => setTab(t)}>{t}</button>
          ))}
        </div>
      </div>
      {items && items.length === 0 && <p className="muted small">Nothing {tab === "pending" ? "waiting" : "yet"}.</p>}
      <div className="feedback-list">
        {items?.map((r) => <ReviewCard key={r.id} r={r} maxDays={maxDays} onDone={() => { load(); onChange(); }} />)}
      </div>
    </section>
  );
}

export default function Access({ onChange }: { onChange: () => void }) {
  const [overview, setOverview] = useState<AccessOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = () => api.accessOverview().then(setOverview).catch((e) => setError(String(e)));
  useEffect(() => {
    load();
  }, []);
  const refresh = () => {
    load();
    onChange();
  };
  const { error: actionError, busy, run } = useAction(refresh);

  if (error) return <div className="page"><div className="error">{error}</div></div>;
  if (!overview) return <div className="page muted">Loading…</div>;
  return (
    <div className="page access-page">
      <h2>Access</h2>
      <div className="card access-mine">
        <span className="muted small">What you can read</span>
        <div>
          {overview.departments.map((d) => <DeptBadge key={d} dept={d} />)}
          <span className="muted small"> up to </span><LevelBadge level={overview.clearance} />
          <span className="muted small"> · {overview.role}</span>
        </div>
        {overview.grants.map((g) => (
          <div key={g.id} className="grant">
            <span className="badge temp">temporary</span> <DeptBadge dept={g.department} />
            <span className="muted small">up to</span> <LevelBadge level={g.granted_classification} />
            <span className="muted small">· {remaining(g.expires_at)} (until {when(g.expires_at)}) · approved by {g.decided_by}</span>
            <button className="link" disabled={busy} onClick={() => run(() => api.accessAction(g.id, "revoke"))}>
              Give up now
            </button>
          </div>
        ))}
        {actionError && <div className="error">{actionError}</div>}
      </div>

      <h3>Request access</h3>
      <RequestForm overview={overview} onDone={refresh} />

      {overview.requests.length > 0 && (
        <>
          <h3>Your requests</h3>
          <table className="table">
            <thead><tr><th>Department</th><th>Up to</th><th>Status</th><th>Decision</th><th /></tr></thead>
            <tbody>
              {overview.requests.map((r) => (
                <tr key={r.id}>
                  <td><DeptBadge dept={r.department} /> <span className="muted small">{when(r.created_at)}</span></td>
                  <td><LevelBadge level={r.granted_classification ?? r.classification} /> <span className="muted small">{r.days} d</span></td>
                  <td><StatusPill r={r} />{r.status === "approved" && <span className="muted small"> {remaining(r.expires_at)}</span>}</td>
                  <td className="small">
                    {r.decided_by ?? ""}{r.decision_note ? ` · “${r.decision_note}”` : ""}
                  </td>
                  <td>
                    {r.status === "pending" && (
                      <button className="link" disabled={busy} onClick={() => run(() => api.accessAction(r.id, "cancel"))}>
                        Cancel
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}

      {overview.can_review && <Review onChange={refresh} />}
    </div>
  );
}
