import { useEffect, useState, type FormEvent } from "react";
import { api, ApiError, apiUrl, session, type PublicConfig, type User } from "../api";

// The callback sends back a fixed code, never the identity provider's own text (no reflected content).
const SSO_ERRORS: Record<string, string> = {
  cancelled: "Sign-in was cancelled.",
  expired: "The sign-in expired or was already used. Please try again.",
  failed: "Single sign-on failed. Please try again, or contact your administrator.",
  no_access: "Your account isn't in a group that can use the copilot. Ask your administrator for access.",
  account_exists: "An account with your email already exists. Ask an administrator to link it to single sign-on.",
  email_unverified: "Your email address isn't verified at your identity provider.",
  disabled: "Your account is disabled.",
  unavailable: "The identity provider can't be reached right now. Please try again later.",
  rate_limited: "Too many sign-in attempts. Wait a minute and try again.",
};

function ssoErrorFromUrl(): string | null {
  const code = new URLSearchParams(window.location.search).get("sso_error");
  return code ? (SSO_ERRORS[code] ?? SSO_ERRORS.failed) : null;
}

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
  const [ssoError] = useState<string | null>(ssoErrorFromUrl);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const sso = config?.auth?.sso ?? null;
  const passwordMode = config?.auth?.password_login ?? "enabled";

  useEffect(() => {
    // keep the message on screen, but not in the address bar (or in a bookmark)
    const params = new URLSearchParams(window.location.search);
    if (!params.has("sso_error")) return;
    params.delete("sso_error");
    const rest = params.toString();
    window.history.replaceState(null, "", window.location.pathname + (rest ? `?${rest}` : "") + window.location.hash);
  }, []);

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

  function passwordForm() {
    return (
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
    );
  }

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
        {sso && (
          <a className="button primary sso-button" href={apiUrl(sso.login_url)}>Sign in with {sso.provider}</a>
        )}
        {ssoError && <div className="error" role="alert">{ssoError}</div>}
        {passwordMode === "enabled" && (
          <>
            {sso && <div className="divider">or with a password</div>}
            {passwordForm()}
          </>
        )}
        {passwordMode === "admins_only" && (
          <details className="break-glass" open={!sso}>
            <summary>Administrator sign-in with a password</summary>
            {passwordForm()}
          </details>
        )}
        {passwordMode === "enabled" && <div className="demo">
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
        </div>}
        {config && (
          <div className="muted small footer-note">
            LLM: {config.llm} · Embeddings: {config.embedder} · {config.vector_store} · v{config.version}
          </div>
        )}
      </div>
    </div>
  );
}
