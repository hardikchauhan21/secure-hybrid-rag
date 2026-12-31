import { useEffect, useState } from "react";
import {
  api,
  apiUrl,
  FEEDBACK_REASONS,
  type Diagnosis,
  type Expected,
  type FeedbackItem,
  type FeedbackQueue,
  type FeedbackSummary,
  type ReviewStatus,
  type ReviewUpdate,
} from "../api";
import { DeptBadge, LevelBadge } from "../components/Badges";

const VERDICTS: Record<Diagnosis["verdict"], string> = {
  answer_step: "Search found it; the answer step missed",
  answerable: "The user could read a matching document",
  access: "Only documents the user can't read match",
  content_gap: "No document covers it",
  unknown_user: "Account no longer exists",
  unavailable: "Question no longer stored",
};

function Bar({ label, value, total }: { label: string; value: number; total: number }) {
  return (
    <div className="bar">
      <span title={label}>{label}</span>
      <div className="track"><div className="fill" style={{ width: `${total ? (value / total) * 100 : 0}%` }} /></div>
      <span className="muted small">{value}</span>
    </div>
  );
}

function Summary({ s }: { s: FeedbackSummary }) {
  const reasonTotal = Object.values(s.reasons).reduce((a, b) => a + b, 0);
  const docMax = Math.max(1, ...s.documents.map((d) => d.down));
  const types = Object.entries(s.by_answer_type).sort((a, b) => b[1].down - a[1].down);
  return (
    <div className="cards">
      <div className="card stat">
        <span className="muted small">Helpful, last {s.days} days</span>
        <strong>{s.satisfaction === null ? "–" : `${Math.round(s.satisfaction * 100)}%`}</strong>
        <span className="muted small">👍 {s.up} · 👎 {s.down}</span>
      </div>
      <div className="card wide">
        <span className="muted small">What went wrong (users' reasons)</span>
        {reasonTotal === 0 && <span className="muted small">No 👎 yet</span>}
        {Object.entries(s.reasons).map(([r, n]) => (
          <Bar key={r} label={FEEDBACK_REASONS[r as keyof typeof FEEDBACK_REASONS] ?? "no reason given"} value={n}
            total={reasonTotal} />
        ))}
      </div>
      <div className="card wide">
        <span className="muted small">Documents behind 👎 answers</span>
        {s.documents.length === 0 && <span className="muted small">None cited</span>}
        {s.documents.map((d) => <Bar key={d.title} label={d.title} value={d.down} total={docMax} />)}
      </div>
      <div className="card wide">
        <span className="muted small">👎 share by answer type</span>
        {types.map(([t, v]) => <Bar key={t} label={t} value={v.down} total={v.up + v.down} />)}
      </div>
    </div>
  );
}

function DiagnosisView({ d, onUse, causes }: { d: Diagnosis; onUse: (c: string) => void; causes: Record<string, string> }) {
  return (
    <div className={`diagnosis verdict-${d.verdict}`}>
      <strong>{VERDICTS[d.verdict]}</strong>
      <p className="small">{d.explanation}</p>
      {d.suggested_root_cause && (
        <button type="button" className="link" onClick={() => onUse(d.suggested_root_cause!)}>
          Use as root cause: {causes[d.suggested_root_cause]}
        </button>
      )}
      {d.all_matches && d.all_matches.length > 0 && (
        <table className="table compact">
          <thead><tr><th>Matching document (any access)</th><th>Label</th><th>Relevance</th><th>User can read</th></tr></thead>
          <tbody>
            {d.all_matches.map((m, i) => (
              <tr key={i}>
                <td>{m.title}{m.quarantined && <span className="pill subtle"> quarantined</span>}
                  {m.snippet && <div className="muted small clamp">{m.snippet}</div>}</td>
                <td><DeptBadge dept={m.department} /> <LevelBadge level={m.classification as never} /></td>
                <td>{m.relevance.toFixed(2)}</td>
                <td>{m.readable_by_asker ? "yes" : <span className="denied">no</span>}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function ReviewPanel({ item, causes, onSaved }: {
  item: FeedbackItem;
  causes: Record<string, string>;
  onSaved: (updated: FeedbackItem) => void;
}) {
  const [rootCause, setRootCause] = useState(item.root_cause ?? "");
  const [note, setNote] = useState(item.review_note ?? "");
  const [expect, setExpect] = useState<Expected["expect"] | "">(item.expected?.expect ?? "");
  const [facts, setFacts] = useState((item.expected?.keywords ?? []).join(", "));
  const [source, setSource] = useState(item.expected?.source ?? "");
  const [addToEval, setAddToEval] = useState(item.add_to_eval);
  const [diagnosis, setDiagnosis] = useState<Diagnosis | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const sources = [...new Set([
    ...item.citations.map((c) => c.filename),
    ...(diagnosis?.all_matches ?? []).map((m) => m.filename),
  ].filter((f): f is string => Boolean(f)))];

  const diagnose = async () => {
    setBusy(true);
    setError(null);
    try {
      setDiagnosis(await api.diagnoseFeedback(item.id));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const save = async (status?: ReviewStatus) => {
    const body: ReviewUpdate = { root_cause: rootCause || null, review_note: note.trim() || null,
      add_to_eval: addToEval };
    if (status) body.status = status;
    if (expect) {
      body.expected = { expect, keywords: facts.split(",").map((f) => f.trim()).filter(Boolean),
        source: source.trim() || null };
    } else {
      body.expected = null;
    }
    setBusy(true);
    setError(null);
    try {
      onSaved(await api.reviewFeedback(item.id, body));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="review-panel">
      <div className="review-grid">
        <label>Root cause
          <select value={rootCause} onChange={(e) => setRootCause(e.target.value)}>
            <option value="">Not decided</option>
            {Object.entries(causes).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
        </label>
        <label>Note
          <textarea rows={2} maxLength={2000} value={note} onChange={(e) => setNote(e.target.value)}
            placeholder="What was wrong, what was changed" />
        </label>
      </div>
      <div className="row-actions">
        <button type="button" onClick={diagnose} disabled={busy}
          title="Search the question again with the user's access and with full access">Diagnose</button>
      </div>
      {diagnosis && <DiagnosisView d={diagnosis} causes={causes} onUse={setRootCause} />}
      <fieldset className="expected">
        <legend className="small">Regression case: what should the copilot do?</legend>
        <div className="chips">
          {([["", "Not set"], ["answer", "Answer with these facts"], ["not_found", "Say \"not found\""]] as const).map(
            ([v, label]) => (
              <button key={v} type="button" className={expect === v ? "chip on" : "chip"} onClick={() => setExpect(v)}>
                {label}
              </button>
            ),
          )}
        </div>
        {expect && (
          <div className="review-grid">
            <label>{expect === "answer" ? "Facts the answer must contain" : "Facts it must not contain"}
              <input value={facts} onChange={(e) => setFacts(e.target.value)} placeholder="comma-separated, e.g. 20 days" />
            </label>
            <label>Source document{expect === "not_found" ? " (optional)" : ""}
              <input list={`src-${item.id}`} value={source} onChange={(e) => setSource(e.target.value)}
                placeholder="file name, e.g. employee_handbook.md" />
              <datalist id={`src-${item.id}`}>{sources.map((s) => <option key={s} value={s} />)}</datalist>
            </label>
          </div>
        )}
        <label className="check">
          <input type="checkbox" checked={addToEval} onChange={(e) => setAddToEval(e.target.checked)} />
          Add to the regression set (exported for <code>scripts/evaluate.py --cases</code>)
        </label>
      </fieldset>
      {error && <div className="error">{error}</div>}
      <div className="row-actions">
        <button type="button" className="primary" disabled={busy} onClick={() => save("resolved")}>Resolve</button>
        <button type="button" disabled={busy} onClick={() => save("dismissed")}>Dismiss</button>
        <button type="button" disabled={busy} onClick={() => save()}>Save</button>
        {item.status !== "open" && (
          <button type="button" className="ghost" disabled={busy} onClick={() => save("open")}>Reopen</button>
        )}
      </div>
    </div>
  );
}

function ItemCard({ item, causes, onSaved }: {
  item: FeedbackItem;
  causes: Record<string, string>;
  onSaved: (updated: FeedbackItem) => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <div className={`card feedback-item status-${item.status}`}>
      <div className="item-head">
        <span className="rating">{item.rating > 0 ? "👍" : "👎"}</span>
        {item.reason && <span className="pill">{FEEDBACK_REASONS[item.reason]}</span>}
        <span className={`pill subtle status`}>{item.status}</span>
        {item.root_cause && <span className="pill subtle">{causes[item.root_cause] ?? item.root_cause}</span>}
        {item.add_to_eval && <span className="pill subtle" title="Exported as a regression case">regression case</span>}
        <span className="muted small grow">
          {item.user.name ?? item.user.email} · {new Date(item.created_at * 1000).toLocaleString()}
        </span>
        <button type="button" className="link" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
          {open ? "Close" : "Review"}
        </button>
      </div>
      <div className="qa">
        <div className="q"><strong>Q:</strong> {item.question}</div>
        {item.understood_as && <div className="muted small">searched as: {item.understood_as}</div>}
        <div className={open ? "a" : "a clamp"}><strong>A:</strong> {item.answer}</div>
        {item.comment && <blockquote>“{item.comment}”</blockquote>}
      </div>
      <div className="meta">
        {item.route && <span className={`pill route-${item.route}`}>{item.route}</span>}
        {item.mode && <span className="pill subtle">{item.mode}</span>}
        {typeof item.grounding === "number" && (
          <span className="pill subtle">grounding {(item.grounding * 100).toFixed(0)}%</span>
        )}
        {item.events.map((e) => <span key={e} className="pill subtle">{e}</span>)}
        {item.citations.map((c, i) => (
          <span key={i} className="small source-ref">
            [{i + 1}] {c.title ?? c.url}{c.department && <> <DeptBadge dept={c.department} /></>}
          </span>
        ))}
        {item.citations.length === 0 && <span className="muted small">no sources cited</span>}
      </div>
      {item.reviewed_by && (
        <div className="muted small">
          Reviewed by {item.reviewed_by}{item.reviewed_at ? ` · ${new Date(item.reviewed_at * 1000).toLocaleString()}` : ""}
          {item.review_note && <> · “{item.review_note}”</>}
        </div>
      )}
      {open && <ReviewPanel item={item} causes={causes} onSaved={(u) => { onSaved(u); setOpen(false); }} />}
    </div>
  );
}

export default function Feedback() {
  const [status, setStatus] = useState<ReviewStatus | "all">("open");
  const [rating, setRating] = useState<"down" | "up" | "all">("down");
  const [queue, setQueue] = useState<FeedbackQueue | null>(null);
  const [summary, setSummary] = useState<FeedbackSummary | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = () => {
    api.feedbackQueue(status, rating).then(setQueue).catch((e) => setError(String(e)));
    api.feedbackSummary().then(setSummary).catch(() => setSummary(null));
  };
  useEffect(load, [status, rating]);

  const counts = queue?.counts[rating === "up" ? "up" : "down"] ?? {};
  const onSaved = (u: FeedbackItem) => {
    setQueue((q) => q && {
      ...q,
      items: q.items.flatMap((i) => (i.id !== u.id ? [i] : status === "all" || status === u.status ? [u] : [])),
    });
    api.feedbackSummary().then(setSummary).catch(() => {});
    api.feedbackQueue(status, rating).then((q) => setQueue((cur) => (cur ? { ...cur, counts: q.counts } : q)))
      .catch(() => {});
  };

  return (
    <div className="page">
      <div className="page-head">
        <h2>Feedback review</h2>
        <a className="button" href={apiUrl("/api/admin/feedback/export")} download
          title="Reviewed items marked as regression cases, as JSON lines for scripts/evaluate.py --cases">
          Export regression cases
        </a>
      </div>
      {summary && <Summary s={summary} />}
      <div className="filters">
        <select value={status} onChange={(e) => setStatus(e.target.value as ReviewStatus | "all")} aria-label="Status">
          {(["open", "resolved", "dismissed", "all"] as const).map((s) => (
            <option key={s} value={s}>
              {s}{s !== "all" ? ` (${counts[s] ?? 0})` : ""}
            </option>
          ))}
        </select>
        <select value={rating} onChange={(e) => setRating(e.target.value as "down" | "up" | "all")} aria-label="Rating">
          <option value="down">👎 unhelpful</option>
          <option value="up">👍 helpful</option>
          <option value="all">all ratings</option>
        </select>
      </div>
      {error && <div className="error">{error}</div>}
      {queue && queue.items.length === 0 && <p className="muted">Nothing here. 🎉</p>}
      <div className="feedback-list">
        {queue?.items.map((item) => (
          <ItemCard key={item.id} item={item} causes={queue.root_causes} onSaved={onSaved} />
        ))}
      </div>
    </div>
  );
}
