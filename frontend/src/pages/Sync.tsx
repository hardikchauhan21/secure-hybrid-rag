import { type FormEvent, useEffect, useState } from "react";
import {
  api,
  ApiError,
  type SyncAction,
  type SyncItem,
  type SyncKind,
  type SyncResult,
  type SyncRule,
  type SyncRun,
  type SyncSource,
  type SyncSourceInput,
} from "../api";
import { DeptBadge, LevelBadge } from "../components/Badges";

const DEPTS = ["company", "finance", "hr", "engineering", "sales", "legal"];
const LEVELS = ["public", "internal", "confidential", "restricted"];
const KINDS: Record<SyncKind, { label: string; location: string; placeholder: string }> = {
  folder: { label: "Folder", location: "Folder on the server", placeholder: "/app/data/sync/policies" },
  git: { label: "Git repository", location: "Repository URL", placeholder: "https://github.com/acme/handbook.git" },
  s3: { label: "S3 bucket", location: "Bucket", placeholder: "acme-policies" },
};
const ACTIONS: Record<SyncAction, string> = {
  added: "Added",
  updated: "New version",
  restored: "Restored version",
  renamed: "Renamed",
  reclassified: "Reclassified",
  moved: "Moved department",
  deleted: "Removed",
  kept: "Kept",
  skipped: "Skipped",
  duplicate: "Duplicate",
  failed: "Failed",
  unchanged: "Unchanged",
};
const ACTION_ORDER: SyncAction[] = ["added", "updated", "restored", "renamed", "reclassified", "moved", "deleted",
  "kept", "skipped", "duplicate", "failed"];
const PROBLEM: SyncAction[] = ["kept", "skipped", "duplicate", "failed"];

const when = (ts: number | null) => (ts ? new Date(ts * 1000).toLocaleString() : "never");
const errorText = (err: unknown, fallback: string) => (err instanceof ApiError ? err.message : fallback);

function Counts({ counts }: { counts: Partial<Record<SyncAction, number>> }) {
  const shown = ACTION_ORDER.filter((a) => counts[a]);
  if (!shown.length) return <span className="muted small">no changes{counts.unchanged ? ` · ${counts.unchanged} unchanged` : ""}</span>;
  return (
    <span className="sync-counts">
      {shown.map((a) => (
        <span key={a} className={`pill sync-${a}`}>{counts[a]} {ACTIONS[a].toLowerCase()}</span>
      ))}
      {counts.unchanged ? <span className="muted small">{counts.unchanged} unchanged</span> : null}
    </span>
  );
}

function Report({ result, onForce, busy }: { result: SyncResult | SyncRun; onForce?: () => void; busy: boolean }) {
  const [all, setAll] = useState(false);
  const items = [...result.items].sort((a, b) =>
    ACTION_ORDER.indexOf(a.action) - ACTION_ORDER.indexOf(b.action) || a.path.localeCompare(b.path));
  const shown = all ? items : items.slice(0, 12);
  return (
    <div className={`sync-report ${result.status}`}>
      <div className="item-head">
        <strong>{result.dry_run ? "Preview: nothing was changed" : "Last run"}</strong>
        <span className={`pill run-${result.status}`}>{result.status}</span>
        <Counts counts={result.counts} />
      </div>
      {result.message && (
        <div className={result.status === "held" ? "warn" : "error"}>
          {result.message}
          {result.status === "held" && onForce && (
            <button className="ghost danger" disabled={busy} onClick={onForce}>Delete them anyway</button>
          )}
        </div>
      )}
      {items.length > 0 && (
        <table className="table compact">
          <thead><tr><th>What</th><th>File</th><th>Department</th><th>Classification</th><th>Note</th></tr></thead>
          <tbody>
            {shown.map((i: SyncItem) => (
              <tr key={`${i.action}:${i.path}`} className={PROBLEM.includes(i.action) ? "problem" : ""}>
                <td><span className={`pill sync-${i.action}`}>{ACTIONS[i.action]}</span></td>
                <td className="mono small">{i.path}</td>
                <td>{i.department && <DeptBadge dept={i.department} />}</td>
                <td>{i.classification && <LevelBadge level={i.classification} />}</td>
                <td className="muted small">{i.message}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {items.length > 12 && (
        <button className="link" onClick={() => setAll(!all)}>{all ? "Show fewer" : `Show all ${items.length}`}</button>
      )}
    </div>
  );
}

function RulesEditor({ rules, onChange }: { rules: SyncRule[]; onChange: (r: SyncRule[]) => void }) {
  const set = (i: number, patch: Partial<SyncRule>) => onChange(rules.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  return (
    <div className="rules">
      <div className="muted small">
        Rules give each file its department and classification from its path. The first match wins; a file no rule
        matches is skipped. <code>**</code> matches any folders, <code>*</code> any name.
      </div>
      {rules.map((r, i) => (
        <div className="rule-row" key={i}>
          <span className="muted small">{i + 1}.</span>
          <input aria-label={`Rule ${i + 1} path`} value={r.match} placeholder="finance/**"
            onChange={(e) => set(i, { match: e.target.value })} required />
          <span className="muted">→</span>
          <select aria-label={`Rule ${i + 1} department`} value={r.department}
            onChange={(e) => set(i, { department: e.target.value })}>
            {DEPTS.map((d) => <option key={d}>{d}</option>)}
          </select>
          <select aria-label={`Rule ${i + 1} classification`} value={r.classification}
            onChange={(e) => set(i, { classification: e.target.value })}>
            {LEVELS.map((l) => <option key={l}>{l}</option>)}
          </select>
          <button type="button" className="link" disabled={i === 0} title="Move up"
            onClick={() => onChange(rules.map((x, j) => (j === i - 1 ? rules[i] : j === i ? rules[i - 1] : x)))}>↑</button>
          <button type="button" className="link danger" disabled={rules.length === 1}
            onClick={() => onChange(rules.filter((_, j) => j !== i))}>Remove</button>
        </div>
      ))}
      <button type="button" className="ghost"
        onClick={() => onChange([...rules, { match: "", department: "company", classification: "internal" }])}>
        Add rule
      </button>
    </div>
  );
}

const blank = (): SyncSourceInput => ({
  name: "", kind: "folder", location: "", rules: [{ match: "**", department: "company", classification: "internal" }],
  interval_minutes: 60, enabled: true, delete_missing: true,
});

function SourceForm({ initial, onSave, onCancel }: {
  initial?: SyncSource;
  onSave: (body: SyncSourceInput) => Promise<void>;
  onCancel: () => void;
}) {
  const [f, setF] = useState<SyncSourceInput>(() => initial ? {
    name: initial.name, kind: initial.kind, location: initial.location, branch: initial.options.branch,
    prefix: initial.options.prefix, endpoint_url: initial.options.endpoint_url, rules: initial.rules,
    interval_minutes: initial.interval_minutes, enabled: initial.enabled, delete_missing: initial.delete_missing,
  } : blank());
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const set = (patch: Partial<SyncSourceInput>) => setF({ ...f, ...patch });
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const body = { ...f };
      if (f.kind !== "git") delete body.branch;
      if (f.kind !== "s3") { delete body.prefix; delete body.endpoint_url; }
      if (initial) delete (body as Partial<SyncSourceInput>).kind;
      await onSave(body);
    } catch (err) {
      setError(errorText(err, "Couldn't save the source"));
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="card sync-form" onSubmit={submit}>
      <strong>{initial ? `Edit ${initial.name}` : "Add a source"}</strong>
      <div className="doc-form-row">
        <label>Name<input value={f.name} maxLength={80} onChange={(e) => set({ name: e.target.value })} required /></label>
        <label>Kind
          <select value={f.kind} disabled={!!initial} onChange={(e) => set({ kind: e.target.value as SyncKind })}>
            {(Object.keys(KINDS) as SyncKind[]).map((k) => <option key={k} value={k}>{KINDS[k].label}</option>)}
          </select>
        </label>
        <label className="grow">{KINDS[f.kind].location}
          <input value={f.location} placeholder={KINDS[f.kind].placeholder}
            onChange={(e) => set({ location: e.target.value })} required />
        </label>
      </div>
      {f.kind === "git" && (
        <label>Branch<input value={f.branch ?? ""} placeholder="main" onChange={(e) => set({ branch: e.target.value })} /></label>
      )}
      {f.kind === "s3" && (
        <div className="doc-form-row">
          <label>Prefix<input value={f.prefix ?? ""} placeholder="policies/" onChange={(e) => set({ prefix: e.target.value })} /></label>
          <label className="grow">Endpoint (S3-compatible stores only)
            <input value={f.endpoint_url ?? ""} placeholder="https://minio.internal:9000"
              onChange={(e) => set({ endpoint_url: e.target.value })} />
          </label>
        </div>
      )}
      <span className="muted small">
        {f.kind === "folder" && "The folder must be inside the server's sync folders (SYNC_ROOTS)."}
        {f.kind === "git" && "A shallow clone over https. Private repositories use the server's Git credentials."}
        {f.kind === "s3" && "Credentials come from the server's environment or role; they are never stored here."}
      </span>
      <RulesEditor rules={f.rules} onChange={(rules) => set({ rules })} />
      <div className="doc-form-row">
        <label>Sync every
          <select value={f.interval_minutes} onChange={(e) => set({ interval_minutes: Number(e.target.value) })}>
            <option value={0}>only when run by hand</option>
            <option value={15}>15 minutes</option>
            <option value={60}>hour</option>
            <option value={360}>6 hours</option>
            <option value={1440}>day</option>
          </select>
        </label>
        <label className="check">
          <input type="checkbox" checked={f.delete_missing} onChange={(e) => set({ delete_missing: e.target.checked })} />
          Remove documents whose file is deleted
        </label>
        <label className="check">
          <input type="checkbox" checked={f.enabled} onChange={(e) => set({ enabled: e.target.checked })} />
          Enabled
        </label>
      </div>
      {error && <div className="error">{error}</div>}
      <div className="row">
        <button className="primary" disabled={busy}>{busy ? "Saving…" : "Save"}</button>
        <button type="button" className="ghost" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

function SourceCard({ source, onChange }: { source: SyncSource; onChange: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SyncResult | null>(null);
  const [editing, setEditing] = useState(false);
  const [history, setHistory] = useState<SyncRun[] | null>(null);

  const run = async (body: { dry_run?: boolean; force?: boolean }) => {
    if (body.force && !window.confirm("Remove the documents of every file that is gone from this source?")) return;
    setBusy(true);
    setError(null);
    try {
      setResult(await api.runSync(source.id, body));
      if (!body.dry_run) onChange();
    } catch (err) {
      setError(errorText(err, "The sync didn't run"));
    } finally {
      setBusy(false);
    }
  };
  const remove = async () => {
    const docs = source.documents
      ? window.confirm(`Also remove the ${source.documents} document(s) it synced? Cancel keeps them as uploads.`)
      : false;
    if (!window.confirm(`Delete the source "${source.name}"?`)) return;
    await api.deleteSyncSource(source.id, docs).then(onChange).catch((err) => setError(errorText(err, "Not deleted")));
  };
  const shown = result ?? source.last_run;
  const where = source.kind === "git" ? `${source.location} · ${source.options.branch ?? "main"}`
    : source.kind === "s3" ? `s3://${source.location}/${source.options.prefix ?? ""}` : source.location;

  if (editing) {
    return (
      <SourceForm initial={source} onCancel={() => setEditing(false)}
        onSave={async (body) => { await api.updateSyncSource(source.id, body); setEditing(false); onChange(); }} />
    );
  }
  return (
    <div className={`card sync-source ${source.enabled ? "" : "disabled"}`}>
      <div className="item-head">
        <strong>{source.name}</strong>
        <span className="pill subtle">{KINDS[source.kind].label}</span>
        {!source.enabled && <span className="pill subtle">paused</span>}
        <span className="mono small muted grow">{where}</span>
        <button className="ghost" disabled={busy} onClick={() => run({ dry_run: true })}>Preview</button>
        <button className="primary" disabled={busy} onClick={() => run({})}>{busy ? "Syncing…" : "Sync now"}</button>
        <button className="link" onClick={() => setEditing(true)}>Edit</button>
        <button className="link danger" onClick={remove}>Delete</button>
      </div>
      <div className="muted small">
        {source.documents} document{source.documents === 1 ? "" : "s"} ·{" "}
        {source.interval_minutes ? `every ${source.interval_minutes >= 60 ? `${source.interval_minutes / 60} h` : `${source.interval_minutes} min`}` : "by hand"} ·
        last synced {when(source.last_run_at)} ·{" "}
        {source.delete_missing ? "deleted files leave the index" : "deleted files' documents are kept"}
      </div>
      <table className="table compact rules-table">
        <thead><tr><th>#</th><th>Path</th><th>Department</th><th>Classification</th></tr></thead>
        <tbody>
          {source.rules.map((r, i) => (
            <tr key={i}>
              <td className="muted">{i + 1}</td>
              <td className="mono">{r.match}</td>
              <td><DeptBadge dept={r.department} /></td>
              <td><LevelBadge level={r.classification} /></td>
            </tr>
          ))}
        </tbody>
      </table>
      {error && <div className="error">{error}</div>}
      {shown && <Report result={shown} busy={busy} onForce={() => run({ force: true })} />}
      <button className="link" onClick={() =>
        history ? setHistory(null) : api.syncRuns(source.id).then(setHistory).catch(() => setHistory([]))}>
        {history ? "Hide run history" : "Run history"}
      </button>
      {history && (
        <table className="table compact">
          <thead><tr><th>Started</th><th>By</th><th>Status</th><th>Changes</th></tr></thead>
          <tbody>
            {history.map((r) => (
              <tr key={r.id}>
                <td>{when(r.started_at)}{r.dry_run && <span className="muted small"> · preview</span>}</td>
                <td className="small">{r.triggered_by}</td>
                <td><span className={`pill run-${r.status}`}>{r.status}</span></td>
                <td><Counts counts={r.counts} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

export default function Sync() {
  const [sources, setSources] = useState<SyncSource[] | null>(null);
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const load = () => api.syncSources().then(setSources).catch((err) => setError(errorText(err, "Couldn't load")));
  useEffect(() => { load(); }, []);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h2>Document sync</h2>
          <p className="muted">
            Keep the index in step with shared folders, Git repositories and S3 buckets. Edited files become new
            versions, deleted files leave the index, and each file's department and classification come from your
            rules, never from the file.
          </p>
        </div>
        {!adding && <button className="primary" onClick={() => setAdding(true)}>Add source</button>}
      </div>
      {error && <div className="error">{error}</div>}
      {adding && (
        <SourceForm onCancel={() => setAdding(false)}
          onSave={async (body) => { await api.createSyncSource(body); setAdding(false); load(); }} />
      )}
      {sources?.length === 0 && !adding && <div className="card muted">No sources yet.</div>}
      {sources?.map((s) => <SourceCard key={s.id} source={s} onChange={load} />)}
    </div>
  );
}
