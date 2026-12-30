import { useState, type FormEvent } from "react";
import { api, ApiError, session, type PublicConfig, type User } from "../api";

const DEMO = [
  { email: "admin@helix.example", who: "Ada · Admin", note: "All departments, restricted clearance, audit log" },
  { email: "alice@helix.example", who: "Alice · Finance manager", note: "Finance confidential (Q3 report, budget)" },
  { email: "bob@helix.example", who: "Bob · HR manager", note: "HR restricted (salary bands, records)" },
  { email: "carol@helix.example", who: "Carol · Engineer", note: "Engineering internal (runbooks)" },
  { email: "dave@helix.example", who: "Dave · Sales", note: "Sales confidential (pipeline)" },
  { email: "erin@helix.example", who: "Erin · Intern", note: "Company-wide documents only" },
];

export default function Login({ config, onLogin }: { config: PublicConfig | null; onLogin: (u: User) => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (e?: FormEvent, override?: { email: string; password: string }) => {
    e?.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const creds = override ?? { email, password };
      const res = await api.login(creds.email, creds.password);
      session.setCsrf(res.csrf_token);
      onLogin(res.user);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Cannot reach the server");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="login">
      <div className="login-card">
        <div className="brand big">
          <span className="logo">H</span>
          <div>
            <h1>Helix Copilot</h1>
            <p className="muted">Agentic RAG over internal knowledge · RBAC · Guardrails</p>
          </div>
        </div>
        <form onSubmit={submit}>
          <label>
            Email
            <input value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="username" required />
          </label>
          <label>
            Password
            <input type="password" value={password} onChange={(e) => setPassword(e.target.value)}
              autoComplete="current-password" required />
          </label>
          {error && <div className="error">{error}</div>}
          <button className="primary" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
        </form>
        <div className="demo">
          <div className="muted small">Demo personas (password <code>demo1234</code>) – each sees different data:</div>
          <div className="demo-grid">
            {DEMO.map((d) => (
              <button key={d.email} className="demo-user" disabled={busy}
                onClick={() => submit(undefined, { email: d.email, password: "demo1234" })}>
                <strong>{d.who}</strong>
                <span className="small muted">{d.note}</span>
              </button>
            ))}
          </div>
        </div>
        {config && (
          <div className="muted small footer-note">
            LLM: {config.llm} · Embeddings: {config.embedder} · {config.vector_store} · v{config.version}
          </div>
        )}
      </div>
    </div>
  );
}
