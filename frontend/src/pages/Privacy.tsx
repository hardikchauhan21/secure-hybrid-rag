import { type FormEvent, useEffect, useState } from "react";
import {
  api,
  ApiError,
  apiUrl,
  type DocumentHold,
  type DocumentRecord,
  type ErasurePreview,
  type LegalHold,
  type PrivacyCounts,
  type PrivacyPerson,
  type PrivacyRun,
  type RetentionPolicy,
  type RetentionResult,
} from "../api";
import { DeptBadge } from "../components/Badges";

const DEPTS = ["company", "finance", "hr", "engineering", "sales", "legal"];
const LABELS: Record<keyof PrivacyCounts, string> = {
  conversations: "conversations",
  messages: "messages",
  feedback: "feedback ratings",
  access_requests: "access requests",
  audit_rows: "audit entries",
  feedback_on_their_answers: "ratings on their answers",
  sso_links: "single sign-on links",
  account: "account",
  names_replaced: "names on documents and syncs replaced",
  audit_rows_masked: "audit entries masked",
  documents: "documents",
  document_versions: "document versions",
};
const when = (ts: number | null | undefined) => (ts ? new Date(ts * 1000).toLocaleString() : "");
const errorText = (err: unknown, fallback: string) => (err instanceof ApiError ? err.message : fallback);
const daysText = (d: number) => (d === 0 ? "kept" : d % 365 === 0 ? `${d / 365} year${d === 365 ? "" : "s"}` : `${d} days`);

function CountList({ counts }: { counts: PrivacyCounts }) {
  const shown = (Object.keys(LABELS) as (keyof PrivacyCounts)[]).filter((k) => counts[k] !== undefined);
  return (
    <ul className="count-list">
      {shown.map((k) => (
        <li key={k} className={counts[k] ? "" : "zero"}><strong>{counts[k]}</strong> {LABELS[k]}</li>
      ))}
    </ul>
  );
}

function PolicyCard({ onSaved }: { onSaved: () => void }) {
  const [policy, setPolicy] = useState<RetentionPolicy | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  useEffect(() => {
    // a late response must not overwrite what the admin has started typing
    api.retentionPolicy().then((p) => setPolicy((cur) => cur ?? p)).catch((e) => setError(errorText(e, "Couldn't load")));
  }, []);
  if (!policy) return <div className="card">{error ?? "Loading…"}</div>;

  const num = (v: string) => Math.max(0, Math.min(36500, Math.round(Number(v) || 0)));
  const setDept = (key: "department_chat_days" | "department_document_days", d: string, v: string) => {
    const next = { ...policy[key] };
    if (v === "") delete next[d];
    else next[d] = num(v);
    setPolicy({ ...policy, [key]: next });
  };
  const save = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    try {
      setPolicy(await api.saveRetentionPolicy(policy));
      setSaved(true);
      onSaved();
    } catch (err) {
      setError(errorText(err, "Not saved"));
    }
  };
  return (
    <form className="card privacy-policy" onSubmit={save} onChange={() => setSaved(false)}>
      <strong>Retention policy</strong>
      <span className="muted small">Applied once a day. 0 keeps data forever.</span>
      <div className="policy-grid">
        <label>Conversations (days inactive)
          <input type="number" min={0} value={policy.chat_days}
            onChange={(e) => setPolicy({ ...policy, chat_days: num(e.target.value) })} />
          <span className="muted small">{daysText(policy.chat_days)} · messages and their feedback go with them</span>
        </label>
        <label>Closed access requests (days)
          <input type="number" min={0} value={policy.access_request_days}
            onChange={(e) => setPolicy({ ...policy, access_request_days: num(e.target.value) })} />
          <span className="muted small">{daysText(policy.access_request_days)} · open and active ones are never deleted</span>
        </label>
        <label>Audit log (days)
          <input type="number" min={0} value={policy.audit_days}
            onChange={(e) => setPolicy({ ...policy, audit_days: num(e.target.value) })} />
          <span className="muted small">{daysText(policy.audit_days)} · oldest first; the chain still verifies</span>
        </label>
      </div>
      <div>
        <div className="small"><strong>By department</strong> <span className="muted">· someone in several departments gets the shortest</span></div>
        <div className="dept-days">
          {DEPTS.map((d) => (
            <label key={d}>
              <DeptBadge dept={d} />
              <input type="number" min={0} aria-label={`${d} conversation days`} placeholder={`${policy.chat_days}`}
                value={policy.department_chat_days[d] ?? ""} onChange={(e) => setDept("department_chat_days", d, e.target.value)} />
            </label>
          ))}
        </div>
      </div>
      <div className="policy-grid">
        <label>Documents (days since last upload)
          <input type="number" min={0} value={policy.document_days}
            onChange={(e) => setPolicy({ ...policy, document_days: num(e.target.value) })} />
          <span className="muted small">{daysText(policy.document_days)} · every version goes; synced documents are left to their source</span>
        </label>
        <label>Old versions (days after replacement)
          <input type="number" min={0} value={policy.superseded_days}
            onChange={(e) => setPolicy({ ...policy, superseded_days: num(e.target.value) })} />
          <span className="muted small">{daysText(policy.superseded_days)} · the current version stays</span>
        </label>
      </div>
      <div>
        <div className="small"><strong>Documents by department</strong> <span className="muted">· e.g. HR records 7 years (2555 days)</span></div>
        <div className="dept-days">
          {DEPTS.map((d) => (
            <label key={d}>
              <DeptBadge dept={d} />
              <input type="number" min={0} aria-label={`${d} document days`} placeholder={`${policy.document_days}`}
                value={policy.department_document_days[d] ?? ""} onChange={(e) => setDept("department_document_days", d, e.target.value)} />
            </label>
          ))}
        </div>
      </div>
      {error && <div className="error">{error}</div>}
      <div className="row">
        <button className="primary">Save policy</button>
        {saved && <span className="ok small">Saved.</span>}
        {policy.updated_by && <span className="muted small">Last changed by {policy.updated_by}, {when(policy.updated_at)}</span>}
      </div>
    </form>
  );
}

function RetentionRun({ onRun }: { onRun: () => void }) {
  const [result, setResult] = useState<RetentionResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = async (dry: boolean) => {
    if (!dry && !window.confirm("Delete everything the policy says is past its retention period?")) return;
    setBusy(true);
    setError(null);
    try {
      setResult(await api.runRetention(dry));
      onRun();
    } catch (err) {
      setError(errorText(err, "Didn't run"));
    } finally {
      setBusy(false);
    }
  };
  const byDept = Object.entries(result?.details.by_department ?? {});
  return (
    <div className="card privacy-run">
      <div className="item-head">
        <strong className="grow">Apply the policy</strong>
        <button className="ghost" disabled={busy} onClick={() => run(true)}>Preview</button>
        <button className="primary" disabled={busy} onClick={() => run(false)}>Run now</button>
      </div>
      {error && <div className="error">{error}</div>}
      {result && (
        <div className="sync-report">
          <strong>{result.dry_run ? "Preview: nothing was deleted" : "Deleted"}</strong>
          <CountList counts={result.counts} />
          {!!result.details.skipped_for_hold && (
            <div className="warn">{result.details.skipped_for_hold} conversation(s) kept for a legal hold.</div>
          )}
          {!!result.details.kept_for_hold && (
            <div className="warn">{result.details.kept_for_hold} expired document(s) kept for a document hold.</div>
          )}
          {!!result.details.kept_synced && (
            <div className="muted small">{result.details.kept_synced} expired document(s) are synced: delete them at the source.</div>
          )}
          {result.details.audit?.refused && <div className="error">Audit log: {result.details.audit.refused}</div>}
          {!!result.details.documents?.length && (
            <table className="table compact">
              <thead><tr><th>Document</th><th>Department</th><th>Why</th></tr></thead>
              <tbody>
                {result.details.documents.map((d, i) => (
                  <tr key={i}>
                    <td>{d.title}{d.versions > 1 && <span className="muted"> · {d.versions} versions</span>}</td>
                    <td><DeptBadge dept={d.department} /></td>
                    <td className="small">{d.why}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {byDept.length > 0 && (
            <table className="table compact">
              <thead><tr><th>Owner's department</th><th>Period</th><th>Conversations</th><th>Messages</th></tr></thead>
              <tbody>
                {byDept.map(([d, v]) => (
                  <tr key={d}><td>{d}</td><td>{daysText(v.days)}</td><td>{v.conversations}</td><td>{v.messages}</td></tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </div>
  );
}

function Reports({ runs }: { runs: PrivacyRun[] }) {
  return (
    <div className="card reports">
      <strong>Deletion reports</strong>
      {runs.length === 0 ? <span className="muted small">None yet.</span> : (
        <table className="table compact">
          <thead><tr><th>When</th><th>What</th><th>By</th><th>Deleted</th></tr></thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.id}>
                <td>{when(r.started_at)}</td>
                <td>
                  {r.kind === "erasure" ? "Erasure" : "Retention"}{r.dry_run && <span className="muted"> · preview</span>}
                  {r.reference && <span className="muted"> · {r.reference}</span>}
                </td>
                <td className="small">{r.triggered_by}</td>
                <td className="small">
                  {Object.entries(r.counts).filter(([, v]) => v).map(([k, v]) => `${v} ${LABELS[k as keyof PrivacyCounts] ?? k}`).join(" · ") || "nothing"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function DocumentHolds({ record, holds, onChange }: { record: DocumentRecord[]; holds: DocumentHold[]; onChange: () => void }) {
  const [target, setTarget] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const place = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    const [kind, value] = target.split(":", 2);
    try {
      await api.placeDocumentHold(kind === "dept" ? { department: value } : { doc_id: value }, reason);
      setTarget("");
      setReason("");
      onChange();
    } catch (err) {
      setError(errorText(err, "Not placed"));
    }
  };
  const heldDepts = new Set(holds.map((h) => h.department).filter(Boolean));
  const expiring = record.filter((d) => d.keep_days > 0 && !d.synced);
  return (
    <div className="card">
      <strong>Document holds</strong>
      <div className="muted small">
        Held documents are never deleted by retention: a whole department's, or one document with all its versions.
        {expiring.length > 0 && ` ${expiring.length} document(s) have a retention period today.`}
      </div>
      {holds.length > 0 && (
        <table className="table compact">
          <thead><tr><th>Held</th><th>Reason</th><th>Placed</th><th /></tr></thead>
          <tbody>
            {holds.map((h) => (
              <tr key={h.id}>
                <td>{h.department ? <>All of <DeptBadge dept={h.department} /></> : h.document_title}</td>
                <td>{h.reason}</td>
                <td className="small">{h.created_by}<div className="muted">{when(h.created_at)}</div></td>
                <td><button className="link danger" onClick={() => api.releaseDocumentHold(h.id).then(onChange)}>Release</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <form className="hold-form" onSubmit={place}>
        <select aria-label="Documents to hold" value={target} onChange={(e) => setTarget(e.target.value)} required>
          <option value="">Choose a department or document…</option>
          <optgroup label="A whole department">
            {DEPTS.filter((d) => !heldDepts.has(d)).map((d) => <option key={d} value={`dept:${d}`}>{d}</option>)}
          </optgroup>
          <optgroup label="One document">
            {record.map((d) => (
              <option key={d.id} value={`doc:${d.id}`}>
                {d.title} · {d.department}{d.keep_days ? ` · kept ${daysText(d.keep_days)}` : ""}
              </option>
            ))}
          </optgroup>
        </select>
        <input aria-label="Document hold reason" value={reason} minLength={5} maxLength={500} required
          placeholder="Reason, e.g. litigation or an audit" onChange={(e) => setReason(e.target.value)} />
        <button className="ghost">Place hold</button>
      </form>
      {error && <div className="error">{error}</div>}
    </div>
  );
}

function Holds({ users, holds, onChange }: { users: PrivacyPerson[]; holds: LegalHold[]; onChange: () => void }) {
  const [who, setWho] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const place = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    try {
      await api.placeHold(who, reason);
      setWho("");
      setReason("");
      onChange();
    } catch (err) {
      setError(errorText(err, "Not placed"));
    }
  };
  const held = new Set(holds.map((h) => h.user_id));
  return (
    <div className="card">
      <strong>Legal holds</strong>
      <div className="muted small">A person under hold is skipped by retention and can't be erased until the hold is released.</div>
      {holds.length > 0 && (
        <table className="table compact">
          <thead><tr><th>Person</th><th>Reason</th><th>Placed</th><th /></tr></thead>
          <tbody>
            {holds.map((h) => (
              <tr key={h.id}>
                <td>{h.user_name}<div className="muted small">{h.user_email}</div></td>
                <td>{h.reason}</td>
                <td className="small">{h.created_by}<div className="muted">{when(h.created_at)}</div></td>
                <td><button className="link danger" onClick={() => api.releaseHold(h.id).then(onChange)}>Release</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <form className="hold-form" onSubmit={place}>
        <select aria-label="Person to hold" value={who} onChange={(e) => setWho(e.target.value)} required>
          <option value="">Choose a person…</option>
          {users.filter((u) => !held.has(u.user_id)).map((u) => <option key={u.user_id} value={u.user_id}>{u.name} · {u.email}</option>)}
        </select>
        <input aria-label="Hold reason" value={reason} minLength={5} maxLength={500} required
          placeholder="Reason, e.g. litigation or an investigation" onChange={(e) => setReason(e.target.value)} />
        <button className="ghost">Place hold</button>
      </form>
      {error && <div className="error">{error}</div>}
    </div>
  );
}

function Forget({ users, me, onDone }: { users: PrivacyPerson[]; me: string; onDone: () => void }) {
  const [who, setWho] = useState("");
  const [preview, setPreview] = useState<ErasurePreview | null>(null);
  const [confirm, setConfirm] = useState("");
  const [reference, setReference] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<PrivacyRun | null>(null);

  const pick = async (id: string) => {
    setWho(id);
    setPreview(null);
    setDone(null);
    setConfirm("");
    setError(null);
    if (id) api.previewErasure(id).then(setPreview).catch((err) => setError(errorText(err, "Couldn't preview")));
  };
  const erase = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      setDone(await api.eraseUser(who, confirm, reference));
      setPreview(null);
      setWho("");
      onDone();
    } catch (err) {
      setError(errorText(err, "Not erased"));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="card forget">
      <strong>Right to be forgotten</strong>
      <div className="muted small">
        Deletes everything about one person: account, conversations, feedback, access requests. Audit entries are kept
        (a legal record, and the hash chain must verify) but masked everywhere and left out of analytics.
      </div>
      <div className="row">
        <select aria-label="Person to erase" value={who} onChange={(e) => pick(e.target.value)}>
          <option value="">Choose a person…</option>
          {users.filter((u) => u.user_id !== me).map((u) => <option key={u.user_id} value={u.user_id}>{u.name} · {u.email}</option>)}
        </select>
        {who && <a className="button" href={apiUrl(`/api/admin/privacy/users/${who}/export`)} download>Export their data</a>}
      </div>
      {error && <div className="error">{error}</div>}
      {preview && (
        <form className="sync-report" onSubmit={erase}>
          <strong>Erasing {preview.subject.name} would delete</strong>
          <CountList counts={preview.counts} />
          {preview.status === "held" ? (
            <div className="warn">Under legal hold: “{preview.holds[0]?.reason}”. Release the hold to erase.</div>
          ) : (
            <>
              <div className="erase-confirm">
                <label><span>Type <b>{preview.subject.email}</b> to confirm</span>
                  <input value={confirm} onChange={(e) => setConfirm(e.target.value)} autoComplete="off" />
                </label>
                <label>Request or ticket
                  <input value={reference} maxLength={200} placeholder="e.g. DSAR-2026-114"
                    onChange={(e) => setReference(e.target.value)} />
                </label>
                <button className="danger-solid" disabled={busy || confirm.trim().toLowerCase() !== preview.subject.email.toLowerCase()}>
                  {busy ? "Erasing…" : "Erase permanently"}
                </button>
              </div>
            </>
          )}
        </form>
      )}
      {done && (
        <div className="sync-report">
          <strong className="ok">Erased. The report is under Deletion reports.</strong>
          <CountList counts={done.counts} />
        </div>
      )}
    </div>
  );
}

export default function Privacy({ me }: { me: string }) {
  const [users, setUsers] = useState<PrivacyPerson[]>([]);
  const [holds, setHolds] = useState<LegalHold[]>([]);
  const [docHolds, setDocHolds] = useState<DocumentHold[]>([]);
  const [record, setRecord] = useState<DocumentRecord[]>([]);
  const [runs, setRuns] = useState<PrivacyRun[]>([]);
  const load = () => {
    api.privacyPeople().then(setUsers).catch(() => {});
    api.documentHolds().then(setDocHolds).catch(() => {});
    api.documentRecord().then(setRecord).catch(() => {});
    api.legalHolds().then(setHolds).catch(() => {});
    api.privacyRuns().then(setRuns).catch(() => {});
  };
  useEffect(load, []);
  return (
    <div className="page privacy">
      <div className="page-head">
        <div>
          <h2>Privacy and retention</h2>
          <p className="muted">
            How long conversations, records and documents are kept, legal holds, and erasing a person's data on request. Every run
            and erasure leaves a deletion report and an audit entry.
          </p>
        </div>
      </div>
      <div className="privacy-grid">
        <PolicyCard onSaved={load} />
        <RetentionRun onRun={load} />
        <Reports runs={runs} />
        <Holds users={users} holds={holds} onChange={load} />
        <DocumentHolds record={record} holds={docHolds} onChange={load} />
        <Forget users={users} me={me} onDone={load} />
      </div>
    </div>
  );
}
