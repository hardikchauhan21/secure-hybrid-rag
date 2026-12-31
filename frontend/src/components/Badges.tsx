const LEVEL_CLASS: Record<string, string> = {
  public: "lvl-public",
  internal: "lvl-internal",
  confidential: "lvl-confidential",
  restricted: "lvl-restricted",
};

export function LevelBadge({ level }: { level?: string | null }) {
  if (!level) return null;
  return <span className={`badge ${LEVEL_CLASS[level] ?? ""}`}>{level}</span>;
}

export function DeptBadge({ dept }: { dept?: string | null }) {
  if (!dept) return null;
  return <span className={`badge dept dept-${dept}`}>{dept}</span>;
}

const EVENT_LABELS: Record<string, [string, string]> = {
  input_blocked: ["Prompt injection blocked", "danger"],
  language_not_translated: ["Language not translated on this server", "info"],
  input_suspicious: ["Suspicious input (audited)", "warn"],
  output_blocked: ["Answer blocked (leak prevention)", "danger"],
  output_redacted: ["Sensitive data redacted", "warn"],
  context_quarantined: ["Poisoned document quarantined", "warn"],
  rbac_violation_prevented: ["RBAC post-filter caught chunk", "danger"],
  web_egress_blocked: ["Web search blocked (DLP)", "warn"],
  web_query_redacted: ["Web query redacted", "info"],
  invalid_citations_removed: ["Hallucinated citation removed", "info"],
  low_grounding: ["Low grounding – verify sources", "warn"],
  llm_answer_replaced: ["LLM answer failed source check – extractive answer shown", "warn"],
  secret_in_query_redacted: ["Secret removed from your message", "warn"],
  web_search_error: ["Web search unavailable", "info"],
  sources_disagree: ["Sources disagree – check the dates", "warn"],
  stale_source: ["A source may be out of date", "warn"],
};

export function EventBadge({ type }: { type: string }) {
  const [label, tone] = EVENT_LABELS[type] ?? [type, "info"];
  return <span className={`event ${tone}`}>{label}</span>;
}
