import { type FormEvent, useEffect, useState } from "react";
import {
  api,
  ApiError,
  apiUrl,
  DOCUMENT_TYPES,
  type DocumentHold,
  type DocumentRecord,
  type ErasurePreview,
  type LegalHold,
  type Mentions as MentionResult,
  type AliasSuggestion,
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
  versions: "versions rewritten",
  mentions: "mentions redacted",
  conversation_titles: "conversation titles",
  feedback_comments: "feedback comments",
  cached_answers: "cached answers dropped",
};
const CLASSES = ["public", "internal", "confidential", "restricted"];
const typeName = (t: string) => t.replace("_", " ");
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
  const setDept = (key: "department_chat_days" | "department_document_days" | "classification_document_days" |
    "type_document_days", d: string, v: string) => {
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
      <div>
        <div className="small"><strong>Documents by classification</strong> <span className="muted">· overrides the department</span></div>
        <div className="dept-days">
          {CLASSES.map((c) => (
            <label key={c}>
              <span className={`badge level-${c}`}>{c}</span>
              <input type="number" min={0} aria-label={`${c} document days`} placeholder="–"
                value={policy.classification_document_days?.[c] ?? ""}
                onChange={(e) => setDept("classification_document_days", c, e.target.value)} />
            </label>
          ))}
        </div>
      </div>
      <div>
        <div className="small"><strong>Documents by type</strong> <span className="muted">· overrides everything else, e.g. contracts 7 years; 0 keeps</span></div>
        <div className="dept-days">
          {DOCUMENT_TYPES.map((t) => (
            <label key={t}>
              <span className="badge">{typeName(t)}</span>
              <input type="number" min={0} aria-label={`${typeName(t)} document days`} placeholder="–"
                value={policy.type_document_days?.[t] ?? ""} onChange={(e) => setDept("type_document_days", t, e.target.value)} />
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
                {d.title} · {d.department}{d.keep_days ? ` · kept ${daysText(d.keep_days)}${d.rule && d.rule !== "default" ? ` (${d.rule})` : ""}` : ""}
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

function Mentions({ users, onDone }: { users: PrivacyPerson[]; onDone: () => void }) {
  const [who, setWho] = useState("");
  const [terms, setTerms] = useState("");
  const [found, setFound] = useState<MentionResult | null>(null);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [chats, setChats] = useState(true);
  const [reference, setReference] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<PrivacyRun | null>(null);
  const [aliases, setAliases] = useState<AliasSuggestion[] | null>(null);
  const [nearby, setNearby] = useState<Set<string>>(new Set());
  const [extra, setExtra] = useState("");
  const nearbyTerms = () => [...nearby, ...extra.split(/[;\n]/).map((t) => t.trim()).filter(Boolean)];
  const query = () => ({
    terms: terms.split(/[;\n]/).map((t) => t.trim()).filter(Boolean), user_id: who || null, nearby: nearbyTerms(),
  });

  const suggest = async () => {
    setError(null);
    try {
      setAliases((await api.suggestAliases(query())).aliases);
    } catch (err) {
      setError(errorText(err, "Couldn't suggest"));
    }
  };
  const toggleAlias = (term: string) => {
    setFound(null);
    const next = new Set(nearby);
    if (next.has(term)) next.delete(term);
    else next.add(term);
    setNearby(next);
  };

  const find = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setDone(null);
    setFound(null);
    try {
      const res = await api.findMentions(query());
      setFound(res);
      setChosen(new Set(res.documents.filter((d) => !d.blocked).map((d) => d.id)));
    } catch (err) {
      setError(errorText(err, "Couldn't search"));
    }
  };
  const redact = async () => {
    if (!confirm("Replace every mention with [redacted] in the chosen documents (all versions)" +
      (chats ? " and in conversations" : "") + "? This can't be undone.")) return;
    setBusy(true);
    setError(null);
    try {
      setDone(await api.redactMentions({ ...query(), doc_ids: [...chosen], conversations: chats, reference: reference || null }));
      setFound(null);
      onDone();
    } catch (err) {
      setError(errorText(err, "Not redacted"));
    } finally {
      setBusy(false);
    }
  };
  const toggle = (id: string) => {
    const next = new Set(chosen);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setChosen(next);
  };
  const c = found?.conversations;
  return (
    <div className="card mentions">
      <strong>Names inside documents</strong>
      <div className="muted small">
        Finds where a person is named in document text, tables and every old version, and in other people's
        conversations, then replaces it with [redacted]. You see titles and counts, never the text. Do this before
        erasing someone: afterwards their name is no longer on record.
      </div>
      <form className="row wrap" onSubmit={find}>
        <select aria-label="Person to find" value={who} onChange={(e) => setWho(e.target.value)}>
          <option value="">A person (name and email)…</option>
          {users.map((u) => <option key={u.user_id} value={u.user_id}>{u.name} · {u.email}</option>)}
        </select>
        <input aria-label="Other names" placeholder="and/or other names, separated by ;" value={terms}
          onChange={(e) => setTerms(e.target.value)} />
        <button disabled={!who && !terms.trim()}>Find mentions</button>
        <button type="button" className="ghost" disabled={!who && !terms.trim()} onClick={suggest}>
          Suggest nicknames and roles
        </button>
      </form>
      {aliases && (
        <div className="sync-report">
          <div className="muted small">
            Other ways this person may be written. A chosen term is replaced only in documents and conversations that
            also name them: "the CFO" or "Dave" elsewhere may be someone else.
          </div>
          {aliases.length === 0 ? <span className="muted small">No nicknames or roles found next to their name.</span> : (
            <table className="table compact">
              <thead><tr><th /><th>Term</th><th>Kind</th><th>Where they are named</th><th>Anywhere</th></tr></thead>
              <tbody>
                {aliases.map((a) => (
                  <tr key={a.term}>
                    <td><input type="checkbox" aria-label={`Also redact ${a.term}`} checked={nearby.has(a.term)}
                      onChange={() => toggleAlias(a.term)} /></td>
                    <td>{a.term}</td>
                    <td className="muted">{a.kind}</td>
                    <td>{a.documents}</td>
                    <td className="muted">{a.documents_anywhere}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <input aria-label="Other nicknames or roles" placeholder="other nicknames or roles, separated by ;"
            value={extra} onChange={(e) => { setExtra(e.target.value); setFound(null); }} />
          {nearbyTerms().length > 0 && !found && (
            <span className="muted small">Find mentions again to count them.</span>
          )}
        </div>
      )}
      {error && <div className="error">{error}</div>}
      {found && (
        <div className="sync-report">
          {found.documents.length === 0 ? <span className="muted small">No document mentions them.</span> : (
            <table className="table compact">
              <thead><tr><th /><th>Document</th><th>Mentions</th><th>Versions</th></tr></thead>
              <tbody>
                {found.documents.map((d) => (
                  <tr key={d.id} className={d.blocked ? "muted" : ""}>
                    <td><input type="checkbox" aria-label={`Redact ${d.title}`} disabled={!!d.blocked}
                      checked={chosen.has(d.id)} onChange={() => toggle(d.id)} /></td>
                    <td>{d.title} <DeptBadge dept={d.department} />
                      {d.blocked && <div className="small warn-text">{d.blocked}</div>}</td>
                    <td>{d.mentions}</td>
                    <td>{d.versions}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {c && (
            <label className="small">
              <input type="checkbox" checked={chats} onChange={(e) => setChats(e.target.checked)} /> Also conversations:
              {" "}{c.messages} messages, {c.titles} titles, {c.feedback_comments} feedback comments, {c.cached_answers} cached answers
            </label>
          )}
          <div className="row">
            <input aria-label="Request or ticket" placeholder="Request or ticket, e.g. DSAR-2026-114" value={reference}
              maxLength={200} onChange={(e) => setReference(e.target.value)} />
            <button className="danger-solid" disabled={busy || (chosen.size === 0 && !(chats && c && c.messages + c.titles + c.feedback_comments + c.cached_answers > 0))}
              onClick={redact}>{busy ? "Redacting…" : `Redact ${chosen.size} document${chosen.size === 1 ? "" : "s"}`}</button>
          </div>
        </div>
      )}
      {done && (
        <div className="sync-report">
          <strong className="ok">Redacted. The report is under Deletion reports.</strong>
          <CountList counts={done.counts} />
        </div>
      )}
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
        <Mentions users={users} onDone={load} />
        <Forget users={users} me={me} onDone={load} />
      </div>
    </div>
  );
}
