import { create } from "zustand";
import type {
  AssistantEvent,
  HealthResponse,
  ToolSchema,
} from "../../../../packages/contracts/src/index.ts";
import { useActStore } from "./act";

/** "interrupt" cancels the running turn; "queued" waits for it to finish. */
export type TurnMode = "interrupt" | "queued";

/** localStorage key holding the conversation the next turn belongs to. */
export const SESSION_STORAGE_KEY = "jarvis.sessionId";

/** One row in the Conversations screen, served by GET /v1/conversations. */
export interface ConversationSession {
  id: string;
  title: string;
  updatedAt: string;
  messageCount: number;
}

/**
 * Read the persisted conversation id, creating and storing one on first run.
 * A session id must survive a full app restart, so it lives in localStorage
 * next to `jarvis.turnMode` rather than only in memory.
 */
export function loadOrCreateSessionId(): string {
  try {
    const existing = window.localStorage.getItem(SESSION_STORAGE_KEY);
    if (existing) return existing;
    const created = crypto.randomUUID();
    window.localStorage.setItem(SESSION_STORAGE_KEY, created);
    return created;
  } catch {
    // Private mode / blocked storage: still give this run a usable session.
    return crypto.randomUUID();
  }
}

/** WebSocket `user_input` frame; exported so the payload is unit-testable. */
export interface UserInputPayload {
  type: "user_input";
  text: string;
  conversation_id: string;
  request_id: string;
  model?: string;
  mode: TurnMode;
}

/** Build the WS turn frame, always scoped to the active conversation id. */
export function buildUserInputPayload(
  text: string,
  conversationId: string,
  requestId: string,
  model: string | null | undefined,
  mode: TurnMode,
): UserInputPayload {
  return {
    type: "user_input",
    text,
    conversation_id: conversationId,
    request_id: requestId,
    ...(model ? { model } : {}),
    mode,
  };
}

/**
 * Authoritative voice-pipeline state. Exactly one value describes what the
 * voice stack is doing; the orb, mic button and audio meter read this instead
 * of composing ad-hoc flags (`isRecording || micListening`), which used to
 * leave the orb floating while no turn was ever accepted.
 *
 *   off          nothing is capturing or speaking
 *   arming       mic/permission is being opened, capture has not started yet
 *   listening    mic is open (hands-free waiting, or capture in progress)
 *   capturing    a clip is actively being recorded
 *   transcribing the clip is being turned into text
 *   thinking     the turn was submitted and the model is working
 *   speaking     JARVIS's own TTS output is audible
 */
export type VoiceState =
  | "off"
  | "arming"
  | "listening"
  | "capturing"
  | "transcribing"
  | "thinking"
  | "speaking";

/** Which pipeline owns a voice-state transition. */
export type VoiceStateSource = "capture" | "speech";

/** States where a microphone pipeline owns the voice UI. */
export function isCaptureVoiceState(state: VoiceState): boolean {
  return (
    state === "arming" ||
    state === "listening" ||
    state === "capturing" ||
    state === "transcribing"
  );
}

/** States where the assistant's own output owns the voice UI. */
export function isSpeechVoiceState(state: VoiceState): boolean {
  return state === "speaking" || state === "thinking";
}

/** True while a microphone stream should be treated as open. */
export function voiceStateMicOpen(state: VoiceState): boolean {
  return state === "listening" || state === "capturing";
}

/** States the mic indicator / orb should render as "listening". */
export function voiceStateShowsListening(state: VoiceState): boolean {
  return isCaptureVoiceState(state);
}

/**
 * Resolve a requested transition. The capture pipeline owns the pipeline, so
 * it may always take the voice UI (barge-in turns "speaking" into
 * "capturing"). The speech pipeline may start/stop speaking and thinking, but
 * must never clobber an in-flight capture; it also may not clear a steady
 * hands-free "listening" state (the mic is genuinely still open).
 */
export function resolveVoiceState(
  current: VoiceState,
  next: VoiceState,
  source: VoiceStateSource,
): VoiceState {
  if (next === current) return current;
  if (source === "capture") return next;
  if (
    current === "arming" ||
    current === "capturing" ||
    current === "transcribing"
  ) {
    return current;
  }
  if (next === "off" && current === "listening") return current;
  return next;
}

/** Hard ceilings so the voice UI can never stick in a transient state. */
export const VOICE_STATE_TIMEOUTS: Record<VoiceState, number> = {
  off: 0,
  // Hands-free listening is intentionally open-ended.
  listening: 0,
  // "speaking" is bounded by the App's speech safety net.
  speaking: 0,
  arming: 5_000,
  capturing: 20_000,
  transcribing: 60_000,
  thinking: 90_000,
};

export type VoiceStateTimeoutAction =
  | { kind: "none" }
  | { kind: "off"; reason: string }
  | { kind: "force_stop"; next: VoiceState; reason: string }
  | {
      kind: "error";
      next: VoiceState;
      code: string;
      message: string;
      reason: string;
    };

/**
 * Pure timeout policy: given the current voice state and how long it has been
 * held, decide what the watchdog must do. Never mutates anything, so it can be
 * unit-tested without timers.
 */
export function voiceStateTimeout(
  state: VoiceState,
  enteredAtMs: number,
  nowMs: number,
): VoiceStateTimeoutAction {
  const limit = VOICE_STATE_TIMEOUTS[state];
  if (limit === 0) return { kind: "none" };
  const heldMs = nowMs - enteredAtMs;
  if (heldMs < limit) return { kind: "none" };
  const reason = `state=${state} heldMs=${Math.max(0, Math.round(heldMs))}`;
  if (state === "capturing") {
    return { kind: "force_stop", next: "transcribing", reason };
  }
  if (state === "thinking") {
    return {
      kind: "error",
      next: "off",
      code: "voice_state_timeout",
      message:
        "JARVIS did not finish thinking within 90s. Voice turned off — try again or type.",
      reason,
    };
  }
  return { kind: "off", reason };
}

/** Debounce window for the single non-blocking voice status line. */
export const VOICE_STATUS_DEDUPE_MS = 4_000;

/**
 * True when a new status line is worth publishing. Identical messages are
 * always suppressed (hands-free clips reject constantly); a different message
 * is only suppressed when it arrives within the debounce window, so a flapping
 * loop cannot rewrite the status field on every VAD blip.
 */
export function shouldPublishVoiceStatus(
  current: string | null,
  currentAtMs: number,
  next: string | null,
  nowMs: number,
): boolean {
  if (next === current) return false;
  if (next === null) return current !== null;
  if (current === null) return true;
  return nowMs - currentAtMs >= VOICE_STATUS_DEDUPE_MS;
}

/** One diagnostic hop in the voice pipeline (see store.voiceTrace). */
export interface VoiceTraceEntry {
  /** Epoch ms when the hop happened. */
  at: number;
  /** Short hop name, e.g. "hf_kick", "vad_reject", "ws_send", "turn_done". */
  hop: string;
  /** Free-form context: counts, reasons, byte sizes, ids. */
  detail?: string;
}

/** Cap the in-memory trace so a long session cannot grow unbounded. */
const VOICE_TRACE_LIMIT = 80;

export type AssistantStateStrict =
  | "booting"
  | "checking_dependencies"
  | "idle"
  | "wake_word_listening"
  | "recording"
  | "transcribing"
  | "thinking"
  | "proposing_action"
  | "awaiting_approval"
  | "executing"
  | "speaking"
  | "cancelling"
  | "offline"
  | "degraded"
  | "error";

interface Message {
  id: string;
  role: "user" | "assistant" | "system";
  text: string;
  timestamp: string;
  turn_id?: string;
  is_final?: boolean;
  citations?: string[];
}

interface ApprovalCard {
  request_id: string;
  tool_id: string;
  arguments: Record<string, unknown>;
  risk_level: number;
  reason: string;
  expected_effect: string;
  status: "pending" | "approved_once" | "remembered" | "denied" | "cancelled";
}

interface LatencyMetric {
  name: string;
  duration_ms: number;
  turn_id?: string;
}

interface AssistantStore {
  // Connection / sidecar
  sidecarConnected: boolean;
  setSidecarConnected: (connected: boolean) => void;
  sidecarUrl: string | null;
  setSidecarUrl: (url: string | null) => void;
  authToken: string | null;
  setAuthToken: (token: string | null) => void;
  health: HealthResponse | null;
  setHealth: (health: HealthResponse | null) => void;

  // State machine
  state: AssistantStateStrict;
  setState: (state: AssistantStateStrict) => void;
  previousState: AssistantStateStrict | null;

  // Ollama
  ollamaHealthy: boolean;
  setOllamaHealthy: (healthy: boolean) => void;
  installedModels: string[];
  setInstalledModels: (models: string[]) => void;
  selectedModel: string | null;
  setSelectedModel: (model: string | null) => void;

  // Engine + audio capability status (from /health)
  engineActive: string | null;
  setEngineActive: (engine: string | null) => void;
  audioStatus: {
    stt_provider: string;
    stt_model: string;
    stt_installed: boolean;
    tts_provider: string;
    tts_installed: boolean;
  } | null;
  setAudioStatus: (
    status: {
      stt_provider: string;
      stt_model: string;
      stt_installed: boolean;
      tts_provider: string;
      tts_installed: boolean;
    } | null,
  ) => void;
  speechEnabled: boolean;
  setSpeechEnabled: (enabled: boolean) => void;
  isSpeaking: boolean;
  setIsSpeaking: (speaking: boolean) => void;
  /**
   * Epoch ms of the last moment speechSynthesis became fully quiet
   * (speaking and pending both false). 0 = speech is live (or was never
   * queued). Updated by the App speech pipeline; the hands-free echo gate
   * reads it because the isSpeaking flag flickers between queued
   * utterances.
   */
  speechSettledAt: number;
  setSpeechSettledAt: (at: number) => void;
  speechCancelled: boolean;
  setSpeechCancelled: (cancelled: boolean) => void;
  continuousListening: boolean;
  setContinuousListening: (enabled: boolean) => void;
  /** How a new turn is handled while a previous one is still running. */
  turnMode: TurnMode;
  setTurnMode: (mode: TurnMode) => void;
  browserSttEnabled: boolean;
  setBrowserSttEnabled: (enabled: boolean) => void;
  dictationMode: boolean;
  setDictationMode: (enabled: boolean) => void;
  muted: boolean;
  setMuted: (muted: boolean) => void;

  /**
   * Ordered record of the last voice hops (capture → transcript → submit →
   * socket → turn → render). Purely diagnostic: it lets a failing run name
   * the exact hop that dropped the turn instead of "heard nothing".
   */
  voiceTrace: VoiceTraceEntry[];
  pushVoiceTrace: (hop: string, detail?: string) => void;
  clearVoiceTrace: () => void;

  // Mic / audio
  micEnabled: boolean;
  setMicEnabled: (enabled: boolean) => void;
  micPermissionGranted: boolean;
  setMicPermissionGranted: (granted: boolean) => void;
  /**
   * Authoritative voice-pipeline state (see VoiceState). Every mic/TTS
   * transition writes it through setVoiceState so the orb and mic button can
   * never disagree with the real pipeline.
   */
  voiceState: VoiceState;
  /** Epoch ms when voiceState was last entered (drives hard timeouts). */
  voiceStateEnteredAt: number;
  /** Pipeline that last wrote voiceState. */
  voiceStateSource: VoiceStateSource | null;
  setVoiceState: (state: VoiceState, source?: VoiceStateSource) => void;
  /**
   * Single, debounced, non-blocking status line for the voice pipeline
   * ("Voice clip discarded", "Still listening…"). Hands-free never toasts.
   */
  voiceStatus: string | null;
  voiceStatusAt: number;
  setVoiceStatus: (message: string | null) => void;
  /** Last reply handed to TTS, used by the echo-similarity guard. */
  lastSpokenReply: string;
  setLastSpokenReply: (text: string) => void;
  /**
   * Backwards-compatible mirror of "a mic stream is open". Kept in lock-step
   * by setVoiceState; prefer reading voiceState in new code.
   */
  micListening: boolean;
  setMicListening: (listening: boolean) => void;
  audioLevel: number;
  setAudioLevel: (level: number) => void;
  audioLevelUser: number;
  setAudioLevelUser: (level: number) => void;
  audioLevelAi: number;
  setAudioLevelAi: (level: number) => void;
  inputDeviceId: string | null;
  setInputDeviceId: (id: string | null) => void;
  outputDeviceId: string | null;
  setOutputDeviceId: (id: string | null) => void;

  // Conversation
  messages: Message[];
  addMessage: (message: Message) => void;
  setMessages: (messages: Message[]) => void;
  clearMessages: () => void;
  currentTurnId: string | null;
  setCurrentTurnId: (id: string | null) => void;
  streamingText: string;
  setStreamingText: (text: string) => void;
  appendStreamingText: (delta: string) => void;

  // Persisted conversation sessions (Phase 5)
  activeConversationId: string;
  setActiveConversationId: (id: string) => void;
  conversationSessions: ConversationSession[];
  setConversationSessions: (sessions: ConversationSession[]) => void;
  /** Inline error for the Conversations screen; never thrown at the UI. */
  conversationsError: string | null;
  /** Start a brand-new persisted session (new id, empty transcript). */
  startNewSession: () => void;
  /** Refresh the session list from GET /v1/conversations. */
  loadConversationSessions: () => Promise<void>;
  /** Resume a session: replace messages with its persisted history. */
  loadConversation: (id: string) => Promise<void>;

  // Transcript (live)
  liveTranscript: string;
  setLiveTranscript: (text: string) => void;
  clearLiveTranscript: () => void;

  // Approvals
  pendingApproval: ApprovalCard | null;
  setPendingApproval: (card: ApprovalCard | null) => void;
  approvalHistory: ApprovalCard[];
  addApproval: (card: ApprovalCard) => void;

  // Latency
  latencyMetrics: LatencyMetric[];
  addLatencyMetric: (metric: LatencyMetric) => void;
  clearLatencyMetrics: () => void;

  // Errors
  lastError: { code: string; message: string; recoverable: boolean } | null;
  setLastError: (
    error: { code: string; message: string; recoverable: boolean } | null,
  ) => void;
  clearLastError: () => void;

  // Tools
  tools: ToolSchema[];
  setTools: (tools: ToolSchema[]) => void;

  // UI
  sidePanelOpen: boolean;
  setSidePanelOpen: (open: boolean) => void;
  activeScreen:
    | "home"
    | "conversations"
    | "memory"
    | "knowledge"
    | "automations"
    | "activity"
    | "models"
    | "settings";
  setActiveScreen: (screen: AssistantStore["activeScreen"]) => void;
  reducedMotion: boolean;
  setReducedMotion: (reduced: boolean) => void;

  // Event processing
  processEvent: (event: AssistantEvent) => void;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function compactText(value: unknown, maxLength = 120): string {
  if (typeof value !== "string") return "";
  const cleaned = value.replace(/\s+/g, " ").trim();
  if (!cleaned) return "";
  if (cleaned.length <= maxLength) return cleaned;
  return `${cleaned.slice(0, Math.max(0, maxLength - 1)).trimEnd()}…`;
}

/**
 * True when parsed JSON looks like a model pseudo tool call rather than a
 * user-facing answer: `{"action":"get_top_news","args":{...}}`,
 * `{"tool":"open_application","arguments":{...}}`, `{"tool_calls":[...]}`, etc.
 */
function looksLikePseudoToolCall(value: unknown): boolean {
  if (Array.isArray(value)) {
    return value.some((item) => looksLikePseudoToolCall(item));
  }
  const row = asRecord(value);
  if (!row) return false;
  const keys = Object.keys(row);
  const hasArgs =
    "args" in row ||
    "arguments" in row ||
    "parameters" in row ||
    "input" in row;
  const hasToolName =
    typeof row.tool === "string" ||
    typeof row.tool_id === "string" ||
    typeof row.tool_name === "string";
  if (hasToolName && hasArgs) return true;
  if (typeof row.action === "string" && (hasArgs || keys.length <= 2)) {
    return true;
  }
  if (
    typeof row.name === "string" &&
    ("args" in row || "arguments" in row || "parameters" in row)
  ) {
    return true;
  }
  if ("tool_calls" in row || "tool_call" in row) return true;
  return false;
}

function tryParseJson(text: string): { ok: true; value: unknown } | null {
  try {
    return { ok: true, value: JSON.parse(text) as unknown };
  } catch {
    return null;
  }
}

function findBalancedJsonEnd(text: string, start: number): number {
  const stack: string[] = [];
  let inString = false;
  let escaped = false;
  for (let i = start; i < text.length; i += 1) {
    const ch = text[i];
    if (inString) {
      if (escaped) escaped = false;
      else if (ch === "\\") escaped = true;
      else if (ch === '"') inString = false;
      continue;
    }
    if (ch === '"') {
      inString = true;
      continue;
    }
    if (ch === "{" || ch === "[") {
      stack.push(ch === "{" ? "}" : "]");
    } else if (ch === "}" || ch === "]") {
      if (stack.pop() !== ch) return -1;
      if (stack.length === 0) return i;
    }
  }
  return -1;
}

function stripInlinePseudoToolJson(text: string): string {
  let out = "";
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    if (ch === "{" || ch === "[") {
      const end = findBalancedJsonEnd(text, i);
      if (end > i) {
        const parsed = tryParseJson(text.slice(i, end + 1));
        if (parsed && looksLikePseudoToolCall(parsed.value)) {
          i = end + 1;
          if (out.endsWith(" ")) {
            while (i < text.length && text[i] === " ") i += 1;
          }
          continue;
        }
      }
    }
    out += ch;
    i += 1;
  }
  return out;
}

function splitFenceInfo(rawInfo: string): { lang: string; bodyPrefix: string } {
  const info = rawInfo.trim();
  if (!info) return { lang: "", bodyPrefix: "" };
  const match = /^([A-Za-z0-9_+-]+)(?:\s+([\s\S]*))?$/.exec(info);
  if (!match) return { lang: "", bodyPrefix: info };
  return {
    lang: (match[1] ?? "").toLowerCase(),
    bodyPrefix: match[2] ?? "",
  };
}

function isToolFence(rawInfo: string, rawBody: string): boolean {
  const { lang, bodyPrefix } = splitFenceInfo(rawInfo);
  const body = [bodyPrefix, rawBody.trim()].filter(Boolean).join("\n");
  if (lang === "json" || lang === "jsonc") return true;
  if (lang !== "") return false;
  const parsed = tryParseJson(body);
  if (parsed && looksLikePseudoToolCall(parsed.value)) return true;
  return (
    body.startsWith("{") &&
    /"(?:action|tool|tool_id|tool_name|tool_calls?)"\s*:/.test(body)
  );
}

function stripFencedToolBlocks(text: string): string {
  let out = "";
  let i = 0;
  while (i < text.length) {
    const tick = text.indexOf("```", i);
    const tilde = text.indexOf("~~~", i);
    if (tick < 0 && tilde < 0) {
      out += text.slice(i);
      break;
    }
    const start = tick < 0 ? tilde : tilde < 0 ? tick : Math.min(tick, tilde);
    const fence = text.slice(start, start + 3);
    out += text.slice(i, start);
    const after = start + 3;
    const newline = text.indexOf("\n", after);
    const lineEnd = newline < 0 ? text.length : newline;
    const close = text.indexOf(fence, after + 3);
    const inlineClose = close >= 0 && close < lineEnd;
    const infoEnd = inlineClose ? close : lineEnd;
    const rawInfo = text.slice(after, infoEnd).replace(/\r$/, "");
    const bodyStart = inlineClose
      ? close
      : newline < 0
        ? text.length
        : newline + 1;
    if (close < 0) {
      if (isToolFence(rawInfo, text.slice(bodyStart))) return out;
      out += text.slice(start);
      break;
    }
    const rawBody = inlineClose ? "" : text.slice(bodyStart, close);
    if (isToolFence(rawInfo, rawBody)) {
      i = close + 3;
      continue;
    }
    out += text.slice(start, close + 3);
    i = close + 3;
  }
  return out;
}

/**
 * Defensive display guard for assistant text. Removes fenced json blocks
 * (backtick and tilde fences) and unfenced JSON that looks like a pseudo
 * tool call, so a model failure can never render (or leave in history) raw
 * tool-call JSON as an answer.
 */
export function stripAssistantToolBlocks(text: string): string {
  if (!text) return "";
  let cleaned = stripFencedToolBlocks(text);
  cleaned = stripInlinePseudoToolJson(cleaned);
  return cleaned
    .split(/\r?\n/)
    .map((line) => line.replace(/[ \t]+$/g, ""))
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function describeResultItem(value: unknown): string {
  if (typeof value === "string") return compactText(value, 70);
  const row = asRecord(value);
  if (!row) return "";
  for (const key of ["title", "name", "headline", "text", "url", "path"]) {
    const text = compactText(row[key], 70);
    if (text) return text;
  }
  return "";
}

function summarizeList(
  items: unknown[],
  rawCount: unknown,
  noun: string,
): string {
  const count =
    typeof rawCount === "number" && Number.isFinite(rawCount)
      ? Math.max(0, Math.trunc(rawCount))
      : items.length;
  const plural = count === 1 ? noun : `${noun}s`;
  if (count === 0) return `no ${plural}`;
  const titles = items
    .map((item) => describeResultItem(item))
    .filter((title) => title !== "")
    .slice(0, 2);
  return titles.length > 0
    ? `${count} ${plural}: ${titles.join("; ")}`
    : `${count} ${plural}`;
}

function firstText(...values: unknown[]): string {
  for (const value of values) {
    const text = compactText(value, 90);
    if (text) return text;
  }
  return "";
}

/**
 * Compact, human-readable status for a tool_result row. Prefers structured
 * fields the tools actually return (news items/results, launched app/path,
 * opened URL, candidates) and never dumps raw JSON.
 */
export function summarizeToolResult(result: unknown): string {
  if (typeof result === "string") {
    const text = result.trim();
    if (!text || text.startsWith("{") || text.startsWith("[")) return "";
    return compactText(text);
  }
  const row = asRecord(result);
  if (!row) return "";

  const message = compactText(
    stripAssistantToolBlocks(
      typeof row.message === "string" ? row.message : "",
    ),
  );
  if (message) return message;

  if (Array.isArray(row.items)) {
    return summarizeList(row.items, row.count, "headline");
  }
  if (Array.isArray(row.headlines)) {
    return summarizeList(row.headlines, row.count, "headline");
  }
  if (Array.isArray(row.results)) {
    return summarizeList(row.results, row.count, "result");
  }

  const appLabel = firstText(
    row.application,
    row.app,
    row.label,
    row.name,
    row.query,
  );
  const location = firstText(row.path, row.target, row.executable);
  const url = firstText(row.hostname, row.url);

  if (row.opened === false) {
    const label = firstText(url, appLabel, location);
    return label ? `not opened: ${label}` : "not opened";
  }
  if (row.launched === false) {
    const label = firstText(appLabel, location, url);
    return label ? `not launched: ${label}` : "not launched";
  }
  if (row.opened === true) {
    const label = firstText(url, appLabel, location);
    return label ? `opened ${label}` : "opened";
  }
  if (row.launched === true) {
    const label =
      appLabel && location && appLabel !== location
        ? `${appLabel} (${location})`
        : firstText(appLabel, location, url);
    return label ? `launched ${label}` : "launched";
  }

  if (Array.isArray(row.candidates)) {
    const candidates = row.candidates
      .map((candidate) => describeResultItem(candidate))
      .filter((candidate) => candidate !== "")
      .slice(0, 4);
    if (candidates.length > 0) return `matches: ${candidates.join(", ")}`;
  }

  const countArrays: Array<[string, string]> = [
    ["apps", "app"],
    ["applications", "app"],
    ["windows", "window"],
    ["entries", "entry"],
    ["matches", "match"],
    ["monitors", "monitor"],
    ["networks", "network"],
    ["outcomes", "action"],
  ];
  for (const [key, noun] of countArrays) {
    const value = row[key];
    if (Array.isArray(value)) {
      return summarizeList(value, row.count, noun);
    }
  }

  if (typeof row.bytes === "number" && location) {
    return `${location} (${Math.max(0, Math.trunc(row.bytes))} bytes)`;
  }
  if (location) return location;
  return "";
}

/** Build the compact system row shown for a tool_result event. */
export function formatToolResultStatus(event: {
  tool_id: string;
  success: boolean;
  result?: unknown;
  error?: string;
}): string {
  const base = `Tool ${event.tool_id}: ${
    event.success ? "completed" : "failed"
  }`;
  if (!event.success) {
    const error = compactText(event.error, 140);
    return error ? `${base} — ${error}` : base;
  }
  const summary = summarizeToolResult(event.result);
  return summary ? `${base} — ${summary}` : base;
}

function parseConversationSession(value: unknown): ConversationSession | null {
  if (!value || typeof value !== "object") return null;
  const row = value as Record<string, unknown>;
  if (typeof row.id !== "string" || row.id === "") return null;
  return {
    id: row.id,
    title:
      typeof row.title === "string" && row.title.trim()
        ? row.title
        : "Untitled conversation",
    updatedAt: typeof row.updated_at === "string" ? row.updated_at : "",
    messageCount: typeof row.message_count === "number" ? row.message_count : 0,
  };
}

function parseConversationMessage(value: unknown): Message | null {
  if (!value || typeof value !== "object") return null;
  const row = value as Record<string, unknown>;
  if (
    row.role !== "user" &&
    row.role !== "assistant" &&
    row.role !== "system"
  ) {
    return null;
  }
  if (typeof row.text !== "string" || row.text === "") return null;
  const text =
    row.role === "assistant" ? stripAssistantToolBlocks(row.text) : row.text;
  if (text === "") return null;
  return {
    id:
      typeof row.id === "string" && row.id !== ""
        ? row.id
        : crypto.randomUUID(),
    role: row.role,
    text,
    timestamp:
      typeof row.timestamp === "string"
        ? row.timestamp
        : new Date().toISOString(),
    is_final: true,
  };
}

export const useAssistantStore = create<AssistantStore>((set, get) => ({
  // Connection
  sidecarConnected: false,
  setSidecarConnected: (connected) => set({ sidecarConnected: connected }),
  sidecarUrl: null,
  setSidecarUrl: (url) => set({ sidecarUrl: url }),
  authToken: null,
  setAuthToken: (token) => set({ authToken: token }),
  health: null,
  setHealth: (health) => set({ health }),

  // State machine
  state: "booting",
  setState: (state) => set((prev) => ({ state, previousState: prev.state })),
  previousState: null,

  // Ollama
  ollamaHealthy: false,
  setOllamaHealthy: (healthy) => set({ ollamaHealthy: healthy }),
  installedModels: [],
  setInstalledModels: (models) => set({ installedModels: models }),
  selectedModel: null,
  setSelectedModel: (model) => set({ selectedModel: model }),

  // Engine + audio capability status (from /health)
  engineActive: null,
  setEngineActive: (engine) => set({ engineActive: engine }),
  audioStatus: null,
  setAudioStatus: (status) => set({ audioStatus: status }),
  speechEnabled: true,
  setSpeechEnabled: (enabled) => set({ speechEnabled: enabled }),
  isSpeaking: false,
  setIsSpeaking: (speaking) => set({ isSpeaking: speaking }),
  speechSettledAt: 0,
  setSpeechSettledAt: (at) => set({ speechSettledAt: at }),
  speechCancelled: false,
  setSpeechCancelled: (cancelled) => set({ speechCancelled: cancelled }),
  continuousListening: false,
  setContinuousListening: (enabled) => set({ continuousListening: enabled }),
  turnMode: ((): TurnMode => {
    try {
      return window.localStorage.getItem("jarvis.turnMode") === "queued"
        ? "queued"
        : "interrupt";
    } catch {
      return "interrupt";
    }
  })(),
  setTurnMode: (mode) => {
    set({ turnMode: mode });
    try {
      window.localStorage.setItem("jarvis.turnMode", mode);
    } catch {
      // ignore
    }
  },
  voiceTrace: [],
  pushVoiceTrace: (hop, detail) => {
    const entry: VoiceTraceEntry = { at: Date.now(), hop, detail };
    set((prev) => ({
      voiceTrace: [...prev.voiceTrace, entry].slice(-VOICE_TRACE_LIMIT),
    }));
    // Also mirror to the console so a run can be captured without the UI.
    console.info(`[voice] ${hop}`, detail ?? "");
  },
  clearVoiceTrace: () => set({ voiceTrace: [] }),
  browserSttEnabled: ((): boolean => {
    try {
      return window.localStorage.getItem("jarvis.browserSttEnabled") === "true";
    } catch {
      return false;
    }
  })(),
  setBrowserSttEnabled: (enabled) => {
    set({ browserSttEnabled: enabled });
    try {
      window.localStorage.setItem("jarvis.browserSttEnabled", String(enabled));
    } catch {
      // ignore
    }
  },
  dictationMode: ((): boolean => {
    try {
      return window.localStorage.getItem("jarvis.dictationMode") === "true";
    } catch {
      return false;
    }
  })(),
  setDictationMode: (enabled) => {
    set({ dictationMode: enabled });
    try {
      window.localStorage.setItem("jarvis.dictationMode", String(enabled));
    } catch {
      // ignore
    }
  },
  muted: false,
  setMuted: (muted) => set({ muted }),

  // Mic / audio
  micEnabled: false,
  setMicEnabled: (enabled) => set({ micEnabled: enabled }),
  micPermissionGranted: false,
  setMicPermissionGranted: (granted) => set({ micPermissionGranted: granted }),
  voiceState: "off",
  voiceStateEnteredAt: 0,
  voiceStateSource: null,
  setVoiceState: (state, source = "capture") => {
    const prev = get();
    const resolved = resolveVoiceState(prev.voiceState, state, source);
    if (resolved === prev.voiceState) return;
    set({
      voiceState: resolved,
      voiceStateEnteredAt: Date.now(),
      voiceStateSource: source,
      micListening: voiceStateMicOpen(resolved),
    });
  },
  voiceStatus: null,
  voiceStatusAt: 0,
  setVoiceStatus: (message) => {
    const prev = get();
    const now = Date.now();
    if (
      !shouldPublishVoiceStatus(
        prev.voiceStatus,
        prev.voiceStatusAt,
        message,
        now,
      )
    ) {
      return;
    }
    set({ voiceStatus: message, voiceStatusAt: now });
  },
  lastSpokenReply: "",
  setLastSpokenReply: (text) => set({ lastSpokenReply: text }),
  micListening: false,
  setMicListening: (listening) => set({ micListening: listening }),
  audioLevel: 0,
  setAudioLevel: (level) =>
    set({ audioLevel: Math.min(1, Math.max(0, level)) }),
  audioLevelUser: 0,
  setAudioLevelUser: (level) =>
    set({ audioLevelUser: Math.min(1, Math.max(0, level)) }),
  audioLevelAi: 0,
  setAudioLevelAi: (level) =>
    set({ audioLevelAi: Math.min(1, Math.max(0, level)) }),
  inputDeviceId: ((): string | null => {
    try {
      return window.localStorage.getItem("jarvis.inputDeviceId");
    } catch {
      return null;
    }
  })(),
  setInputDeviceId: (id) => set({ inputDeviceId: id }),
  outputDeviceId: null,
  setOutputDeviceId: (id) => set({ outputDeviceId: id }),

  // Conversation
  messages: [],
  addMessage: (message) => {
    const next =
      message.role === "assistant"
        ? { ...message, text: stripAssistantToolBlocks(message.text) }
        : message;
    if (next.text === "") return;
    set((prev) => ({ messages: [...prev.messages, next] }));
  },
  setMessages: (messages) => set({ messages }),
  clearMessages: () => set({ messages: [], streamingText: "" }),
  currentTurnId: null,
  setCurrentTurnId: (id) => set({ currentTurnId: id }),
  streamingText: "",
  setStreamingText: (text) => set({ streamingText: text }),
  appendStreamingText: (delta) =>
    set((prev) => ({ streamingText: prev.streamingText + delta })),

  // Persisted conversation sessions (Phase 5)
  activeConversationId: loadOrCreateSessionId(),
  setActiveConversationId: (id) => {
    set({ activeConversationId: id });
    try {
      window.localStorage.setItem(SESSION_STORAGE_KEY, id);
    } catch {
      // ignore
    }
  },
  conversationSessions: [],
  setConversationSessions: (sessions) =>
    set({ conversationSessions: sessions }),
  conversationsError: null,
  startNewSession: () => {
    const id = crypto.randomUUID();
    set({
      activeConversationId: id,
      messages: [],
      streamingText: "",
      liveTranscript: "",
      conversationsError: null,
    });
    try {
      window.localStorage.setItem(SESSION_STORAGE_KEY, id);
    } catch {
      // ignore
    }
  },
  loadConversationSessions: async () => {
    const { sidecarUrl, authToken } = get();
    if (!sidecarUrl || !authToken) {
      set({
        conversationsError:
          "Sidecar is not connected, so saved conversations cannot load.",
      });
      return;
    }
    try {
      const res = await fetch(`${sidecarUrl}/v1/conversations`, {
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (!res.ok) throw new Error(`history HTTP ${res.status}`);
      const data: unknown = await res.json();
      const rows =
        data && typeof data === "object" && "conversations" in data
          ? (data as { conversations?: unknown }).conversations
          : [];
      const sessions: ConversationSession[] = Array.isArray(rows)
        ? rows.flatMap((row) => {
            const session = parseConversationSession(row);
            return session ? [session] : [];
          })
        : [];
      set({ conversationSessions: sessions, conversationsError: null });
    } catch (err) {
      set({
        conversationsError: `Could not load saved conversations: ${String(err)}`,
      });
    }
  },
  loadConversation: async (id) => {
    const { sidecarUrl, authToken } = get();
    if (!sidecarUrl || !authToken) {
      set({
        conversationsError:
          "Sidecar is not connected, so this conversation cannot load.",
      });
      return;
    }
    try {
      const res = await fetch(
        `${sidecarUrl}/v1/conversations/${encodeURIComponent(id)}`,
        { headers: { Authorization: `Bearer ${authToken}` } },
      );
      if (!res.ok) throw new Error(`history HTTP ${res.status}`);
      const data: unknown = await res.json();
      const rows =
        data && typeof data === "object" && "messages" in data
          ? (data as { messages?: unknown }).messages
          : [];
      const messages: Message[] = Array.isArray(rows)
        ? rows.flatMap((row) => {
            const message = parseConversationMessage(row);
            return message ? [message] : [];
          })
        : [];
      set({
        messages,
        streamingText: "",
        activeConversationId: id,
        conversationsError: null,
      });
      try {
        window.localStorage.setItem(SESSION_STORAGE_KEY, id);
      } catch {
        // ignore
      }
    } catch (err) {
      set({
        conversationsError: `Could not load this conversation: ${String(err)}`,
      });
    }
  },

  // Transcript
  liveTranscript: "",
  setLiveTranscript: (text) => set({ liveTranscript: text }),
  clearLiveTranscript: () => set({ liveTranscript: "" }),

  // Approvals
  pendingApproval: null,
  setPendingApproval: (card) => set({ pendingApproval: card }),
  approvalHistory: [],
  addApproval: (card) =>
    set((prev) => ({ approvalHistory: [...prev.approvalHistory, card] })),

  // Latency
  latencyMetrics: [],
  addLatencyMetric: (metric) =>
    set((prev) => ({ latencyMetrics: [...prev.latencyMetrics, metric] })),
  clearLatencyMetrics: () => set({ latencyMetrics: [] }),

  // Errors
  lastError: null,
  setLastError: (error) => set({ lastError: error }),
  clearLastError: () => set({ lastError: null }),

  // Tools
  tools: [],
  setTools: (tools) => set({ tools }),

  // UI
  sidePanelOpen: false,
  setSidePanelOpen: (open) => set({ sidePanelOpen: open }),
  activeScreen: "home",
  setActiveScreen: (screen) => set({ activeScreen: screen }),
  reducedMotion: false,
  setReducedMotion: (reduced) => set({ reducedMotion: reduced }),

  // Event processing
  processEvent: (event: AssistantEvent) => {
    const state = get();
    // Voice turns can arrive with a backend turn_id that differs from the
    // optimistic local one. Fall back to text+time dedupe so the same spoken
    // sentence is not rendered twice. Short window keeps genuine repeats.
    const TRANSCRIPT_DEDUPE_WINDOW_MS = 8000;
    switch (event.type) {
      case "session":
        // The sidecar cannot change the active conversation: it asks, and the
        // store switches. "new" clears the thread, "resume" reopens the most
        // recent conversation other than the one in use.
        void (async () => {
          if (event.action === "new") {
            get().startNewSession();
            return;
          }
          if (get().conversationSessions.length === 0) {
            await get().loadConversationSessions();
          }
          const target = get().conversationSessions.find(
            (session) => session.id !== get().activeConversationId,
          );
          if (target) {
            await get().loadConversation(target.id);
          }
        })();
        break;
      case "state_transition":
        set({
          state: (event.to_state ?? "idle") as AssistantStateStrict,
          previousState: state.state,
        });
        break;
      case "transcript":
        if (event.role === "user" && event.is_final) {
          // The frontend echoes the user's message locally at send time
          // (turn_id = request_id) so typed input is visible immediately
          // even when the backend's serial WS loop is busy; skip the
          // duplicate here when the backend confirms the same turn.
          const echoedTurnId = event.turn_id ?? "";
          const normalizedText = event.text.trim().toLowerCase();
          const now = Date.now();
          const alreadyEchoedLocally =
            (echoedTurnId !== "" &&
              state.messages.some(
                (m) => m.role === "user" && m.turn_id === echoedTurnId,
              )) ||
            (normalizedText !== "" &&
              state.messages.some(
                (m) =>
                  m.role === "user" &&
                  m.text.trim().toLowerCase() === normalizedText &&
                  now - Date.parse(m.timestamp) < TRANSCRIPT_DEDUPE_WINDOW_MS,
              ));
          set({
            liveTranscript: event.text,
            ...(alreadyEchoedLocally
              ? {}
              : {
                  messages: [
                    ...state.messages,
                    {
                      id: crypto.randomUUID(),
                      role: "user",
                      text: event.text,
                      timestamp: new Date().toISOString(),
                      turn_id: event.turn_id,
                      is_final: true,
                    },
                  ],
                }),
            streamingText: "",
          });
        } else if (event.role === "assistant" && event.is_final) {
          const cleaned = stripAssistantToolBlocks(event.text);
          set({
            ...(cleaned
              ? {
                  messages: [
                    ...state.messages,
                    {
                      id: crypto.randomUUID(),
                      role: "assistant",
                      text: cleaned,
                      timestamp: new Date().toISOString(),
                      turn_id: event.turn_id,
                      is_final: true,
                    },
                  ],
                }
              : {}),
            streamingText: "",
          });
        }
        break;
      case "stream_chunk":
        set((prev) => ({ streamingText: prev.streamingText + event.delta }));
        break;
      case "tool_proposal":
        set({
          pendingApproval: {
            request_id: event.request_id,
            tool_id: event.tool_id,
            arguments: event.arguments,
            risk_level: event.risk_level,
            reason: event.reason,
            expected_effect: event.expected_effect,
            status: "pending",
          },
        });
        break;
      case "tool_result":
        set({
          messages: [
            ...state.messages,
            {
              id: crypto.randomUUID(),
              role: "system",
              text: formatToolResultStatus(event),
              timestamp: new Date().toISOString(),
            },
          ],
        });
        if (event.tool_id === "act") {
          useActStore.getState().handleToolResult(event.result);
        }
        break;
      case "act_state":
        useActStore.getState().applyActState({
          mode: event.mode,
          pending: event.pending,
          tasks: event.tasks,
          notes: event.notes,
        });
        break;
      case "approval":
        set((prev) => ({
          pendingApproval:
            prev.pendingApproval?.request_id === event.request_id
              ? {
                  ...(prev.pendingApproval ?? {
                    request_id: "",
                    tool_id: "",
                    arguments: {},
                    risk_level: 0,
                    reason: "",
                    expected_effect: "",
                  }),
                  status: event.decision,
                }
              : null,
          approvalHistory: [
            ...prev.approvalHistory,
            {
              request_id: event.request_id,
              tool_id: "",
              arguments: {},
              risk_level: 0,
              reason: "",
              expected_effect: "",
              status: event.decision,
            },
          ],
        }));
        break;
      case "assistant_error":
        set({
          lastError: {
            code: event.code,
            message: event.message,
            recoverable: event.recoverable,
          },
          state: event.recoverable ? state.state : "error",
        });
        break;
      case "audio_level":
        set({
          audioLevel: event.level,
          audioLevelUser: event.level,
        });
        break;
      case "latency_metric":
        set((prev) => ({
          latencyMetrics: [...prev.latencyMetrics, event],
        }));
        break;
      case "model_status":
        set({
          ollamaHealthy: event.healthy,
          installedModels: event.installed,
          selectedModel: event.selected ?? state.selectedModel,
        });
        break;
    }
  },
}));
