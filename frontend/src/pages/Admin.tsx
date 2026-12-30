import { useEffect, useState } from "react";
import { api, type AuditChain, type AuditEntry, type Stats } from "../api";

const EVENT_TYPES = [
  "", "chat", "login", "login_failed", "security.input_blocked", "security.output_blocked",
  "security.context_quarantined", "security.web_egress_blocked", "authorization_denied", "document_upload",
  "document_delete",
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

  useEffect(() => {
    api.stats().then(setStats).catch(() => setStats(null));
    api.verifyAudit().then(setChain).catch(() => setChain(null));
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
