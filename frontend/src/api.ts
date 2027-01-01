// Typed client for the FastAPI backend.

export interface User {
  user_id: string;
  email: string;
  name: string;
  role: "employee" | "manager" | "dpo" | "admin";
  departments: string[];
  clearance: "public" | "internal" | "confidential" | "restricted";
  permissions: string[];
  grants?: { department: string; classification: string }[];
}

export interface Citation {
  n: number;
  id: string;
  doc_id?: string | null;
  title?: string | null;
  department?: string | null;
  classification?: string | null;
  page?: number | null;
  sheet?: string | null;
  section?: string | null;
  url?: string | null;
  source_type: "internal" | "web";
  snippet: string;
  score: number;
  via_grant?: boolean | null;
  version?: number | null;
  updated_at?: number | null;
  effective_date?: string | null;
  stale?: string | null;
}

export interface TraceStep {
  node: string;
  ms: number;
  [key: string]: unknown;
}

export interface GuardEvent {
  type: string;
  [key: string]: unknown;
}

export interface ChatResponse {
  conversation_id: string;
  message_id: string;
  answer: string;
  citations: Citation[];
  route: string | null;
  route_reason?: string | null;
  blocked: boolean;
  block_reason?: string | null;
  generation_mode?: string | null;
  grounding?: number | null;
  events: GuardEvent[];
  trace: TraceStep[];
  latency_ms: number;
  cache?: AnswerCacheInfo | null;
  language?: string | null;    // set when the question was not in English
  question_en?: string | null; // the English question the pipeline answered
  answer_en?: string | null;   // the verified English answer, when the answer was translated
}

export interface AnswerCacheInfo {
  status: "hit" | "stored" | "miss" | "skipped" | "error";
  match?: "exact" | "reworded";
  similarity?: number;
}

export interface AnswerCacheStats {
  enabled: boolean;
  entries?: number;
  scopes?: number;
  ttl_hours?: number;
  sharing?: "scope" | "user";
  days?: number;
  answered?: number;
  eligible?: number;
  hits?: number;
  skipped?: number;
  hit_rate?: number | null;
  median_ms_hit?: number | null;
  median_ms_computed?: number | null;
  saved_seconds?: number;
}

export interface Conversation {
  id: string;
  title: string;
  updated_at: number;
}

export type FeedbackReason = "wrong" | "incomplete" | "not_found" | "outdated" | "sources" | "other";
export const FEEDBACK_REASONS: Record<FeedbackReason, string> = {
  wrong: "Wrong or made up",
  incomplete: "Incomplete",
  not_found: "Said not found, but it exists",
  outdated: "Out of date",
  sources: "Wrong or missing sources",
  other: "Something else",
};

export interface MyFeedback {
  rating: 1 | -1;
  reason: FeedbackReason | null;
  comment: string | null;
}

export interface StoredMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  metadata: Partial<ChatResponse> & { citations?: Citation[] };
  feedback?: MyFeedback;
}

export type GrantLevel = "public" | "internal" | "confidential";
export type AccessStatus = "pending" | "approved" | "denied" | "cancelled" | "revoked" | "expired";

export interface AccessRequest {
  id: string;
  user: { email: string | null; name: string | null };
  department: string;
  classification: GrantLevel;
  reason: string;
  days: number;
  status: AccessStatus;
  created_at: number;
  decided_by: string | null;
  decided_at: number | null;
  decision_note: string | null;
  granted_classification: GrantLevel | null;
  expires_at: number | null;
  ended_by: string | null;
  ended_at: number | null;
  can_decide?: boolean;
  can_revoke?: boolean;
}

export interface AccessOverview {
  role: string;
  departments: string[];
  clearance: string;
  grants: AccessRequest[];
  requests: AccessRequest[];
  requestable: { department: string; classifications: GrantLevel[] }[];
  default_days: number;
  max_days: number;
  can_review: boolean;
  pending_reviews: number;
}

export interface AccessDecision {
  note?: string;
  classification?: GrantLevel;
  days?: number;
}

export type ReviewStatus = "open" | "resolved" | "dismissed";

export interface Expected {
  expect: "answer" | "not_found";
  keywords: string[];
  source: string | null;
}

export interface FeedbackItem {
  id: string;
  message_id: string;
  rating: 1 | -1;
  reason: FeedbackReason | null;
  comment: string | null;
  status: ReviewStatus;
  root_cause: string | null;
  review_note: string | null;
  expected: Expected | null;
  add_to_eval: boolean;
  reviewed_by: string | null;
  reviewed_at: number | null;
  created_at: number;
  user: { email: string | null; name: string | null };
  question: string;
  understood_as: string | null;
  answer: string;
  route: string | null;
  mode: string | null;
  grounding: number | null;
  blocked: boolean;
  events: string[];
  citations: { title: string | null; filename: string | null; department: string | null;
    classification: string | null; source_type: string | null; url: string | null }[];
}

export interface FeedbackQueue {
  items: FeedbackItem[];
  counts: { up: Record<string, number>; down: Record<string, number> };
  reasons: Record<string, string>;
  root_causes: Record<string, string>;
}

export interface FeedbackSummary {
  days: number;
  ratings: number;
  up: number;
  down: number;
  satisfaction: number | null;
  reasons: Record<string, number>;
  root_causes: Record<string, number>;
  by_answer_type: Record<string, { up: number; down: number }>;
  documents: { title: string; down: number }[];
}

export interface DiagnosisMatch {
  title: string;
  filename: string | null;
  department: string;
  classification: string;
  relevance: number;
  quarantined: boolean;
  snippet?: string;
  readable_by_asker?: boolean;
}

export interface Diagnosis {
  verdict: "answer_step" | "answerable" | "access" | "content_gap" | "unknown_user" | "unavailable";
  suggested_root_cause?: string | null;
  explanation: string;
  question?: string;
  asker?: { email: string; role: string; departments: string[]; clearance: string } | null;
  asker_matches?: DiagnosisMatch[];
  all_matches?: DiagnosisMatch[];
  hidden_matches?: number;
}

export interface ReviewUpdate {
  status?: ReviewStatus;
  root_cause?: string | null;
  review_note?: string | null;
  expected?: Expected | null;
  add_to_eval?: boolean;
}

export interface DocumentInfo {
  id: string;
  title: string;
  filename: string;
  department: string;
  classification: string;
  num_chunks: number;
  parser: string;
  size_bytes: number;
  created_at: number;
  uploaded_by?: string | null;
  can_delete: boolean;
  can_manage: boolean;
  version: number;
  versions: number;
  effective_date: string | null;
  review_by: string | null;
  stale: string | null;
  /** its content comes from a sync source: change it there */
  synced_from?: { source_id: string; source: string; path: string } | null;
  /** the document says it replaces this one ("This memo supersedes …"); someone who manages both confirms */
  suggested_replaces?: { id: string; title: string; version: number } | null;
  /** for retention rules; guessed from the title at upload */
  doc_type?: string | null;
}

export interface VersionChanges {
  changed: { before: string; after: string }[];
  added: string[];
  removed: string[];
  counts: { changed: number; added: number; removed: number };
}

export interface DocumentVersion {
  id: string;
  version: number;
  status: "current" | "superseded";
  title: string;
  filename: string;
  classification: string;
  uploaded_by: string;
  created_at: number;
  superseded_at: number | null;
  change_note: string | null;
  changes: VersionChanges | null;
  num_chunks: number;
  can_restore: boolean;
}

export type Outcome = "answered" | "not_found" | "blocked" | "web" | "other";

export interface AnalyticsTotals {
  questions: number;
  people: number;
  answered: number;
  web: number;
  not_found: number;
  blocked: number;
  other: number;
  not_found_rate: number | null;
  blocked_rate: number | null;
  p50_ms: number | null;
  p95_ms: number | null;
  feedback_up: number;
  feedback_down: number;
  satisfaction: number | null;
}

export type AnalyticsDay = Record<Outcome, number> & {
  date: string;
  up: number;
  down: number;
  p50_ms: number | null;
  p95_ms: number | null;
};

export interface Analytics {
  window: { since: number; until: number; days: number };
  totals: AnalyticsTotals;
  previous: AnalyticsTotals;
  daily: AnalyticsDay[];
  departments: (Record<Outcome, number> & { department: string; questions: number })[];
  attacks: { event: string; kind: string | null; count: number }[];
  latency_by_route: Record<string, { n: number; p50_ms: number | null; p95_ms: number | null }>;
}

export interface GapMatch {
  doc_id: string;
  title: string;
  department?: string | null;
  classification?: string | null;
  askers_who_can_read?: number;
}

export interface GapTopic {
  id: string;
  label: string;
  question: string;
  examples: string[];
  wordings: number;
  asked: number;
  people: number;
  departments: Record<string, number>;
  first_asked: number;
  last_asked: number;
  coverage?: { verdict: "missing" | "access" | "covered"; matches: GapMatch[]; answer?: string };
}

export interface GapReport {
  unanswered: number;
  days: number;
  topics: GapTopic[];
}

export interface AuditEntry {
  id: number;
  ts: number;
  user_email: string | null;
  event_type: string;
  severity: string;
  query: string | null;
  route: string | null;
  blocked: boolean;
  reasons: string[];
  doc_ids: string[];
  latency_ms: number | null;
  details: Record<string, unknown>;
}

export interface Stats {
  chat_requests: number;
  blocked_requests: number;
  avg_latency_ms: number;
  routes: Record<string, number>;
  events: Record<string, number>;
  feedback: { up: number; down: number };
  indexed_chunks: number;
  documents: number;
}

export interface AuditAnchors {
  configured: boolean;
  bucket?: string;
  valid?: boolean;
  anchors?: number;
  matched?: number;
  pruned?: number;
  mismatched?: { key: string; row_id: number }[];
  missing?: { key: string; row_id: number }[];
  unlocked?: string[];
  latest?: { through_id: number; anchored_at: string } | null;
}

export interface AuditChain {
  valid: boolean;
  checked: number;
  first_invalid_id: number | null;
  legacy_rows: number;
}

export interface AuthConfig {
  password_login: "enabled" | "admins_only" | "disabled";
  sso: { provider: string; login_url: string } | null;
}

export interface RetentionPolicy {
  chat_days: number;
  department_chat_days: Record<string, number>;
  access_request_days: number;
  audit_days: number;
  document_days: number;
  department_document_days: Record<string, number>;
  /** the most specific rule wins: type, then classification, then department, then document_days */
  classification_document_days: Record<string, number>;
  type_document_days: Record<string, number>;
  superseded_days: number;
  updated_by?: string | null;
  updated_at?: number | null;
}
export interface PrivacyCounts {
  conversations?: number;
  messages?: number;
  feedback?: number;
  access_requests?: number;
  audit_rows?: number;
  feedback_on_their_answers?: number;
  sso_links?: number;
  account?: number;
  names_replaced?: number;
  audit_rows_masked?: number;
  documents?: number;
  document_versions?: number;
  versions?: number;
  mentions?: number;
  conversation_titles?: number;
  feedback_comments?: number;
  cached_answers?: number;
}
export interface MentionDocument {
  id: string;
  title: string;
  department: string;
  classification: string;
  mentions: number;
  versions: number;
  /** why it can't be redacted here (a document hold, a sync source) */
  blocked: string | null;
}
export interface Mentions {
  documents: MentionDocument[];
  conversations: { messages: number; titles: number; feedback_comments: number; cached_answers: number };
}
export interface MentionQuery {
  terms: string[];
  user_id?: string | null;
  /** nicknames and roles: matched only where the person is named too */
  nearby?: string[];
}
export interface AliasSuggestion {
  term: string;
  kind: "role" | "nickname" | "initial" | "first name";
  /** documents that name the person and contain this term: where it would be redacted */
  documents: number;
  /** documents that contain it at all, some of them probably about someone else */
  documents_anywhere: number;
}
export const DOCUMENT_TYPES = ["policy", "contract", "financial", "hr_record", "report", "minutes", "guide", "other"] as const;
export interface PrivacyRun {
  id: string;
  kind: "retention" | "erasure";
  started_at: number;
  dry_run: boolean;
  triggered_by: string;
  subject_id: string | null;
  reference: string | null;
  status: string;
  counts: PrivacyCounts;
  details: {
    by_department?: Record<string, { conversations: number; messages: number; days: number }>;
    skipped_for_hold?: number;
    audit?: { rows: number; refused?: string };
    kept?: { audit_rows: number; approver_decisions: number };
    documents?: { title: string; department: string; versions: number; why: string; age_days: number }[];
    kept_for_hold?: number;
    kept_synced?: number;
  };
}
export interface RetentionResult extends Omit<PrivacyRun, "kind" | "started_at" | "triggered_by" | "subject_id" | "reference"> {}
export interface LegalHold {
  id: string;
  user_id: string;
  user_email: string | null;
  user_name: string | null;
  reason: string;
  created_by: string;
  created_at: number;
}
export interface PrivacyPerson {
  user_id: string;
  email: string;
  name: string;
  role: string;
}
export interface DocumentRecord {
  id: string;
  title: string;
  department: string;
  classification: string;
  versions: number;
  uploaded_at: number;
  synced: boolean;
  keep_days: number;
  doc_type?: string | null;
  /** which retention rule set keep_days: "type contract", "classification restricted", "department hr", "default" */
  rule?: string;
}
export interface DocumentHold {
  id: string;
  department: string | null;
  series_id: string | null;
  document_title: string | null;
  reason: string;
  created_by: string;
  created_at: number;
}
export interface ErasurePreview {
  dry_run: true;
  status: "ready" | "held";
  counts: PrivacyCounts;
  subject: { id: string; email: string; name: string };
  holds: { reason: string; created_by: string; created_at: number }[];
  kept: { audit_rows: number; approver_decisions: number };
}

export type SyncKind = "folder" | "git" | "s3";
export interface SyncRule {
  match: string;
  department: string;
  classification: string;
}
export type SyncAction =
  | "added" | "updated" | "restored" | "renamed" | "reclassified" | "moved" | "deleted" | "kept"
  | "skipped" | "duplicate" | "failed" | "unchanged";
export interface SyncItem {
  action: SyncAction;
  path: string;
  doc_id?: string;
  department?: string;
  classification?: string;
  message?: string;
}
export interface SyncRun {
  id: string;
  started_at: number;
  finished_at: number | null;
  dry_run: boolean;
  triggered_by: string;
  status: "running" | "ok" | "partial" | "failed" | "held";
  message: string | null;
  counts: Partial<Record<SyncAction, number>>;
  items: SyncItem[];
}
export interface SyncResult extends Omit<SyncRun, "id" | "started_at" | "finished_at" | "triggered_by"> {
  run_id: string;
}
export interface SyncSource {
  id: string;
  name: string;
  kind: SyncKind;
  location: string;
  options: { branch?: string; prefix?: string; endpoint_url?: string; region?: string };
  rules: SyncRule[];
  interval_minutes: number;
  enabled: boolean;
  delete_missing: boolean;
  created_by: string;
  created_at: number;
  last_run_at: number | null;
  last_status: string | null;
  documents: number;
  running: boolean;
  last_run: SyncRun | null;
}
export interface SyncSourceInput {
  name: string;
  kind: SyncKind;
  location: string;
  branch?: string;
  prefix?: string;
  endpoint_url?: string;
  rules: SyncRule[];
  interval_minutes: number;
  enabled: boolean;
  delete_missing: boolean;
}

export interface PublicConfig {
  llm: string;
  embedder: string;
  web_search: string;
  vector_store: string;
  version: string;
  access_requests?: boolean;
  auth?: AuthConfig;
}

export interface AdminUser extends User {
  is_active: boolean;
  sso: boolean;
  sso_groups: string[];
  last_sso_login: number | null;
}

const BASE = import.meta.env.VITE_API_URL ?? "";

/** Absolute URL of an API path, for browser navigations (single sign-on is a redirect, not a fetch). */
export const apiUrl = (path: string) => `${BASE}${path}`;

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

/**
 * Browser session: the access token lives only in an httpOnly, SameSite=Strict cookie that
 * JavaScript cannot read, so an XSS bug cannot steal it. The CSRF token (an HMAC of the session
 * token) is kept in memory only and sent on state-changing requests; after a reload it is
 * fetched again from /api/auth/session.
 */
let csrfToken: string | null = null;

export const session = {
  setCsrf(token: string | null) {
    csrfToken = token;
  },
  clear() {
    csrfToken = null;
  },
};

function authHeaders(method: string): Record<string, string> {
  return method !== "GET" && csrfToken ? { "X-CSRF-Token": csrfToken } : {};
}

let onUnauthorized: () => void = () => {};
export function setUnauthorizedHandler(fn: () => void) {
  onUnauthorized = fn;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  for (const [k, v] of Object.entries(authHeaders((init.method ?? "GET").toUpperCase()))) headers.set(k, v);
  if (init.body && !(init.body instanceof FormData)) headers.set("Content-Type", "application/json");
  const res = await fetch(`${BASE}${path}`, { ...init, headers, credentials: "same-origin" });
  if (res.status === 401 && path !== "/api/auth/login" && path !== "/api/auth/session") {
    session.clear();
    onUnauthorized();
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* non-JSON error */
    }
    throw new ApiError(res.status, detail);
  }
  return res.status === 204 ? (undefined as T) : ((await res.json()) as T);
}

export const api = {
  login: (email: string, password: string) =>
    request<{ csrf_token: string; user: User }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password, session: "cookie" }),
    }),
  /** Restore the cookie session after a reload (401 when there is none). */
  restore: () =>
    request<{ authenticated: boolean; csrf_token: string | null; user: User | null }>("/api/auth/session"),
  me: () => request<User>("/api/auth/me"),
  /** After single sign-on, ``logout_url`` ends the identity provider's session too. */
  logout: () => request<{ logout_url: string | null }>("/api/auth/logout", { method: "POST" }),
  config: () => request<PublicConfig>("/api/config"),
  conversations: () => request<Conversation[]>("/api/conversations"),
  conversation: (id: string) =>
    request<Conversation & { messages: StoredMessage[] }>(`/api/conversations/${id}`),
  deleteConversation: (id: string) => request<void>(`/api/conversations/${id}`, { method: "DELETE" }),
  feedback: (message_id: string, rating: 1 | -1, extra: { reason?: FeedbackReason; comment?: string } = {}) =>
    request<void>("/api/feedback", { method: "POST", body: JSON.stringify({ message_id, rating, ...extra }) }),
  feedbackQueue: (status: ReviewStatus | "all", rating: "down" | "up" | "all") =>
    request<FeedbackQueue>(`/api/admin/feedback?${new URLSearchParams({ status, rating, limit: "100" })}`),
  answerCache: (days: number) => request<AnswerCacheStats>(`/api/admin/cache?days=${days}`),
  clearAnswerCache: () => request<{ removed: number }>("/api/admin/cache", { method: "DELETE" }),
  analytics: (days: number) =>
    request<Analytics>(`/api/admin/analytics?days=${days}&tz_offset=${-new Date().getTimezoneOffset()}`),
  knowledgeGaps: (days: number, minPeople: number) =>
    request<GapReport>(`/api/admin/analytics/gaps?days=${days}&min_people=${minPeople}`),
  retentionPolicy: () => request<RetentionPolicy>("/api/admin/privacy/policy"),
  saveRetentionPolicy: ({ updated_by: _by, updated_at: _at, ...policy }: RetentionPolicy) =>
    request<RetentionPolicy>("/api/admin/privacy/policy", { method: "PUT", body: JSON.stringify(policy) }),
  privacyPeople: () => request<PrivacyPerson[]>("/api/admin/privacy/people"),
  documentRecord: () => request<DocumentRecord[]>("/api/admin/privacy/documents"),
  documentHolds: () => request<DocumentHold[]>("/api/admin/privacy/document-holds"),
  placeDocumentHold: (target: { department: string } | { doc_id: string }, reason: string) =>
    request<DocumentHold>("/api/admin/privacy/document-holds", {
      method: "POST",
      body: JSON.stringify({ ...target, reason }),
    }),
  releaseDocumentHold: (id: string) => request<void>(`/api/admin/privacy/document-holds/${id}`, { method: "DELETE" }),
  runRetention: (dry_run: boolean) =>
    request<RetentionResult>("/api/admin/privacy/retention/run", { method: "POST", body: JSON.stringify({ dry_run }) }),
  privacyRuns: () => request<PrivacyRun[]>("/api/admin/privacy/runs"),
  legalHolds: () => request<LegalHold[]>("/api/admin/privacy/holds"),
  placeHold: (user_id: string, reason: string) =>
    request<LegalHold>("/api/admin/privacy/holds", { method: "POST", body: JSON.stringify({ user_id, reason }) }),
  releaseHold: (id: string) => request<void>(`/api/admin/privacy/holds/${id}`, { method: "DELETE" }),
  previewErasure: (id: string) =>
    request<ErasurePreview>(`/api/admin/privacy/users/${id}/erase`, { method: "POST", body: JSON.stringify({ dry_run: true }) }),
  eraseUser: (id: string, confirm_email: string, reference: string) =>
    request<PrivacyRun>(`/api/admin/privacy/users/${id}/erase`, {
      method: "POST",
      body: JSON.stringify({ confirm_email, reference: reference || null }),
    }),
  findMentions: (q: MentionQuery) =>
    request<Mentions>("/api/admin/privacy/mentions", { method: "POST", body: JSON.stringify(q) }),
  suggestAliases: (q: MentionQuery) =>
    request<{ aliases: AliasSuggestion[] }>("/api/admin/privacy/mentions/suggest", {
      method: "POST", body: JSON.stringify({ terms: q.terms, user_id: q.user_id }),
    }),
  redactMentions: (q: MentionQuery & { doc_ids: string[]; conversations: boolean; reference: string | null }) =>
    request<PrivacyRun>("/api/admin/privacy/mentions/redact", { method: "POST", body: JSON.stringify(q) }),
  syncSources: () => request<SyncSource[]>("/api/admin/sync/sources"),
  createSyncSource: (body: SyncSourceInput) =>
    request<SyncSource>("/api/admin/sync/sources", { method: "POST", body: JSON.stringify(body) }),
  updateSyncSource: (id: string, body: Partial<SyncSourceInput>) =>
    request<SyncSource>(`/api/admin/sync/sources/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteSyncSource: (id: string, removeDocuments: boolean) =>
    request<void>(`/api/admin/sync/sources/${id}?remove_documents=${removeDocuments}`, { method: "DELETE" }),
  runSync: (id: string, body: { dry_run?: boolean; force?: boolean }) =>
    request<SyncResult>(`/api/admin/sync/sources/${id}/run`, { method: "POST", body: JSON.stringify(body) }),
  syncRuns: (id: string) => request<SyncRun[]>(`/api/admin/sync/sources/${id}/runs`),
  feedbackSummary: () => request<FeedbackSummary>("/api/admin/feedback/summary"),
  reviewFeedback: (id: string, body: ReviewUpdate) =>
    request<FeedbackItem>(`/api/admin/feedback/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  accessOverview: () => request<AccessOverview>("/api/access"),
  requestAccess: (body: { department: string; classification: GrantLevel; reason: string; days: number }) =>
    request<AccessRequest>("/api/access/requests", { method: "POST", body: JSON.stringify(body) }),
  accessReview: (status: "pending" | "decided") =>
    request<{ items: AccessRequest[]; max_days: number }>(`/api/access/review?status=${status}`),
  accessAction: (id: string, action: "approve" | "deny" | "revoke" | "cancel", body: AccessDecision = {}) =>
    request<AccessRequest>(`/api/access/requests/${id}/${action}`, { method: "POST", body: JSON.stringify(body) }),
  diagnoseFeedback: (id: string) => request<Diagnosis>(`/api/admin/feedback/${id}/diagnose`, { method: "POST" }),
  documents: () => request<DocumentInfo[]>("/api/documents"),
  upload: (form: FormData) => request<Record<string, unknown>>("/api/documents", { method: "POST", body: form }),
  deleteDocument: (id: string) => request<void>(`/api/documents/${id}`, { method: "DELETE" }),
  documentVersions: (id: string) => request<DocumentVersion[]>(`/api/documents/${id}/versions`),
  restoreVersion: (id: string) => request<DocumentInfo>(`/api/documents/${id}/restore`, { method: "POST" }),
  supersede: (id: string, replaces: string) =>
    request<DocumentInfo>(`/api/documents/${id}/supersede`, { method: "POST", body: JSON.stringify({ replaces }) }),
  dismissSuggestion: (id: string) => request<void>(`/api/documents/${id}/suggestion/dismiss`, { method: "POST" }),
  setDocumentDates: (id: string, body: { effective_date?: string | null; review_by?: string | null; doc_type?: string }) =>
    request<DocumentInfo>(`/api/documents/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  audit: (params: { event_type?: string; blocked?: boolean; limit?: number }) => {
    const q = new URLSearchParams();
    if (params.event_type) q.set("event_type", params.event_type);
    if (params.blocked !== undefined) q.set("blocked", String(params.blocked));
    q.set("limit", String(params.limit ?? 100));
    return request<AuditEntry[]>(`/api/admin/audit?${q}`);
  },
  stats: () => request<Stats>("/api/admin/stats"),
  users: () => request<AdminUser[]>("/api/admin/users"),
  verifyAudit: () => request<AuditChain>("/api/admin/audit/verify"),
  auditAnchors: () => request<AuditAnchors>("/api/admin/audit/anchors"),
};

export interface StreamHandlers {
  onStart?: (conversationId: string) => void;
  onStep?: (step: TraceStep) => void;
  onToken?: (text: string) => void;
  onFinal: (res: ChatResponse) => void;
  onError: (message: string) => void;
}

/** POST /api/chat/stream and parse the Server-Sent Events stream. */
export async function streamChat(
  body: { question: string; conversation_id?: string | null; allow_web: boolean },
  h: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  let res: Response;
  try {
    res = await fetch(`${BASE}/api/chat/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders("POST") },
      credentials: "same-origin",
      body: JSON.stringify(body),
      signal,
    });
  } catch (e) {
    h.onError(e instanceof Error ? e.message : "Network error");
    return;
  }
  if (!res.ok || !res.body) {
    if (res.status === 401) {
      session.clear();
      onUnauthorized();
    }
    let detail = `HTTP ${res.status}`;
    try {
      detail = (await res.json()).detail ?? detail;
    } catch {
      /* ignore */
    }
    h.onError(detail);
    return;
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      let event = "message";
      let data = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (!data) continue;
      const payload = JSON.parse(data);
      if (event === "start") h.onStart?.(payload.conversation_id);
      else if (event === "step") h.onStep?.(payload);
      else if (event === "token") h.onToken?.(payload.text);
      else if (event === "final") h.onFinal(payload);
      else if (event === "error") h.onError(payload.detail);
    }
  }
}
