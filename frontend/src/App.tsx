import { useCallback, useEffect, useState } from "react";
import { api, apiUrl, session, setUnauthorizedHandler, type PublicConfig, type User } from "./api";
import Login from "./pages/Login";
import Chat from "./pages/Chat";
import Documents from "./pages/Documents";
import Admin from "./pages/Admin";
import Feedback from "./pages/Feedback";
import Privacy from "./pages/Privacy";
import Sync from "./pages/Sync";
import Access from "./pages/Access";
import Analytics from "./pages/Analytics";
import { DeptBadge, LevelBadge } from "./components/Badges";

type Page = "chat" | "documents" | "admin" | "feedback" | "access" | "analytics" | "sync" | "privacy";

export default function App() {
  const [user, setUser] = useState<User | null>(null);
  const [config, setConfig] = useState<PublicConfig | null>(null);
  const [page, setPage] = useState<Page>("chat");
  const [booting, setBooting] = useState(true);
  const [pendingReviews, setPendingReviews] = useState(0);
  const accessEnabled = config?.access_requests ?? false;
  const canApprove = Boolean(user?.permissions.includes("approve_access"));

  useEffect(() => {
    if (!user || !accessEnabled || !canApprove) return setPendingReviews(0);
    api.accessOverview().then((o) => setPendingReviews(o.pending_reviews)).catch(() => {});
  }, [user?.user_id, accessEnabled, canApprove]);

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
  // grants change while signed in (approved, revoked, expired): re-read the user and the approver's queue size
  const refreshAccess = () => {
    api.me().then(setUser).catch(() => {});
    if (canApprove) api.accessOverview().then((o) => setPendingReviews(o.pending_reviews)).catch(() => {});
  };

  const canReview = user.permissions.includes("review_feedback");
  const canSync = user.permissions.includes("manage_all_departments");
  const canPrivacy = user.permissions.includes("manage_privacy");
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
          {accessEnabled && (
            <button className={page === "access" ? "active" : ""} onClick={() => setPage("access")}>
              Access{pendingReviews > 0 && <span className="count" title="requests waiting for you">{pendingReviews}</span>}
            </button>
          )}
          {canAudit && (
            <button className={page === "analytics" ? "active" : ""} onClick={() => setPage("analytics")}>
              Analytics
            </button>
          )}
          {canSync && (
            <button className={page === "sync" ? "active" : ""} onClick={() => setPage("sync")}>Sync</button>
          )}
          {canPrivacy && (
            <button className={page === "privacy" ? "active" : ""} onClick={() => setPage("privacy")}>Privacy</button>
          )}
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
              <span className="role">{user.role === "dpo" ? "data protection officer" : user.role}</span> · <LevelBadge level={user.clearance} />{" "}
              {user.departments.map((d) => (
                <DeptBadge key={d} dept={d} />
              ))}
              {(user.grants ?? []).map((g) => (
                <span key={g.department} className="badge temp" title={`temporary access up to ${g.classification}`}>
                  {g.department} ⏱
                </span>
              ))}
            </div>
          </div>
          <a className="link my-data" href={apiUrl("/api/privacy/me/export")} download
            title="Download everything stored about you">My data</a>
          <button className="ghost" onClick={logout}>Sign out</button>
        </div>
      </header>
      <main className="content">
        {page === "chat" && <Chat user={user} onRequestAccess={accessEnabled ? () => setPage("access") : undefined} />}
        {page === "documents" && <Documents user={user} />}
        {page === "admin" && canAudit && <Admin />}
        {page === "analytics" && canAudit && <Analytics canSeeQuestions={canReview} canClearCache={canSync} />}
        {page === "feedback" && canReview && <Feedback />}
        {page === "sync" && canSync && <Sync />}
        {page === "privacy" && canPrivacy && <Privacy me={user.user_id} />}
        {page === "access" && accessEnabled && <Access onChange={refreshAccess} />}
      </main>
    </div>
  );
}
