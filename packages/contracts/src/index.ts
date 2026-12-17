// Shared assistant state machine events and schemas.
// These schemas are mirrored in services/assistant (Python/Pydantic) for
// IPC contract parity between the Tauri Rust boundary and the Python sidecar.

export const AssistantState = {
  booting: "booting",
  checking_dependencies: "checking_dependencies",
  idle: "idle",
  wake_word_listening: "wake_word_listening",
  recording: "recording",
  transcribing: "transcribing",
  thinking: "thinking",
  proposing_action: "proposing_action",
  awaiting_approval: "awaiting_approval",
  executing: "executing",
  speaking: "speaking",
  cancelling: "cancelling",
  offline: "offline",
  degraded: "degraded",
  error: "error",
} as const;

export type AssistantState =
  (typeof AssistantState)[keyof typeof AssistantState];

export interface StateTransitionEvent {
  type: "state_transition";
  from_state: AssistantState;
  to_state: AssistantState;
  timestamp: string;
  request_id?: string;
  conversation_id?: string;
}

export interface AssistantErrorEvent {
  type: "assistant_error";
  code: string;
  message: string;
  recoverable: boolean;
  retry_available: boolean;
  request_id?: string;
  conversation_id?: string;
}

export interface LatencyMetricEvent {
  type: "latency_metric";
  name:
    | "wake_detection"
    | "transcription"
    | "first_llm_token"
    | "total_llm"
    | "first_audio"
    | "total_turn";
  duration_ms: number;
  turn_id?: string;
}

export interface AudioLevelEvent {
  type: "audio_level";
  level: number; // 0.0 to 1.0
  device_id?: string;
}

export interface ToolProposalEvent {
  type: "tool_proposal";
  tool_id: string;
  arguments: Record<string, unknown>;
  risk_level: number;
  reason: string;
  expected_effect: string;
  request_id: string;
  conversation_id?: string;
}

export type ToolVerdict = "done" | "unverified" | "failed" | "ask" | "started";

export interface ToolResultEvent {
  type: "tool_result";
  tool_id: string;
  success: boolean;
  result?: unknown;
  error?: string;
  duration_ms: number;
  request_id: string;
  conversation_id?: string;
  verdict?: ToolVerdict;
}

export interface ApprovalEvent {
  type: "approval";
  request_id: string;
  decision: "approved_once" | "remembered" | "denied" | "cancelled";
  conversation_id?: string;
}

export interface TranscriptEvent {
  type: "transcript";
  role: "user" | "assistant";
  text: string;
  is_final: boolean;
  turn_id?: string;
}

export interface StreamChunkEvent {
  type: "stream_chunk";
  delta: string;
  turn_id?: string;
}

export interface ModelStatusEvent {
  type: "model_status";
  installed: string[];
  selected?: string;
  healthy: boolean;
  error?: string;
}

export interface SessionEvent {
  type: "session";
  action: "new" | "resume";
  conversation_id?: string;
}

export type AssistantEvent =
  | StateTransitionEvent
  | AssistantErrorEvent
  | LatencyMetricEvent
  | AudioLevelEvent
  | ToolProposalEvent
  | ToolResultEvent
  | ApprovalEvent
  | TranscriptEvent
  | StreamChunkEvent
  | ModelStatusEvent
  | SessionEvent
  | ActStateEvent;

export interface ToolSchema {
  id: string;
  name: string;
  description: string;
  input_schema: Record<string, unknown>; // JSON Schema (strict)
  result_schema: Record<string, unknown>; // JSON Schema (strict)
  risk_level: 0 | 1 | 2 | 3;
  permission_category: string;
  timeout_ms: number;
  dry_run_capable: boolean;
}

export interface StartSidecarRequest {
  port: number;
  auth_token: string;
}

export interface HealthResponse {
  status: "healthy" | "degraded" | "unhealthy";
  sidecar_uptime_ms?: number;
  ollama_healthy: boolean;
  version: string;
}

export const RISK_LEVEL_DESCRIPTIONS: Record<number, string> = {
  0: "Conversational / read-only calculation — no approval needed.",
  1: "Reads from explicitly approved resources — approval may be remembered per category.",
  2: "Creates or changes local data; opens applications or URLs — preview required unless a narrow remembered rule exists.",
  3: "Destructive, security-sensitive, financial, credential-related, or privacy-sensitive — denied by default in this version.",
};

// ---------------------------------------------------------------------------
// Desktop action ("act") companion contracts.
// These mirror the JSON payloads served by jarvis.act / jarvis.userdata /
// jarvis.diagnostics / jarvis.telemetry. Field names stay snake_case to match
// the Python sidecar payloads verbatim; optional fields are permissive so
// partial or evolving payloads still type-check.
// ---------------------------------------------------------------------------

export type ActMode = "dry_run" | "background" | "drive" | "guide";

export const ACT_MODES: readonly ActMode[] = [
  "dry_run",
  "background",
  "drive",
  "guide",
];

export type ActOutcomeStatus =
  | "planned"
  | "done"
  | "failed"
  | "skipped"
  | "blocked"
  | "awaiting_confirmation"
  | "annotated";

export interface Annotation {
  kind: string;
  x?: number | null;
  y?: number | null;
  w?: number | null;
  h?: number | null;
  x2?: number | null;
  y2?: number | null;
  r?: number | null;
  text?: string;
  color?: string;
  category?: string;
  [key: string]: unknown;
}

export interface ActOutcome {
  line: number;
  raw: string;
  verb: string;
  status: ActOutcomeStatus | string;
  message?: string;
  annotation?: Annotation | null;
  data?: Record<string, unknown>;
}

export interface PendingConfirmation {
  id: string;
  command_line: number;
  command_raw: string;
  reason: string;
  /** Epoch seconds when the confirmation expires. */
  expires_at: number;
  ttl_s: number;
}

export interface ActTask {
  title: string;
  status: string;
  active?: boolean;
}

export interface ActRunResult {
  ok: boolean;
  mode: ActMode;
  outcomes: ActOutcome[];
  annotations: Annotation[];
  pending?: PendingConfirmation | null;
  spoken?: string[];
  notes?: string[];
  done?: string | null;
  telemetry?: Record<string, unknown>;
  /** Optional; some payloads carry the task list alongside the result. */
  tasks?: ActTask[];
}

export interface ActState {
  mode: ActMode;
  pending: PendingConfirmation | null;
  tasks: ActTask[];
  notes: string[];
}

export interface ActStateEvent {
  type: "act_state";
  mode: ActMode;
  pending: PendingConfirmation | null;
  tasks: ActTask[];
  notes: string[];
  timestamp: string;
  request_id: string;
  conversation_id: string;
}

/** Extra knobs accepted by POST /v1/act/run. */
export interface ActRunExtra {
  elements?: Array<Record<string, unknown>>;
  screen_bounds?: Record<string, number>;
  front_app?: string;
  compose_like?: boolean;
  sensitive_field?: boolean;
  danger_target?: boolean;
  /** Accepted for wire compatibility; the server ignores it and gates confirmations. */
  confirm_enabled?: boolean;
  /** Accepted for wire compatibility; only /v1/act/confirm can approve a gated step. */
  confirmed?: boolean;
}

export interface UserBookmark {
  name: string;
  url: string;
  aliases?: string[];
}

export interface UserShortcut {
  phrase: string;
  keys: string;
  description?: string;
}

export interface UserApp {
  name: string;
  target: string;
  aliases?: string[];
}

export interface UserDataSnapshot {
  bookmarks: UserBookmark[];
  shortcuts: UserShortcut[];
  apps: UserApp[];
  app_notes: Record<string, string[]>;
  preferences: Record<string, string>;
}

export type DoctorCheckStatus = "ok" | "warn" | "fail";

export interface DoctorCheck {
  id: string;
  label: string;
  status: DoctorCheckStatus | string;
  detail?: string;
  fix?: string;
}

export interface DoctorReport {
  healthy: boolean;
  checks: DoctorCheck[];
  generated_at: string;
  platform: string;
}

export interface ClockEntry {
  timestamp: string;
  observation_ms: number;
  transport_ms: number;
  inference_ms: number;
  dispatch_ms: number;
  app_response_ms: number;
  feedback_ms: number;
  total_ms: number;
  turn_id?: string | null;
  mode?: string | null;
  detail?: Record<string, unknown>;
}

export interface ClocksResponse {
  entries: ClockEntry[];
}
