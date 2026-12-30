export type Tier = "SIMPLE" | "MEDIUM" | "COMPLEX" | "REASONING";
export type Rubric = {
  version: string;
  tiers: Record<Tier, string>;
};
export type Model = {
  id: string;
  name?: string | null;
  provider_type: "openai";
  upstream: string | null;
  upstream_efforts?: string[] | null;
  upstream_bare_none?: true | null;
  context_window?: number | null;
  auto_compact_token_limit?: number | null;
  enabled: boolean;
  description: string;
};
export type Provider = {
  id: string;
  name: string;
  type: "openai";
  base_url: string;
  api_key_configured: boolean;
  model_whitelist: string[];
  enabled: boolean;
};
export type VirtualKey = {
  id: string;
  name: string;
  key_prefix: string;
  key_suffix: string | null;
  key_revealable: boolean;
  provider_ids: string[];
  model_ids: string[];
  model_bindings?: Record<string, string[]>;
  auto_enabled: boolean;
  policy_id: string | null;
  enabled: boolean;
  created_at: string;
};
export type AccessSnapshot = {
  revision: number;
  providers: Provider[];
  virtual_keys: VirtualKey[];
};
export function modelLabel(model: Model, _providers: Provider[] = []): string {
  return model.name || model.id;
}
export type Policy = {
  id: string;
  name: string;
  description: string;
  allowed_models: string[];
  tier_models: Record<Tier, string>;
  final_default: string;
  upstream_overrides: Record<string, string>;
};
export type Config = {
  rubric: Rubric;
  models: Model[];
  policies: Policy[];
  default_policy: string;
  fallback: {
    jev_base_url: string;
    llm_base_url: string;
    classifier: string;
  };
};
export type Route = {
  policy: string;
  policy_name: string;
  decision_tier: Tier | null;
  rubric_version: string;
  requested_model: string;
  selected_model: string;
  upstream_model: string;
  source: string;
  source_label: string;
  failure_code: string | null;
  failure_reason: string | null;
  latency_ms: number;
  simulated: boolean;
  classification_simulated: boolean;
  external_classifier_called: boolean;
  confidence: number | null;
  probabilities: Record<Tier, number> | null;
  classification_attempts: {
    source: "jev" | "luna";
    simulated: boolean;
    status: "success" | "failed";
    latency_ms: number;
    error_code: string | null;
  }[];
  trace: { title: string; detail: string; state: string }[];
};

export type AuthStatus = {
  mode: "demo" | "managed";
  configured: boolean;
  authenticated: boolean;
  csrf_token: string | null;
};
export type RevisionHistory = {
  revision: number;
  revisions: { revision: number; created_at: string; active: boolean }[];
};

export type ClassifierConnection = {
  enabled: boolean;
  configured: boolean;
  api_key_configured: boolean;
  base_url: string;
  model: string;
  timeout_seconds: number;
  source: string;
};
export type DecisionSettings = ClassifierConnection & {
  connection_revision: number;
  editable: boolean;
  luna: Omit<ClassifierConnection, "timeout_seconds"> & {
    timeout_seconds: number | null;
    json_mode: boolean | null;
    error_code: string | null;
  };
  classification_timeout_seconds: number;
};

export type Observation = {
  request_id: string;
  virtual_key_id?: string | null;
  provider_id?: string | null;
  mapping_id?: string | null;
  access_revision?: number | null;
  created_at: string;
  kind: "preview" | "business" | "connection_test";
  mode: "demo" | "managed";
  stream: boolean;
  outcome: "completed" | "failed" | "cancelled" | "incomplete" | "queued" | "in_progress";
  http_status: number | null;
  latency_ms: number | null;
  policy: string | null;
  config_revision: number | null;
  rubric_version: string | null;
  requested_model: string | null;
  selected_model: string | null;
  upstream_model: string | null;
  decision_tier: Tier | null;
  source: string | null;
  classification_simulated: boolean;
  external_classifier_called: boolean;
  classification_attempts: Route["classification_attempts"];
  failure_code: string | null;
  error_code: string | null;
};
export type AttemptStats = {
  attempts: number;
  success: number;
  failed: number;
  avg_latency_ms: number | null;
  p95_latency_ms: number | null;
  error_codes: Record<string, number>;
};
export type StorageHealth = {
  pending: number; failed: number; retries?: number; last_error: string | null;
};
export type AdmissionStatus = {
  limit: number; active: number; queued: number; queue_limit: number; rejected: number;
};
export type ObservationSnapshot = {
  runtime?: {
    business: AdmissionStatus; jev: AdmissionStatus; luna: AdmissionStatus;
    usage: StorageHealth; continuations: StorageHealth | null;
  };
  records: Observation[];
  next_before: string | null;
  cursor_expired: boolean;
  stats: {
    total: number;
    outcomes: Record<Observation["outcome"], number>;
    sources: Record<string, number>;
    by_kind: Record<Observation["kind"], number>;
    avg_latency_ms: number | null;
    p95_latency_ms: number | null;
    classifiers: Record<"jev" | "luna", { real: AttemptStats; simulated: AttemptStats }>;
  };
  retention_seconds: number;
  max_records: number;
  retained_count: number;
  storage: "memory";
  started_at: string;
  window_start: string | null;
};
export type ClassifierTestResult = {
  source: "jev" | "luna";
  mode: "configuration" | "live";
  configured: boolean;
  status: "configured" | "not_configured" | "success" | "failed";
  tier: Tier | null;
  latency_ms: number;
  error_code: string | null;
  rubric_version: string;
  external_called: boolean;
};
export type EvaluationSuite = {
  version: string;
  label_status: "draft";
  case_count: number;
  categories: string[];
  live_runs_available: false;
};

let csrfToken: string | null = null;
let configEtags = new WeakMap<Config, string>();

export class ApiError extends Error {
  constructor(message: string, public readonly status: number) { super(message); }
}

export function setCsrfToken(token: string | null) {
  csrfToken = token;
  configEtags = new WeakMap<Config, string>();
}

export function configEtagOf(config: Config): string | null {
  return configEtags.get(config) ?? null;
}

export async function api<T>(
  path: string,
  body?: unknown,
  method = "POST",
  options?: { ifMatch?: string | null },
): Promise<T> {
  const headers: Record<string, string> = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (body !== undefined && csrfToken) headers["X-CSRF-Token"] = csrfToken;
  if (options?.ifMatch && ((path === "/api/config" && method === "PUT") || path === "/api/config/restore")) {
    headers["If-Match"] = options.ifMatch;
  }
  let payload = body;
  if (path === "/api/config/restore") {
    const match = options?.ifMatch?.match(/^"(\d+)"$/);
    if (!match) throw new Error("无法确认当前配置版本，请重新读取配置后恢复。");
    payload = { ...(body as Record<string, unknown>), expected_revision: Number(match[1]) };
  }
  const response = await fetch(path, {
    method: body === undefined ? "GET" : method,
    headers,
    credentials: "same-origin",
    cache: "no-store",
    ...(body === undefined ? {} : { body: JSON.stringify(payload) }),
  });
  if (response.status === 401 && !["/api/auth/status", "/api/auth/login"].includes(path)) {
    setCsrfToken(null);
    window.dispatchEvent(new Event("auto-llm:session-expired"));
    throw new ApiError("管理会话已失效，请重新登录。", 401);
  }
  if (!response.headers.get("content-type")?.includes("application/json"))
    throw new Error("无法连接后端，请检查本地服务。");
  const data = await response.json();
  if (!response.ok) {
    const detail = data.detail;
    throw new ApiError(
      typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((error: { msg: string }) => error.msg).join("；")
          : detail && typeof detail.message === "string"
            ? detail.message
          : "请求失败",
      response.status,
    );
  }
  if ((path === "/api/config" || path === "/api/config/restore") && data && typeof data === "object") {
    const etag = response.headers.get("ETag");
    if (etag) configEtags.set(data as Config, etag);
  }
  return data;
}
