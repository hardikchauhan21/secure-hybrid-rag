import type { TraceStep } from "../api";

const NODE_LABEL: Record<string, string> = {
  input_guard: "Input guardrails",
  refuse: "Refused",
  contextualize: "Resolve follow-up",
  route: "Route query",
  retrieve: "RBAC hybrid retrieval",
  rewrite: "Rewrite query",
  web_search: "Web search",
  generate: "Generate answer",
  direct_answer: "Direct reply",
  output_guard: "Output guardrails",
  answer_cache: "Answer cache",
  cache_store: "Store answer",
  translate_answer: "Translate answer",
};

function detail(step: TraceStep): string {
  const s = step as Record<string, unknown>;
  switch (step.node) {
    case "input_guard":
      return `risk ${s.risk ?? "-"}${s.blocked ? " · BLOCKED" : ""}${
        s.translated
          ? ` · ${s.language} → en${s.translation_engine === "llm" ? " by the LLM" : ""}: "${s.translated}" (${
              s.translation_ms
            } ms, both texts scanned)${
              Array.isArray(s.glossary) && s.glossary.length ? ` · glossary added: ${s.glossary.join(", ")}` : ""
            }`
          : ""
      }`;
    case "translate_answer":
      if (!s.translated) return "kept in English";
      return s.machine
        ? `en → ${s.language}${s.kept_english ? ` · ${s.kept_english} line(s) kept in English so no figure changes` : ""}`
        : `en → ${s.language}: fixed sentences only, facts kept in English`;
    case "route": {
      const parts = Array.isArray(s.parts) ? ` · split into ${s.parts.length} questions` : "";
      return `${s.route} (${s.mode})${s.reason ? ` – ${s.reason}` : ""}${parts}`;
    }
    case "retrieve":
      if (Array.isArray(s.parts)) {
        const parts = s.parts as { hits: number; relevant: number; rewritten?: string }[];
        return parts
          .map((p, i) => `part ${i + 1}: ${p.hits} hits → ${p.relevant} relevant${p.rewritten ? " (rewritten)" : ""}`)
          .join(" · ");
      }
      return `${s.hits} hits → ${s.passed_guards} passed guards → ${s.relevant} relevant (${s.grader})`;
    case "rewrite":
      return `"${s.query}" (${s.mode})`;
    case "web_search":
      return s.blocked ? "blocked by egress DLP" : `${s.results ?? 0} results via ${s.provider} → ${s.relevant ?? 0} relevant`;
    case "generate":
    case "direct_answer": {
      const calc = s.calculation as
        | {
            op: string; column?: string | null; rows: number; table: string; filters?: Record<string, string[]>;
            group_by?: string; dates?: string;
          }
        | undefined;
      if (calc) {
        const op = {
          max: "largest", min: "smallest", sum: "total", avg: "average", count: "count",
          latest: "latest", earliest: "earliest", next: "next upcoming",
        }[calc.op] ?? calc.op;
        const filters = [
          ...Object.entries(calc.filters ?? {}).map(([col, values]) => `${col}: ${values.join(" / ")}`),
          ...(calc.dates ? [calc.dates] : []),
        ].join(", ");
        return `calculated ${op}${calc.column ? ` of ${calc.column}` : ""}${calc.group_by ? ` per ${calc.group_by}` : ""
        } over ${calc.rows} rows of '${calc.table}'${filters ? ` (${filters})` : ""}`;
      }
      const parts = Array.isArray(s.parts) ? ` · answered part by part (${s.parts.length})` : "";
      const chained = Array.isArray(s.chained)
        ? (s.chained as { value: string; asked: string }[]).map((c) => ` · "${c.value}" → ${c.asked}`).join("")
        : "";
      return `${s.mode}${s.sources !== undefined ? ` · ${s.sources} sources` : ""}${parts}${chained}`;
    }
    case "output_guard":
      return `${s.blocked ? "BLOCKED · " : ""}grounding ${s.grounding ?? "n/a"}${
        Array.isArray(s.redactions) && s.redactions.length ? ` · redacted ${(s.redactions as string[]).join(", ")}` : ""
      }${s.answer_replaced ? ` · LLM answer replaced (${s.answer_replaced})` : ""}`;
    case "answer_cache":
      if (s.status === "hit") {
        const as = s.followup ? ", as the standalone follow-up" : "";
        return s.match === "reworded"
          ? `reused a checked answer (reworded question${as}, similarity ${s.similarity})`
          : `reused a checked answer (same question${as})`;
      }
      return s.status === "skipped" ? `not used: ${s.reason}` : s.reason ? `no match: ${s.reason}` : "no match";
    case "cache_store":
      return s.status === "stored" ? "answer stored for people with the same access" : String(s.reason ?? "not stored");
    case "contextualize":
      return s.changed ? `rewritten (${s.mode})` : "standalone";
    default:
      return "";
  }
}

export default function Trace({ steps, live = false }: { steps: TraceStep[]; live?: boolean }) {
  return (
    <ol className={`trace ${live ? "live" : ""}`}>
      {steps.map((s, i) => (
        <li key={i}>
          <span className="node">{NODE_LABEL[s.node] ?? s.node}</span>
          <span className="muted small">{detail(s)}</span>
          <span className="ms">{s.ms} ms</span>
        </li>
      ))}
      {live && <li className="pending">thinking…</li>}
    </ol>
  );
}
