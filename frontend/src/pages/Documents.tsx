import { useEffect, useState, type FormEvent } from "react";
import { api, ApiError, type DocumentInfo, type User } from "../api";
import { DeptBadge, LevelBadge } from "../components/Badges";

const ALL_DEPTS = ["company", "finance", "hr", "engineering", "sales", "legal"];
const LEVELS = ["public", "internal", "confidential", "restricted"];

export default function Documents({ user }: { user: User }) {
  const [docs, setDocs] = useState<DocumentInfo[]>([]);
  const [file, setFile] = useState<File | null>(null);
  const isAdmin = user.permissions.includes("manage_all_departments");
  const depts = isAdmin ? ALL_DEPTS : user.departments;
  const levels = LEVELS.slice(0, LEVELS.indexOf(user.clearance) + 1);
  const [dept, setDept] = useState(depts[0] ?? "");
  const [level, setLevel] = useState("internal");
  const [msg, setMsg] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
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
    try {
      const res = await api.upload(form);
      const warnings = (res.warnings as string[]) ?? [];
      setMsg({ tone: "ok", text: `Indexed "${res.title}" – ${res.num_chunks} chunks via ${res.parser}. ${warnings.join(" ")}` });
      setFile(null);
      (e.target as HTMLFormElement).reset();
      load();
    } catch (err) {
      setMsg({ tone: "error", text: err instanceof ApiError ? err.message : "Upload failed" });
    } finally {
      setBusy(false);
    }
  };

  const remove = async (d: DocumentInfo) => {
    if (!confirm(`Delete "${d.title}" and all its chunks from the index?`)) return;
    try {
      await api.deleteDocument(d.id);
      load();
    } catch (err) {
      setMsg({ tone: "error", text: err instanceof ApiError ? err.message : "Delete failed" });
    }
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
          <button className="primary" disabled={busy || !file}>{busy ? "Indexing…" : "Upload & index"}</button>
          <span className="muted small">PDF (Docling/LlamaParse/pypdf), DOCX, XLSX, CSV, Markdown · max 25 MB</span>
        </form>
      )}
      {msg && <div className={msg.tone === "ok" ? "notice" : "error"}>{msg.text}</div>}
      <table className="table">
        <thead>
          <tr><th>Title</th><th>Department</th><th>Classification</th><th>Chunks</th><th>Parser</th><th>Size</th><th /></tr>
        </thead>
        <tbody>
          {docs.map((d) => (
            <tr key={d.id}>
              <td><strong>{d.title}</strong><div className="muted small">{d.filename}</div></td>
              <td><DeptBadge dept={d.department} /></td>
              <td><LevelBadge level={d.classification} /></td>
              <td>{d.num_chunks}</td>
              <td className="muted">{d.parser}</td>
              <td className="muted">{(d.size_bytes / 1024).toFixed(1)} KB</td>
              <td>{d.can_delete && <button className="ghost danger" onClick={() => remove(d)}>Delete</button>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
