// Typed client for the FastAPI backend.

export interface User {
  user_id: string;
  email: string;
  name: string;
  role: "employee" | "manager" | "admin";
  departments: string[];
  clearance: "public" | "internal" | "confidential" | "restricted";
  permissions: string[];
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
}

export interface Conversation {
  id: string;
  title: string;
  updated_at: number;
}

export interface StoredMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  metadata: Partial<ChatResponse> & { citations?: Citation[] };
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
  can_delete: boolean;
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

export interface PublicConfig {
  llm: string;
  embedder: string;
  web_search: string;
  vector_store: string;
  version: string;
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
  feedback: (message_id: string, rating: 1 | -1) =>
    request<void>("/api/feedback", { method: "POST", body: JSON.stringify({ message_id, rating }) }),
  documents: () => request<DocumentInfo[]>("/api/documents"),
  upload: (form: FormData) => request<Record<string, unknown>>("/api/documents", { method: "POST", body: form }),
  deleteDocument: (id: string) => request<void>(`/api/documents/${id}`, { method: "DELETE" }),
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
