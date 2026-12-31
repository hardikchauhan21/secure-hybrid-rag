import { useEffect, useState } from "react";
import { api, type AdminUser, type AuditAnchors, type AuditChain, type AuditEntry, type Stats } from "../api";
import { DeptBadge, LevelBadge } from "../components/Badges";

const EVENT_TYPES = [
  "", "chat", "login", "login_failed", "login_denied", "sso_login", "sso_login_failed", "sso_access_changed",
  "security.input_blocked", "security.output_blocked", "security.context_quarantined",
  "security.web_egress_blocked", "authorization_denied", "document_upload", "document_delete",
];

function Bar({ label, value, total }: { label: string; value: number; total: number }) {
  const pct = total ? (value / total) * 100 : 0;
  return (
    <div className="bar">
      <span>{label}</span>
      <div className="track"><div className="fill" style={{ width: `${pct}%` }} /></div>
      <span className="muted small">{value}</span>
    </div>
  );
}

export default function Admin() {
  const [stats, setStats] = useState<Stats | null>(null);
  const [audit, setAudit] = useState<AuditEntry[]>([]);
  const [eventType, setEventType] = useState("");
  const [blockedOnly, setBlockedOnly] = useState(false);
  const [open, setOpen] = useState<number | null>(null);
  const [chain, setChain] = useState<AuditChain | null>(null);
  const [anchors, setAnchors] = useState<AuditAnchors | null>(null);
  const [users, setUsers] = useState<AdminUser[]>([]);

  useEffect(() => {
    api.stats().then(setStats).catch(() => setStats(null));
    api.verifyAudit().then(setChain).catch(() => setChain(null));
    api.auditAnchors().then(setAnchors).catch(() => setAnchors(null));
    api.users().then(setUsers).catch(() => setUsers([]));
  }, []);
  useEffect(() => {
    api.audit({ event_type: eventType || undefined, blocked: blockedOnly ? true : undefined, limit: 200 })
      .then(setAudit)
      .catch(() => setAudit([]));
  }, [eventType, blockedOnly]);

  const routeTotal = stats ? Object.values(stats.routes).reduce((a, b) => a + b, 0) : 0;
  const securityEvents = stats
    ? Object.entries(stats.events).filter(([k]) => k.startsWith("security.") || k.includes("denied") || k.includes("failed"))
    : [];

  return (
    <div className="page">
      <h2>Security &amp; audit</h2>
      {stats && (
        <div className="cards">
          <div className="card stat"><span className="muted small">Chat requests</span><strong>{stats.chat_requests}</strong></div>
          <div className="card stat"><span className="muted small">Blocked</span>
            <strong>{stats.blocked_requests}</strong>
            <span className="muted small">
              {stats.chat_requests ? ((stats.blocked_requests / stats.chat_requests) * 100).toFixed(1) : 0}%
            </span>
          </div>
          <div className="card stat"><span className="muted small">Avg latency</span><strong>{stats.avg_latency_ms} ms</strong></div>
          <div className="card stat"><span className="muted small">Index</span>
            <strong>{stats.documents} docs</strong><span className="muted small">{stats.indexed_chunks} chunks</span>
          </div>
          {chain && (
            <div className="card stat" title="Each audit row is HMAC-chained to the previous one; any edit or deletion breaks the chain.">
              <span className="muted small">Audit log integrity</span>
              <strong className={chain.valid ? "ok" : "bad"}>{chain.valid ? "✓ Verified" : "✗ Tampered"}</strong>
              <span className="muted small">
                {chain.valid ? `${chain.checked} chained rows` : `first broken row #${chain.first_invalid_id}`}
              </span>
            </div>
          )}
          {anchors?.configured && (
            <div className="card stat"
                 title="The chain head is written hourly to write-once (Object Lock) storage: a rewritten chain no longer matches.">
              <span className="muted small">Write-once anchors</span>
              <strong className={anchors.valid ? "ok" : "bad"}>{anchors.valid ? "✓ Match" : "✗ Mismatch"}</strong>
              <span className="muted small">
                {anchors.valid
                  ? `${anchors.matched} matched${anchors.pruned ? `, ${anchors.pruned} pruned` : ""}${
                      anchors.latest ? ` · through row #${anchors.latest.through_id}` : ""}`
                  : `${anchors.mismatched?.length ?? 0} rewritten, ${anchors.missing?.length ?? 0} missing, ${
                      anchors.unlocked?.length ?? 0} unlocked`}
              </span>
            </div>
          )}
          <div className="card stat"><span className="muted small">Feedback</span>
            <strong>👍 {stats.feedback.up} · 👎 {stats.feedback.down}</strong>
          </div>
          <div className="card wide">
            <span className="muted small">Routing</span>
            {Object.entries(stats.routes).map(([r, n]) => <Bar key={r} label={r} value={n} total={routeTotal} />)}
          </div>
          <div className="card wide">
            <span className="muted small">Security events</span>
            {securityEvents.length === 0 && <div className="muted small">none yet</div>}
            {securityEvents.map(([k, n]) => <Bar key={k} label={k.replace("security.", "")} value={n}
              total={Math.max(...securityEvents.map(([, v]) => v))} />)}
          </div>
        </div>
      )}
      {users.length > 0 && (
        <>
          <h3>People and access</h3>
          <table className="table">
            <thead><tr><th>User</th><th>Role</th><th>Clearance</th><th>Departments</th><th>Sign-in</th></tr></thead>
            <tbody>
              {users.map((u) => (
                <tr key={u.user_id} className={u.is_active ? "" : "muted"}>
                  <td><strong>{u.name}</strong><div className="muted small">{u.email}</div></td>
                  <td>{u.role}{!u.is_active && " (disabled)"}</td>
                  <td><LevelBadge level={u.clearance} /></td>
                  <td>
                    {u.role === "admin" ? (
                      <span className="muted small">all (admin)</span>
                    ) : u.departments.length ? (
                      u.departments.map((d) => <DeptBadge key={d} dept={d} />)
                    ) : (
                      <span className="muted small">company-wide only</span>
                    )}
                  </td>
                  <td>
                    {u.sso ? (
                      <span title={`Access comes from these identity-provider groups: ${u.sso_groups.join(", ")}`}>
                        <span className="sso-tag">SSO</span>{" "}
                        <span className="muted small">
                          {u.sso_groups.join(", ")}
                          {u.last_sso_login && ` · ${new Date(u.last_sso_login * 1000).toLocaleDateString()}`}
                        </span>
                      </span>
                    ) : (
                      <span className="muted small">password</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      <div className="filters">
        <select value={eventType} onChange={(e) => setEventType(e.target.value)}>
          {EVENT_TYPES.map((t) => <option key={t} value={t}>{t || "all events"}</option>)}
        </select>
        <label className="toggle"><input type="checkbox" checked={blockedOnly}
          onChange={(e) => setBlockedOnly(e.target.checked)} /> blocked only</label>
      </div>
      <table className="table audit">
        <thead><tr><th>Time</th><th>User</th><th>Event</th><th>Query / details</th><th>Route</th><th>Latency</th></tr></thead>
        <tbody>
          {audit.map((a) => (
            <tr key={a.id} className={a.blocked ? "row-blocked" : ""} onClick={() => setOpen(open === a.id ? null : a.id)}>
              <td className="muted small">{new Date(a.ts * 1000).toLocaleString()}</td>
              <td>{a.user_email ?? "–"}</td>
              <td><span className={`sev sev-${a.severity}`}>{a.event_type}</span></td>
              <td>
                {a.query ?? <span className="muted">{a.reasons.join(", ")}</span>}
                {open === a.id && <pre className="details">{JSON.stringify(a.details, null, 2)}</pre>}
              </td>
              <td>{a.route ?? ""}</td>
              <td className="muted">{a.latency_ms ? `${a.latency_ms.toFixed(0)} ms` : ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
