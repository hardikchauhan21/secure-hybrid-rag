import { Fragment, useEffect, useState, type FormEvent } from "react";
import { api, ApiError, DOCUMENT_TYPES, type DocumentInfo, type DocumentVersion, type User } from "../api";
import { DeptBadge, LevelBadge } from "../components/Badges";

const ALL_DEPTS = ["company", "finance", "hr", "engineering", "sales", "legal"];
const LEVELS = ["public", "internal", "confidential", "restricted"];

const day = (ts: number | null | undefined) => (ts ? new Date(ts * 1000).toLocaleDateString() : "");
const errorText = (err: unknown, fallback: string) => (err instanceof ApiError ? err.message : fallback);

function Changes({ v }: { v: DocumentVersion }) {
  const c = v.changes;
  if (!c) return null;
  const total = c.counts.changed + c.counts.added + c.counts.removed;
  if (!total) return <div className="muted small">No text changes from the previous version.</div>;
  return (
    <div className="changes">
      {c.changed.map((x, i) => (
        <div key={`c${i}`} className="change">
          <div className="before">− {x.before}</div>
          <div className="after">+ {x.after}</div>
        </div>
      ))}
      {c.added.map((s, i) => <div key={`a${i}`} className="change after">+ {s}</div>)}
      {c.removed.map((s, i) => <div key={`r${i}`} className="change before">− {s}</div>)}
      {total > c.changed.length + c.added.length + c.removed.length && (
        <div className="muted small">and more ({c.counts.changed} changed, {c.counts.added} added, {c.counts.removed} removed)</div>
      )}
    </div>
  );
}

function DocumentPanel({ doc, levels, onChange }: {
  doc: DocumentInfo;
  levels: string[];
  onChange: (newId: string, msg: string) => void;
}) {
  const [versions, setVersions] = useState<DocumentVersion[] | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [note, setNote] = useState("");
  const [level, setLevel] = useState(doc.classification);
  const [effective, setEffective] = useState(doc.effective_date ?? "");
  const [review, setReview] = useState(doc.review_by ?? "");
  const [kind, setKind] = useState(doc.doc_type ?? "other");
  // a new version has its own dates: never the previous version's
  const [newEffective, setNewEffective] = useState("");
  const [newReview, setNewReview] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.documentVersions(doc.id).then(setVersions).catch(() => setVersions([]));
  }, [doc.id, doc.version]);

  // fn returns the id of the document's current version afterwards (a new version or a restore changes it)
  const act = async (fn: () => Promise<string>, done: string) => {
    setBusy(true);
    setError(null);
    try {
      onChange(await fn(), done);
    } catch (err) {
      setError(errorText(err, "That didn't work"));
    } finally {
      setBusy(false);
    }
  };

  const uploadVersion = (e: FormEvent) => {
    e.preventDefault();
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    form.append("department", doc.department);
    form.append("classification", level);
    form.append("title", doc.title);
    form.append("replaces", doc.id);
    if (note.trim()) form.append("change_note", note.trim());
    if (newEffective) form.append("effective_date", newEffective);
    if (newReview) form.append("review_by", newReview);
    act(async () => String((await api.upload(form)).doc_id), `Uploaded version ${doc.version + 1} of "${doc.title}".`);
  };

  return (
    <div className="doc-panel">
      {doc.can_manage && (
        <div className="doc-forms">
          {doc.synced_from ? (
            <div className="card">
              <strong>Synced document</strong>
              <span className="muted small">
                Its content comes from <b>{doc.synced_from.source}</b> ({doc.synced_from.path}). Edit, replace or
                delete the file there: the next sync makes it a new version here, or removes it.
              </span>
            </div>
          ) : (
          <form className="card" onSubmit={uploadVersion}>
            <strong>Upload a new version</strong>
            <input type="file" accept=".pdf,.docx,.xlsx,.csv,.md,.markdown,.txt" aria-label="New version file"
              onChange={(e) => setFile(e.target.files?.[0] ?? null)} required />
            <label>What changed
              <input value={note} maxLength={500} onChange={(e) => setNote(e.target.value)}
                placeholder="e.g. PTO raised to 25 days" />
            </label>
            <div className="doc-form-row">
              <label>Classification
                <select value={level} onChange={(e) => setLevel(e.target.value)}>
                  {levels.map((l) => <option key={l}>{l}</option>)}
                </select>
              </label>
              <label>Date on this version
                <input type="date" value={newEffective} onChange={(e) => setNewEffective(e.target.value)} />
              </label>
              <label>Review by
                <input type="date" value={newReview} onChange={(e) => setNewReview(e.target.value)} />
              </label>
            </div>
            <button className="primary" disabled={busy || !file}>{busy ? "Indexing…" : "Replace current version"}</button>
            <span className="muted small">The current version leaves the index; it stays in the history and can be restored.</span>
          </form>
          )}
          <div className="card">
            <strong>Dates and type of the current version</strong>
            <label>Date on the document
              <input type="date" value={effective} onChange={(e) => setEffective(e.target.value)} />
            </label>
            <label>Review by
              <input type="date" value={review} onChange={(e) => setReview(e.target.value)} />
            </label>
            <label>Type
              <select value={kind} onChange={(e) => setKind(e.target.value)}>
                {DOCUMENT_TYPES.map((t) => <option key={t} value={t}>{t.replace("_", " ")}</option>)}
              </select>
            </label>
            <button disabled={busy} onClick={() => act(
              async () => (await api.setDocumentDates(doc.id, { effective_date: effective || null,
                review_by: review || null, doc_type: kind })).id,
              `Saved the dates and type of "${doc.title}".`)}>Save</button>
            <span className="muted small">Answers flag a source past its review date or over a year old. The type
              decides how long it is kept, if the retention policy has a rule for it.</span>
          </div>
        </div>
      )}
      {error && <div className="error">{error}</div>}
      <strong className="small">Versions</strong>
      {versions === null && <div className="muted small">Loading…</div>}
      <ol className="versions">
        {versions?.map((v) => (
          <li key={v.id} className={v.status}>
            <div className="item-head">
              <strong>v{v.version}</strong>
              <span className={`pill ${v.status === "current" ? "access-approved" : "subtle"}`}>{v.status}</span>
              <LevelBadge level={v.classification} />
              <span className="muted small grow">
                {v.uploaded_by} · {day(v.created_at)}{v.change_note ? ` · “${v.change_note}”` : ""}
              </span>
              {v.can_restore && !doc.synced_from && (
                <button className="link" disabled={busy}
                  onClick={() => act(async () => (await api.restoreVersion(v.id)).id,
                    `Restored version ${v.version} of "${doc.title}".`)}>
                  Restore this version
                </button>
              )}
            </div>
            <Changes v={v} />
          </li>
        ))}
      </ol>
    </div>
  );
}

export default function Documents({ user }: { user: User }) {
  const [docs, setDocs] = useState<DocumentInfo[]>([]);
  const [file, setFile] = useState<File | null>(null);
  const isAdmin = user.permissions.includes("manage_all_departments");
  const depts = isAdmin ? ALL_DEPTS : user.departments;
  const levels = LEVELS.slice(0, LEVELS.indexOf(user.clearance) + 1);
  const [dept, setDept] = useState(depts[0] ?? "");
  const [level, setLevel] = useState("internal");
  const [effective, setEffective] = useState("");
  const [review, setReview] = useState("");
  const [docType, setDocType] = useState("");
  const [msg, setMsg] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const canUpload = user.permissions.includes("upload") && depts.length > 0;

  const load = () => api.documents().then(setDocs).catch(() => setDocs([]));
  useEffect(() => {
    load();
  }, []);

  const upload = async (e: FormEvent) => {
    e.preventDefault();
    if (!file) return;
    setBusy(true);
    setMsg(null);
    const form = new FormData();
    form.append("file", file);
    form.append("department", dept);
    form.append("classification", level);
    if (effective) form.append("effective_date", effective);
    if (review) form.append("review_by", review);
    if (docType) form.append("doc_type", docType);
    try {
      const res = await api.upload(form);
      const warnings = (res.warnings as string[]) ?? [];
      const said = res.suggested_replaces as { title: string } | null;
      const hint = said ? ` It says it replaces "${said.title}": confirm that below.` : "";
      setMsg({ tone: "ok", text: `Indexed "${res.title}" – ${res.num_chunks} chunks via ${res.parser}. ${warnings.join(" ")}${hint}` });
      setFile(null);
      (e.target as HTMLFormElement).reset();
      load();
    } catch (err) {
      setMsg({ tone: "error", text: errorText(err, "Upload failed") });
    } finally {
      setBusy(false);
    }
  };

  const remove = async (d: DocumentInfo) => {
    const all = d.versions > 1 ? ` and all ${d.versions} versions` : "";
    if (!confirm(`Delete "${d.title}"${all} from the index?`)) return;
    try {
      await api.deleteDocument(d.id);
      setOpen(null);
      load();
    } catch (err) {
      setMsg({ tone: "error", text: errorText(err, "Delete failed") });
    }
  };

  const confirmReplace = async (d: DocumentInfo) => {
    const old = d.suggested_replaces!;
    if (!confirm(`Make "${d.title}" version ${old.version + 1} of "${old.title}"? "${old.title}" will be superseded ` +
      "and no longer used in answers (it can be restored).")) return;
    try {
      await api.supersede(d.id, old.id);
      setMsg({ tone: "ok", text: `"${d.title}" is now the current version; "${old.title}" is superseded.` });
      load();
    } catch (err) {
      setMsg({ tone: "error", text: errorText(err, "That didn't work") });
    }
  };

  const dismiss = async (d: DocumentInfo) => {
    try {
      await api.dismissSuggestion(d.id);
      load();
    } catch (err) {
      setMsg({ tone: "error", text: errorText(err, "That didn't work") });
    }
  };

  // a new version or a restore changes the document's id: keep its panel open on the new id
  const changed = async (newId: string, text: string) => {
    setDocs(await api.documents().catch(() => docs));
    setOpen(newId);
    setMsg({ tone: "ok", text });
  };

  return (
    <div className="page">
      <h2>Knowledge base</h2>
      <p className="muted">
        You can see {docs.length} document{docs.length === 1 ? "" : "s"}. Documents in other departments or above your
        clearance are invisible to you – and to the assistant when it answers you.
      </p>
      {canUpload && (
        <form className="upload card" onSubmit={upload}>
          <strong>Upload a document</strong>
          <input type="file" accept=".pdf,.docx,.xlsx,.csv,.md,.markdown,.txt"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)} required />
          <label>Department
            <select value={dept} onChange={(e) => setDept(e.target.value)}>
              {depts.map((d) => <option key={d}>{d}</option>)}
            </select>
          </label>
          <label>Classification
            <select value={level} onChange={(e) => setLevel(e.target.value)}>
              {levels.map((l) => <option key={l}>{l}</option>)}
            </select>
          </label>
          <label>Date on the document
            <input type="date" value={effective} onChange={(e) => setEffective(e.target.value)} />
          </label>
          <label>Review by
            <input type="date" value={review} onChange={(e) => setReview(e.target.value)} />
          </label>
          <label>Type
            <select value={docType} onChange={(e) => setDocType(e.target.value)}>
              <option value="">Guess from the title</option>
              {DOCUMENT_TYPES.map((t) => <option key={t} value={t}>{t.replace("_", " ")}</option>)}
            </select>
          </label>
          <button className="primary" disabled={busy || !file}>{busy ? "Indexing…" : "Upload & index"}</button>
          <span className="muted small">PDF (Docling/LlamaParse/pypdf), DOCX, XLSX, CSV, Markdown · max 25 MB.
            To update a document, open it below and upload a new version.</span>
        </form>
      )}
      {msg && <div className={msg.tone === "ok" ? "notice" : "error"}>{msg.text}</div>}
      <table className="table docs">
        <thead>
          <tr><th>Title</th><th>Department</th><th>Classification</th><th>Version</th><th>Dated</th><th>Chunks</th><th /></tr>
        </thead>
        <tbody>
          {docs.map((d) => (
            <Fragment key={d.id}>
              <tr className={open === d.id ? "open" : ""}>
                <td>
                  <strong>{d.title}</strong>
                  <div className="muted small">{d.filename} · {d.parser} · {(d.size_bytes / 1024).toFixed(1)} KB</div>
                  {d.synced_from && (
                    <span className="badge synced" title={`${d.synced_from.source}: ${d.synced_from.path}`}>
                      synced · {d.synced_from.source}
                    </span>
                  )}
                  {d.suggested_replaces && (
                    <div className="suggestion small">
                      Says it replaces <b>{d.suggested_replaces.title}</b>.
                      {d.can_manage && !d.synced_from && (
                        <>
                          {" "}<button className="link" onClick={() => confirmReplace(d)}>Make it the new version</button>
                          {" · "}<button className="link" onClick={() => dismiss(d)}>Dismiss</button>
                        </>
                      )}
                    </div>
                  )}
                </td>
                <td><DeptBadge dept={d.department} /></td>
                <td><LevelBadge level={d.classification} /></td>
                <td>v{d.version}{d.versions > 1 && <span className="muted small"> of {d.versions}</span>}</td>
                <td>
                  {d.effective_date ?? day(d.created_at)}
                  {d.review_by && <div className="muted small">review by {d.review_by}</div>}
                  {d.stale && <div><span className="badge stale" title={d.stale}>may be out of date</span></div>}
                </td>
                <td>{d.num_chunks}</td>
                <td className="row-actions">
                  <button className="link" onClick={() => setOpen(open === d.id ? null : d.id)} aria-expanded={open === d.id}>
                    {open === d.id ? "Close" : d.can_manage ? "Versions & dates" : "History"}
                  </button>
                  {d.can_delete && !d.synced_from && <button className="ghost danger" onClick={() => remove(d)}>Delete</button>}
                </td>
              </tr>
              {open === d.id && (
                <tr className="panel-row">
                  <td colSpan={7}>
                    <DocumentPanel doc={d} levels={levels} onChange={changed} />
                  </td>
                </tr>
              )}
            </Fragment>
          ))}
        </tbody>
      </table>
    </div>
  );
}
