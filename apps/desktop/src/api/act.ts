import type {
  ActMode,
  ActRunExtra,
  ActRunResult,
  ActState,
  ClockEntry,
  DoctorReport,
  UserDataSnapshot,
} from "../../../../packages/contracts/src/index.ts";

/** Connection details shared by the desktop action API helpers. */
export interface ActApiConfig {
  baseUrl: string;
  token?: string | null;
}

function normalizeBaseUrl(baseUrl: string): string {
  return baseUrl.trim().replace(/\/+$/, "");
}

function buildHeaders(config: ActApiConfig): Record<string, string> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "application/json",
  };
  if (config.token) {
    headers.Authorization = `Bearer ${config.token}`;
  }
  return headers;
}

function formatDetail(body: unknown): string {
  if (typeof body === "string") return body.trim();
  if (body && typeof body === "object" && "detail" in body) {
    const detail = (body as { detail?: unknown }).detail;
    if (typeof detail === "string") return detail.trim();
    if (detail !== undefined && detail !== null) {
      try {
        return JSON.stringify(detail);
      } catch {
        return String(detail);
      }
    }
  }
  if (body && typeof body === "object") {
    try {
      const text = JSON.stringify(body);
      return text === "{}" ? "" : text;
    } catch {
      return "";
    }
  }
  return "";
}

async function readErrorDetail(res: Response): Promise<string> {
  try {
    const body: unknown = await res.json();
    const detail = formatDetail(body);
    if (detail) return detail;
  } catch {
    // Fall through to a text read for non-JSON error bodies.
  }
  try {
    const text = await res.text();
    if (typeof text === "string") return text.trim();
  } catch {
    // Ignore unreadable error bodies.
  }
  return "";
}

async function request<T>(
  config: ActApiConfig,
  path: string,
  init?: { method?: "GET" | "POST"; body?: unknown },
): Promise<T> {
  const base = normalizeBaseUrl(config.baseUrl);
  if (!base) {
    throw new Error("Sidecar base URL is not configured.");
  }
  const method = init?.method ?? "GET";
  const response = await fetch(`${base}${path}`, {
    method,
    headers: buildHeaders(config),
    ...(init?.body !== undefined ? { body: JSON.stringify(init.body) } : {}),
  });
  if (!response.ok) {
    const detail = await readErrorDetail(response);
    throw new Error(
      detail
        ? `HTTP ${response.status}: ${detail}`
        : `HTTP ${response.status} request failed`,
    );
  }
  return (await response.json()) as T;
}

/** GET /v1/act/state */
export function fetchActState(config: ActApiConfig): Promise<ActState> {
  return request<ActState>(config, "/v1/act/state");
}

/** POST /v1/act/mode */
export function setActMode(
  config: ActApiConfig,
  mode: ActMode,
): Promise<ActState> {
  return request<ActState>(config, "/v1/act/mode", {
    method: "POST",
    body: { mode },
  });
}

/** POST /v1/act/run */
export function runActScript(
  config: ActApiConfig,
  script: string,
  extra?: ActRunExtra,
): Promise<ActRunResult> {
  return request<ActRunResult>(config, "/v1/act/run", {
    method: "POST",
    body: { ...(extra ?? {}), script },
  });
}

/** POST /v1/act/confirm */
export function confirmAct(
  config: ActApiConfig,
  confirmationId: string,
  approve: boolean,
): Promise<ActRunResult> {
  return request<ActRunResult>(config, "/v1/act/confirm", {
    method: "POST",
    body: { confirmation_id: confirmationId, approve },
  });
}

/** GET /v1/user-data */
export function fetchUserData(config: ActApiConfig): Promise<UserDataSnapshot> {
  return request<UserDataSnapshot>(config, "/v1/user-data");
}

/** POST /v1/user-data */
export function userDataAction(
  config: ActApiConfig,
  action: string,
  payload: Record<string, unknown>,
): Promise<UserDataSnapshot> {
  return request<UserDataSnapshot>(config, "/v1/user-data", {
    method: "POST",
    body: { action, payload },
  });
}

/** GET /v1/doctor */
export function fetchDoctor(config: ActApiConfig): Promise<DoctorReport> {
  return request<DoctorReport>(config, "/v1/doctor");
}

/** GET /v1/telemetry/clocks?limit=N */
export async function fetchClocks(
  config: ActApiConfig,
  limit = 50,
): Promise<ClockEntry[]> {
  const safeLimit = Number.isFinite(limit)
    ? Math.min(500, Math.max(1, Math.trunc(limit)))
    : 50;
  const data = await request<{ entries?: unknown } | unknown[]>(
    config,
    `/v1/telemetry/clocks?limit=${safeLimit}`,
  );
  if (Array.isArray(data)) return data as ClockEntry[];
  if (
    data &&
    typeof data === "object" &&
    Array.isArray((data as { entries?: unknown }).entries)
  ) {
    return (data as { entries: ClockEntry[] }).entries;
  }
  return [];
}
