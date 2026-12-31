import { useCallback, useEffect, useState } from "react";
import { api, session, setUnauthorizedHandler, type PublicConfig, type User } from "./api";
import Login from "./pages/Login";
import Chat from "./pages/Chat";
import Documents from "./pages/Documents";
import Admin from "./pages/Admin";
import Feedback from "./pages/Feedback";
import { DeptBadge, LevelBadge } from "./components/Badges";

type Page = "chat" | "documents" | "admin" | "feedback";

export default function App() {
  const [user, setUser] = useState<User | null>(null);
  const [config, setConfig] = useState<PublicConfig | null>(null);
  const [page, setPage] = useState<Page>("chat");
  const [booting, setBooting] = useState(true);

  const signOut = useCallback(() => {
    session.clear();
    setUser(null);
    setPage("chat");
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(signOut);
    api.config().then(setConfig).catch(() => setConfig(null));
    api
      .restore()
      .then((res) => {
        session.setCsrf(res.csrf_token);
        setUser(res.authenticated ? res.user : null);
      })
      .catch(() => session.clear())
      .finally(() => setBooting(false));
  }, [signOut]);

  if (booting) return <div className="center muted">Loading…</div>;
  if (!user) return <Login config={config} onLogin={setUser} />;

  const canAudit = user.permissions.includes("view_audit");

  const canReview = user.permissions.includes("review_feedback");
  const logout = async () => {
    let idpLogout: string | null = null;
    try {
      idpLogout = (await api.logout()).logout_url;
    } catch {
      /* the session is gone locally either way */
    } finally {
      signOut();
    }
    // after single sign-on, end the identity provider's session too, or the next sign-in is automatic
    if (idpLogout) window.location.assign(idpLogout);
  };

  return (
    <div className="shell">
      <header className="topbar">
        <div className="brand">
          <span className="logo">H</span>
          <div>
            <strong>Helix Copilot</strong>
            <div className="muted small">Enterprise Agentic RAG</div>
          </div>
        </div>
        <nav className="tabs">
          <button className={page === "chat" ? "active" : ""} onClick={() => setPage("chat")}>Chat</button>
          <button className={page === "documents" ? "active" : ""} onClick={() => setPage("documents")}>
            Documents
          </button>
          {canAudit && (
            <button className={page === "admin" ? "active" : ""} onClick={() => setPage("admin")}>
              Security &amp; Audit
            </button>
          )}
          {canReview && (
            <button className={page === "feedback" ? "active" : ""} onClick={() => setPage("feedback")}>
              Feedback
            </button>
          )}
        </nav>
        <div className="userbox">
          {config && (
            <span className="pill subtle" title={`${config.embedder} · ${config.vector_store} · web: ${config.web_search}`}>
              {config.llm}
            </span>
          )}
          <div className="user">
            <strong>{user.name}</strong>
            <div className="small">
              <span className="role">{user.role}</span> · <LevelBadge level={user.clearance} />{" "}
              {user.departments.map((d) => (
                <DeptBadge key={d} dept={d} />
              ))}
            </div>
          </div>
          <button className="ghost" onClick={logout}>Sign out</button>
        </div>
      </header>
      <main className="content">
        {page === "chat" && <Chat user={user} />}
        {page === "documents" && <Documents user={user} />}
        {page === "admin" && canAudit && <Admin />}
        {page === "feedback" && canReview && <Feedback />}
      </main>
    </div>
  );
}
