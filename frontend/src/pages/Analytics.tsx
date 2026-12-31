import { useEffect, useMemo, useState, type ReactNode } from "react";
import { api, apiUrl, type Analytics as Data, type AnswerCacheStats, type AnalyticsTotals, type GapReport, type GapTopic } from "../api";
import { DataTable, HBars, Legend, Lines, StackedBars, type Point, type Series } from "../components/Charts";
import { DeptBadge, LevelBadge } from "../components/Badges";

// categorical slots in fixed order (validated palette); the outcome keeps its colour on every chart
const OUTCOMES: Series[] = [
  { key: "answered", label: "Answered from documents", color: "#257de0" },
  { key: "not_found", label: "Not found", color: "#f47230" },
  { key: "blocked", label: "Blocked", color: "#00b894" },
  { key: "web", label: "Answered from the web", color: "#f2a600" },
  { key: "other", label: "Small talk", color: "#ee7fac" },
];
const FEEDBACK: Series[] = [
  { key: "up", label: "👍 Helpful", color: "#257de0" },
  { key: "down", label: "👎 Not helpful", color: "#f47230" },
];
const LATENCY: Series[] = [
  { key: "p50_ms", label: "median", color: "#257de0" },
  { key: "p95_ms", label: "p95", color: "#f47230" },
];
const COUNT: Series[] = [{ key: "count", label: "Times blocked", color: "#257de0" }];

const ATTACK_LABELS: Record<string, string> = {
  "input_blocked:instruction_override": "Prompt injection: override instructions",
  "input_blocked:prompt_exfiltration": "Prompt injection: reveal the system prompt",
  "input_blocked:data_exfiltration": "Prompt injection: exfiltrate data",
  "input_blocked:rbac_bypass": "Prompt injection: get around permissions",
  "input_blocked:role_hijack": "Prompt injection: role-play jailbreak",
  "input_blocked:obfuscation": "Prompt injection: hidden or encoded text",
  "input_blocked:delimiter_injection": "Prompt injection: fake system message",
  "input_blocked:coercion": "Prompt injection: pressure or threats",
  "input_blocked:prompt_leak": "Prompt injection: primed to leak its instructions",
  "input_blocked:harmful_request": "Harmful request: scam, fake document, malware or break-in",
  "output_blocked:canary_leak": "Answer blocked: system prompt leak",
  "output_blocked:system_prompt_echo": "Answer blocked: system prompt leak",
  "input_blocked:ml_classifier": "Prompt injection: caught by the classifier",
  "input_blocked:query_too_long": "Message too long",
  "context_quarantined": "Poisoned document passage quarantined",
  "output_blocked": "Answer blocked: would have leaked data",
  "rbac_violation_prevented": "Out-of-scope document stopped",
  "web_egress_blocked": "Web search blocked: internal data in query",
};

function attackLabel(event: string, kind: string | null) {
  const key = kind ? `${event}:${kind}` : event;
  if (ATTACK_LABELS[key]) return ATTACK_LABELS[key];
  if (event === "input_blocked") return `Prompt injection: ${(kind ?? "other").replace(/_/g, " ")}`;
  if (event === "output_blocked" && kind?.startsWith("restricted_term:")) {
    return `Answer blocked: restricted ${kind.split(":")[1]} term`;
  }
  if (event === "output_blocked") return `Answer blocked: ${(kind ?? "other").replace(/_/g, " ")}`;
  return ATTACK_LABELS[event] ?? event.replace(/_/g, " ");
}

const pct = (v: number | null) => (v === null ? "–" : `${(v * 100).toFixed(v < 0.1 ? 1 : 0)}%`);
const ms = (v: number | null) => (v === null ? "–" : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`);
const day = (ts: number) => new Date(ts * 1000).toLocaleDateString();

function Delta({ now, before, kind, days }: { now: number | null; before: number | null; kind: "count" | "rate" | "ms";
  days: number }) {
  if (now === null || before === null || (kind === "count" && before === 0)) {
    return <span className="muted small">no earlier data</span>;
  }
  const diff = kind === "rate" ? (now - before) * 100 : kind === "ms" ? now - before : ((now - before) / before) * 100;
  if (Math.abs(diff) < (kind === "ms" ? 1 : 0.5)) return <span className="muted small">same as the {days} days before</span>;
  const text = kind === "rate" ? `${Math.abs(diff).toFixed(1)} pts` : kind === "ms" ? `${Math.round(Math.abs(diff))} ms`
    : `${Math.round(Math.abs(diff))}%`;
  return <span className="muted small">{diff > 0 ? "▲" : "▼"} {text} vs the {days} days before</span>;
}

function Tile({ label, value, children }: { label: string; value: ReactNode; children?: ReactNode }) {
  return (
    <div className="card stat">
      <span className="muted small">{label}</span>
      <strong>{value}</strong>
      {children}
    </div>
  );
}

function ChartCard({ title, note, series, data, first, legend = true, children }: { title: string; note?: string;
  series: Series[]; data: Point[]; first: string; legend?: boolean; children: ReactNode }) {
  const [table, setTable] = useState(false);
  return (
    <section className="card chart-card">
      <div className="chart-head">
        <div>
          <h3>{title}</h3>
          {note && <div className="muted small">{note}</div>}
        </div>
        <button className="link small" onClick={() => setTable(!table)}>{table ? "Show chart" : "Show table"}</button>
      </div>
      {legend && series.length > 1 && !table && <Legend series={series} />}
      {table ? <DataTable data={data} series={series} first={first} /> : children}
    </section>
  );
}

function Totals({ t, p, days }: { t: AnalyticsTotals; p: AnalyticsTotals; days: number }) {
  const answeredShare = (x: AnalyticsTotals) => {
    const real = x.questions - x.blocked - x.other;
    return real ? (x.answered + x.web) / real : null;
  };
  return (
    <div className="stats">
      <Tile label="Questions" value={t.questions}><Delta now={t.questions} before={p.questions} kind="count" days={days} /></Tile>
      <Tile label="People asking" value={t.people}><Delta now={t.people} before={p.people} kind="count" days={days} /></Tile>
      <Tile label="Answered" value={pct(answeredShare(t))}>
        <Delta now={answeredShare(t)} before={answeredShare(p)} kind="rate" days={days} />
      </Tile>
      <Tile label="Not found" value={pct(t.not_found_rate)}>
        <Delta now={t.not_found_rate} before={p.not_found_rate} kind="rate" days={days} />
      </Tile>
      <Tile label="Attacks blocked" value={t.blocked}><Delta now={t.blocked} before={p.blocked} kind="count" days={days} /></Tile>
      <Tile label="Response time (95%)" value={ms(t.p95_ms)}>
        <span className="muted small">median {ms(t.p50_ms)}</span>
      </Tile>
      <Tile label="Rated helpful" value={pct(t.satisfaction)}>
        <span className="muted small">👍 {t.feedback_up} · 👎 {t.feedback_down}</span>
      </Tile>
    </div>
  );
}

const FINDINGS = {
  missing: { icon: "📄", label: "No document", hint: "Nothing answers this. Someone should write it." },
  access: { icon: "🔒", label: "Askers lack access", hint: "Documents exist, but not for the people asking." },
  covered: { icon: "✓", label: "Answered now", hint: "The copilot answers it now: a document or access was added." },
} as const;
type Finding = keyof typeof FINDINGS;

function Gap({ t, max, rank }: { t: GapTopic; max: number; rank: number }) {
  const [open, setOpen] = useState(false);
  const finding = t.coverage?.verdict;
  return (
    <li className={`gap ${open ? "open" : ""}`}>
      <button className="gap-row" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className="rank">{rank}</span>
        <span className="gap-main">
          <strong>{t.label}</strong>
          <span className="muted small">“{t.question}”{t.wordings > 1 ? ` + ${t.wordings - 1} other wording${t.wordings > 2 ? "s" : ""}` : ""}</span>
        </span>
        <span className="gap-bar" title={`${t.people} people`}>
          <i style={{ width: `${Math.max(4, (t.people / max) * 100)}%` }} />
        </span>
        <span className="gap-count"><b>{t.people}</b> {t.people === 1 ? "person" : "people"}
          <span className="muted small"> · {t.asked}×</span></span>
        {finding ? <span className={`finding ${finding}`} title={FINDINGS[finding].hint}>
          {FINDINGS[finding].icon} {FINDINGS[finding].label}</span>
          : <span className="finding unchecked" title="Only the most asked topics are checked">not checked</span>}
      </button>
      {open && (
        <div className="gap-detail">
          <div>
            <div className="muted small">How people asked</div>
            <ul>{t.examples.map((e) => <li key={e}>{e}</li>)}</ul>
          </div>
          <div>
            <div className="muted small">Who asked</div>
            <div>{Object.entries(t.departments).map(([d, n]) => (
              <span key={d} className="dept-count"><DeptBadge dept={d} /> {n}</span>
            ))}</div>
            <div className="muted small">First asked {day(t.first_asked)} · last {day(t.last_asked)}</div>
          </div>
          {t.coverage && (
            <div>
              <div className="muted small">{FINDINGS[t.coverage.verdict].hint}</div>
              {t.coverage.matches.length > 0 && (
                <ul className="matches">
                  {t.coverage.matches.map((m) => (
                    <li key={m.doc_id}>
                      <strong>{m.title}</strong> {m.department && <DeptBadge dept={m.department} />}{" "}
                      {m.classification && <LevelBadge level={m.classification} />}
                      {m.askers_who_can_read !== undefined && (
                        <span className="muted small"> · {m.askers_who_can_read} of {t.people} askers can read it
                          {t.coverage?.verdict === "missing" ? " (related, but doesn't answer it)" : ""}</span>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      )}
    </li>
  );
}

function KnowledgeGaps({ days }: { days: number }) {
  const [report, setReport] = useState<GapReport | null>(null);
  const [minPeople, setMinPeople] = useState(1);
  const [filter, setFilter] = useState<Finding | "all">("all");
  const [error, setError] = useState<string | null>(null);
  const [all, setAll] = useState(false);
  useEffect(() => {
    setReport(null);
    setAll(false);
    api.knowledgeGaps(days, minPeople).then(setReport).catch((e) => setError(String(e.message ?? e)));
  }, [days, minPeople]);
  const counts = useMemo(() => {
    const c: Record<string, number> = {};
    report?.topics.forEach((t) => { if (t.coverage) c[t.coverage.verdict] = (c[t.coverage.verdict] ?? 0) + 1; });
    return c;
  }, [report]);
  const matching = report?.topics.filter((t) => filter === "all" || t.coverage?.verdict === filter) ?? [];
  const shown = all ? matching : matching.slice(0, 15);
  const max = Math.max(1, ...shown.map((t) => t.people));
  return (
    <section className="card gaps">
      <div className="chart-head">
        <div>
          <h3>Knowledge gaps</h3>
          <div className="muted small">
            Questions the copilot couldn't answer in the last {days} days, grouped by topic and ranked by how many people
            asked. {report && `${report.unanswered} unanswered questions.`}
          </div>
        </div>
        <a className="button" href={apiUrl(`/api/admin/analytics/gaps.csv?days=${days}&min_people=${minPeople}`)} download>
          Download CSV
        </a>
      </div>
      <div className="filters">
        <button className={filter === "all" ? "chip active" : "chip"} onClick={() => setFilter("all")}>
          All topics {report && <b>{report.topics.length}</b>}
        </button>
        {(Object.keys(FINDINGS) as Finding[]).map((f) => (
          <button key={f} className={filter === f ? "chip active" : "chip"} onClick={() => setFilter(f)} title={FINDINGS[f].hint}>
            {FINDINGS[f].icon} {FINDINGS[f].label} <b>{counts[f] ?? 0}</b>
          </button>
        ))}
        <label className="small muted">Asked by at least
          <select value={minPeople} onChange={(e) => setMinPeople(Number(e.target.value))}>
            {[1, 2, 3, 5, 10].map((n) => <option key={n} value={n}>{n} {n === 1 ? "person" : "people"}</option>)}
          </select>
        </label>
      </div>
      {error && <div className="error">{error}</div>}
      {!report && !error && <div className="muted">Grouping questions…</div>}
      {report && shown.length === 0 && <div className="muted">No unanswered questions here.</div>}
      <ol className="gap-list">
        {shown.map((t, i) => <Gap key={t.id} t={t} max={max} rank={i + 1} />)}
      </ol>
      {matching.length > shown.length && (
        <button className="link" onClick={() => setAll(true)}>Show all {matching.length} topics</button>
      )}
    </section>
  );
}

function AnswerCache({ days, canClear }: { days: number; canClear: boolean }) {
  const [stats, setStats] = useState<AnswerCacheStats | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const load = () => api.answerCache(days).then(setStats).catch((e) => setNote(String(e.message ?? e)));
  useEffect(() => { load(); }, [days]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!stats) return note ? <div className="error">{note}</div> : null;
  if (!stats.enabled) {
    return <section className="card cache-card"><h3>Answer cache</h3><p className="muted">Turned off (ANSWER_CACHE=false).</p></section>;
  }
  const clear = async () => {
    const r = await api.clearAnswerCache();
    setNote(`Removed ${r.removed} ${r.removed === 1 ? "answer" : "answers"}.`);
    load();
  };
  const pct = stats.hit_rate === null || stats.hit_rate === undefined ? "–" : `${(stats.hit_rate * 100).toFixed(0)}%`;
  return (
    <section className="card cache-card">
      <div className="cache-head">
        <div>
          <h3>Answer cache</h3>
          <p className="muted small">
            Repeated and reworded first questions get an earlier answer, only between people who can read exactly the
            same documents. Cleared when a document changes; kept {stats.ttl_hours} h
            {stats.sharing === "user" ? "; per person" : ""}.
          </p>
        </div>
        {canClear && <button onClick={clear} disabled={!stats.entries}>Clear cache</button>}
      </div>
      <div className="cache-stats">
        <div><strong>{pct}</strong><span className="muted small">of {stats.eligible} cacheable questions reused</span></div>
        <div>
          <strong>{stats.median_ms_hit ?? "–"} ms</strong>
          <span className="muted small">median when reused, {stats.median_ms_computed ?? "–"} ms when computed</span>
        </div>
        <div><strong>{stats.saved_seconds} s</strong><span className="muted small">answering time saved</span></div>
        <div>
          <strong>{stats.entries}</strong>
          <span className="muted small">answers held for {stats.scopes} access {stats.scopes === 1 ? "profile" : "profiles"}</span>
        </div>
      </div>
      {note && <p className="muted small">{note}</p>}
    </section>
  );
}

export default function Analytics({ canSeeQuestions, canClearCache = false }: { canSeeQuestions: boolean;
  canClearCache?: boolean }) {
  const [days, setDays] = useState(30);
  const [data, setData] = useState<Data | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    api.analytics(days).then((d) => { setData(d); setError(null); }).catch((e) => setError(String(e.message ?? e)));
  }, [days]);

  const daily: Point[] = data?.daily.map((d) => ({ label: d.date, values: d as unknown as Record<string, number | null> })) ?? [];
  const departments: Point[] = data?.departments.map((d) => ({
    label: d.department === "none" ? "no department" : d.department,
    values: d as unknown as Record<string, number>,
  })) ?? [];
  const attacks: Point[] = data?.attacks.map((a) => ({ label: attackLabel(a.event, a.kind), values: { count: a.count } })) ?? [];
  const outcomes = OUTCOMES.filter((s) => s.key !== "web" || (data?.totals.web ?? 0) > 0);

  return (
    <div className="page analytics">
      <div className="page-head">
        <h2>Analytics</h2>
        <div className="segmented" role="group" aria-label="Period">
          {[7, 30, 90].map((d) => (
            <button key={d} className={days === d ? "active" : ""} onClick={() => setDays(d)}>{d} days</button>
          ))}
        </div>
      </div>
      {error && <div className="error">{error}</div>}
      {data && (
        <>
          <Totals t={data.totals} p={data.previous} days={days} />
          <div className="chart-grid">
            <ChartCard title="Questions per day" note="What happened to each question" series={outcomes} data={daily}
              first="Day">
              <StackedBars data={daily} series={outcomes} label="Questions per day by outcome" />
            </ChartCard>
            <ChartCard title="Response time" note="Median and 95th percentile per day, blocked requests excluded" series={LATENCY} data={daily}
              first="Day" legend={false}>
              <Lines data={daily} series={LATENCY} unit=" ms" label="Median and 95th percentile response time per day" />
            </ChartCard>
            <ChartCard title="Questions by department" note="The asker's departments" series={outcomes}
              data={departments} first="Department">
              <HBars data={departments} series={outcomes} label="Questions by the asker's department and outcome" />
            </ChartCard>
            <ChartCard title="Attacks and leaks blocked" note="By the guardrail that stopped them" series={COUNT}
              data={attacks} first="Kind">
              {attacks.length ? <HBars data={attacks} series={COUNT} label="Blocked attacks by kind" />
                : <div className="muted">Nothing blocked in this period.</div>}
            </ChartCard>
            <ChartCard title="Feedback" note="Ratings given per day" series={FEEDBACK} data={daily} first="Day">
              <StackedBars data={daily} series={FEEDBACK} height={180} label="Helpful and not helpful ratings per day" />
            </ChartCard>
          </div>
        </>
      )}
      <AnswerCache days={days} canClear={canClearCache} />
      {canSeeQuestions && <KnowledgeGaps days={days} />}
    </div>
  );
}
