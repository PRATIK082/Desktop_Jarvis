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

/** Strip wrapper artifacts from a summary field and reject raw JSON blobs. */
function cleanSummaryField(value: unknown, maxLength: number): string {
  if (typeof value !== "string") return "";
  const cleaned = stripAssistantToolBlocks(value).trim();
  if (!cleaned) return "";
  if (cleaned.startsWith("{") || cleaned.startsWith("[")) return "";
  return compactText(cleaned, maxLength);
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

function skipSpaces(text: string, start: number, limit = text.length): number {
  let i = start;
  while (i < limit && /\s/.test(text[i] ?? "")) i += 1;
  return i;
}

interface LiteralParseResult {
  value: unknown;
  end: number;
}

/**
 * Tolerant parser for the two shapes models leak wrappers in: JSON-ish double
 * quoted literals and Python repr (`{'tool_calls': [], 'text': '...'}`).
 * Only ever called at a structural position, returns null on malformed input.
 */
function parseStringLiteral(
  text: string,
  start: number,
): LiteralParseResult | null {
  const quote = text[start];
  if (quote !== '"' && quote !== "'") return null;
  let out = "";
  let i = start + 1;
  while (i < text.length) {
    const ch = text[i];
    if (ch === "\\") {
      const next = text[i + 1];
      if (next === undefined) return null;
      if (next === "n") out += "\n";
      else if (next === "r") out += "\r";
      else if (next === "t") out += "\t";
      else if (next === "b") out += "\b";
      else if (next === "f") out += "\f";
      else if (next === "u" || next === "x") {
        const size = next === "u" ? 4 : 2;
        const hex = text.slice(i + 2, i + 2 + size);
        if (hex.length === size && /^[0-9a-fA-F]+$/.test(hex)) {
          out += String.fromCharCode(parseInt(hex, 16));
          i += 2 + size;
          continue;
        }
        out += next;
      } else {
        out += next;
      }
      i += 2;
      continue;
    }
    if (ch === quote) return { value: out, end: i + 1 };
    out += ch;
    i += 1;
  }
  return null;
}

function parseListLiteral(
  text: string,
  start: number,
  close: "]" | ")",
): LiteralParseResult | null {
  const values: unknown[] = [];
  let i = start + 1;
  i = skipSpaces(text, i);
  if (text[i] === close) return { value: values, end: i + 1 };
  while (i < text.length) {
    i = skipSpaces(text, i);
    const parsed = parseLiteral(text, i);
    if (!parsed) return null;
    values.push(parsed.value);
    i = skipSpaces(text, parsed.end);
    if (text[i] === ",") {
      i = skipSpaces(text, i + 1);
      if (text[i] === close) return { value: values, end: i + 1 };
      continue;
    }
    if (text[i] === close) return { value: values, end: i + 1 };
    return null;
  }
  return null;
}

function parseDictLiteral(
  text: string,
  start: number,
): LiteralParseResult | null {
  const record: Record<string, unknown> = {};
  let i = start + 1;
  i = skipSpaces(text, i);
  if (text[i] === "}") return { value: record, end: i + 1 };
  while (i < text.length) {
    i = skipSpaces(text, i);
    let key = "";
    const ch = text[i];
    if (ch === '"' || ch === "'") {
      const parsedKey = parseStringLiteral(text, i);
      if (!parsedKey) return null;
      key = String(parsedKey.value);
      i = parsedKey.end;
    } else {
      const match = /^[A-Za-z_$][A-Za-z0-9_$-]*/.exec(text.slice(i));
      if (!match || !match[0]) return null;
      key = match[0];
      i += match[0].length;
    }
    i = skipSpaces(text, i);
    if (text[i] !== ":") return null;
    i = skipSpaces(text, i + 1);
    const parsedValue = parseLiteral(text, i);
    if (!parsedValue) return null;
    record[key] = parsedValue.value;
    i = skipSpaces(text, parsedValue.end);
    if (text[i] === ",") {
      i = skipSpaces(text, i + 1);
      if (text[i] === "}") return { value: record, end: i + 1 };
      continue;
    }
    if (text[i] === "}") return { value: record, end: i + 1 };
    return null;
  }
  return null;
}

function parseLiteral(text: string, start: number): LiteralParseResult | null {
  const ch = text[start];
  if (ch === undefined) return null;
  if (ch === '"' || ch === "'") return parseStringLiteral(text, start);
  if (ch === "{") return parseDictLiteral(text, start);
  if (ch === "[") return parseListLiteral(text, start, "]");
  if (ch === "(") return parseListLiteral(text, start, ")");
  if (ch === "-" || ch === "+" || /[0-9]/.test(ch)) {
    const match = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?/.exec(
      text.slice(start),
    );
    if (match && match[0]) {
      return { value: Number(match[0]), end: start + match[0].length };
    }
  }
  for (const [token, value] of [
    ["True", true],
    ["False", false],
    ["None", null],
    ["true", true],
    ["false", false],
    ["null", null],
  ] as const) {
    if (text.startsWith(token, start)) {
      const after = text[start + token.length];
      if (after === undefined || /[\s,\]})]/.test(after)) {
        return { value, end: start + token.length };
      }
    }
  }
  return null;
}

function findMatchingLiteralEnd(text: string, start: number): number {
  const opener = text[start];
  if (opener !== "{" && opener !== "[" && opener !== "(") return -1;
  const stack: string[] = [opener === "{" ? "}" : opener === "[" ? "]" : ")"];
  let i = start + 1;
  while (i < text.length) {
    const ch = text[i];
    if (ch === '"' || ch === "'") {
      const parsed = parseStringLiteral(text, i);
      if (!parsed) return -1;
      i = parsed.end;
      continue;
    }
    if (ch === "{") stack.push("}");
    else if (ch === "[") stack.push("]");
    else if (ch === "(") stack.push(")");
    else if (ch === "}" || ch === "]" || ch === ")") {
      if (stack[stack.length - 1] !== ch) return -1;
      stack.pop();
      if (stack.length === 0) return i;
    }
    i += 1;
  }
  return -1;
}

interface AssignmentParseResult {
  fields: Record<string, unknown>;
  end: number;
}

/** Parse `key=value, key: value` pairs used by `(tool_calls=[],"text":"...")`. */
function parseArtifactAssignments(
  text: string,
  start: number,
  limit: number,
): AssignmentParseResult | null {
  const fields: Record<string, unknown> = {};
  let i = start;
  let count = 0;
  while (i < limit) {
    i = skipSpaces(text, i, limit);
    if (i >= limit) break;
    let key = "";
    const ch = text[i];
    if (ch === '"' || ch === "'") {
      const parsedKey = parseStringLiteral(text, i);
      if (!parsedKey || parsedKey.end > limit) return null;
      key = String(parsedKey.value);
      i = parsedKey.end;
    } else {
      const match = /^[A-Za-z_][A-Za-z0-9_]*/.exec(text.slice(i, limit));
      if (!match || !match[0]) return null;
      key = match[0];
      i += match[0].length;
    }
    i = skipSpaces(text, i, limit);
    if (text[i] !== "=" && text[i] !== ":") return null;
    i = skipSpaces(text, i + 1, limit);
    const parsed = parseLiteral(text, i);
    if (!parsed || parsed.end > limit) return null;
    fields[key.toLowerCase()] = parsed.value;
    i = skipSpaces(text, parsed.end, limit);
    count += 1;
    if (i >= limit) break;
    if (text[i] === ",") {
      i = skipSpaces(text, i + 1, limit);
      continue;
    }
    break;
  }
  if (count === 0) return null;
  return { fields, end: i };
}

function hasToolCallKey(row: Record<string, unknown>): boolean {
  return "tool_calls" in row || "tool_call" in row;
}

function extractArtifactText(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) {
    return value
      .map((part) => extractArtifactText(part))
      .filter((part) => part !== "")
      .join("\n");
  }
  const record = asRecord(value);
  if (!record) return "";
  if (typeof record.text === "string") return record.text;
  if (typeof record.content === "string") return record.content;
  if ("text" in record) return extractArtifactText(record.text);
  if ("content" in record) return extractArtifactText(record.content);
  return "";
}

function extractTextFromArtifactRecord(row: Record<string, unknown>): string {
  if (typeof row.text === "string") return row.text;
  if (typeof row.content === "string") return row.content;
  if ("text" in row) return extractArtifactText(row.text);
  if ("content" in row) return extractArtifactText(row.content);
  return "";
}

function artifactAssignmentsText(
  fields: Record<string, unknown>,
): string | null {
  if (!("tool_calls" in fields || "tool_call" in fields)) return null;
  return extractTextFromArtifactRecord(fields);
}

function appendArtifactReplacement(out: string, replacement: string): string {
  if (!replacement) return out;
  if (out !== "" && !/\s$/.test(out) && !/^\s/.test(replacement)) {
    return `${out} ${replacement}`;
  }
  return out + replacement;
}

function looksLikeArtifactObjectStart(inner: string): boolean {
  return /^["']?(?:tool_calls?|tool_call|action|tool|tool_id|tool_name|name|args|arguments|text|content)["']?\s*[:=]/.test(
    inner.trimStart(),
  );
}

function looksLikeArtifactArrayStart(inner: string): boolean {
  const trimmed = inner.trimStart();
  if (!trimmed.startsWith("{")) return false;
  return looksLikeArtifactObjectStart(trimmed.slice(1));
}

function rewriteModelArtifactsInChunk(text: string): string {
  let out = "";
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    if (ch === "{" || ch === "[") {
      const end = findMatchingLiteralEnd(text, i);
      if (end > i) {
        const parsed = parseLiteral(text, i);
        if (parsed && parsed.end === end + 1) {
          const record = asRecord(parsed.value);
          if (record && hasToolCallKey(record)) {
            const replacement = extractTextFromArtifactRecord(record);
            out = appendArtifactReplacement(out, replacement);
            i = end + 1;
            if (replacement === "" && out.endsWith(" ")) {
              while (i < text.length && text[i] === " ") i += 1;
            }
            continue;
          }
          if (looksLikePseudoToolCall(parsed.value)) {
            i = end + 1;
            if (out.endsWith(" ")) {
              while (i < text.length && text[i] === " ") i += 1;
            }
            continue;
          }
        }
      } else if (
        (ch === "{" && looksLikeArtifactObjectStart(text.slice(i + 1))) ||
        (ch === "[" && looksLikeArtifactArrayStart(text.slice(i + 1)))
      ) {
        // Unclosed artifact container: leave the tail verbatim so the
        // unclosed-artifact pass can withhold/extract it as a top-level unit
        // instead of rewriting nested tokens and leaving stray brackets.
        out += text.slice(i);
        break;
      }
    } else if (ch === "(") {
      const end = findMatchingLiteralEnd(text, i);
      if (end > i + 1) {
        const assignments = parseArtifactAssignments(text, i + 1, end);
        if (assignments && assignments.end === end) {
          const replacement = artifactAssignmentsText(assignments.fields);
          if (replacement !== null) {
            out = appendArtifactReplacement(out, replacement);
            i = end + 1;
            if (replacement === "" && out.endsWith(" ")) {
              while (i < text.length && text[i] === " ") i += 1;
            }
            continue;
          }
        }
      } else if (looksLikeArtifactStart(text.slice(i + 1))) {
        out += text.slice(i);
        break;
      }
    } else if (
      ch === "t" &&
      (() => {
        if (i > 0 && /[A-Za-z0-9_$]/.test(text[i - 1] ?? "")) return false;
        let prev = i - 1;
        while (prev >= 0 && /\s/.test(text[prev] ?? "")) prev -= 1;
        const before = prev >= 0 ? (text[prev] ?? "") : "";
        return !"([{".includes(before);
      })() &&
      /^tool_calls?\s*[=:]/.test(text.slice(i))
    ) {
      const assignments = parseArtifactAssignments(text, i, text.length);
      if (assignments) {
        const replacement = artifactAssignmentsText(assignments.fields);
        if (replacement !== null) {
          out = appendArtifactReplacement(out, replacement);
          i = assignments.end;
          if (replacement === "" && out.endsWith(" ")) {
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

/** Rewrite artifacts only outside code fences so code samples stay verbatim. */
function rewriteModelArtifactsOutsideFences(text: string): string {
  let out = "";
  let i = 0;
  while (i < text.length) {
    const tick = text.indexOf("```", i);
    const tilde = text.indexOf("~~~", i);
    if (tick < 0 && tilde < 0) {
      out += rewriteModelArtifactsInChunk(text.slice(i));
      break;
    }
    const start = tick < 0 ? tilde : tilde < 0 ? tick : Math.min(tick, tilde);
    const fence = text.slice(start, start + 3);
    out += rewriteModelArtifactsInChunk(text.slice(i, start));
    const close = text.indexOf(fence, start + 3);
    if (close < 0) {
      out += text.slice(start);
      break;
    }
    out += text.slice(start, close + 3);
    i = close + 3;
  }
  return out;
}

function looksLikeArtifactStart(inner: string): boolean {
  const trimmed = inner.trimStart();
  if (/^["']?tool_calls?["']?\s*([=:]|$)/.test(trimmed)) return true;
  if (/^["']?(?:text|content)["']?\s*[:=]/.test(trimmed)) {
    return /\btool_calls?\s*[:=]/.test(trimmed);
  }
  return false;
}

/**
 * Index of an incomplete model artifact (`(tool_calls=...`, bare
 * `tool_calls=...`, unclosed `{'tool_calls': ...`) that streaming callers must
 * withhold, or -1 when every artifact-shaped token is closed or absent.
 */
export function findUnclosedAssistantArtifactStart(text: string): number {
  let i = 0;
  while (i < text.length) {
    const tick = text.indexOf("```", i);
    const tilde = text.indexOf("~~~", i);
    const fenceAt = tick < 0 ? tilde : tilde < 0 ? tick : Math.min(tick, tilde);
    const segmentEnd = fenceAt < 0 ? text.length : fenceAt;
    let j = i;
    while (j < segmentEnd) {
      const ch = text[j];
      if (ch === "(") {
        const close = findMatchingLiteralEnd(text, j);
        if (close < 0) {
          if (looksLikeArtifactStart(text.slice(j + 1))) return j;
        } else if (close < segmentEnd) {
          j = close;
        }
      } else if (ch === "{" || ch === "[") {
        const close = findMatchingLiteralEnd(text, j);
        if (close < 0) {
          if (
            (ch === "{" && looksLikeArtifactObjectStart(text.slice(j + 1))) ||
            (ch === "[" && looksLikeArtifactArrayStart(text.slice(j + 1)))
          ) {
            return j;
          }
        } else if (close < segmentEnd) {
          j = close;
        }
      } else if (
        ch === "t" &&
        (j === 0 || !/[A-Za-z0-9_$]/.test(text[j - 1] ?? "")) &&
        /^tool_calls?\b/.test(text.slice(j, segmentEnd))
      ) {
        const remainder = text.slice(j, segmentEnd);
        const rest = remainder.trim();
        if (rest === "tool_calls" || rest === "tool_call") return j;
        const sep = /^tool_calls?\s*[=:]\s*/.exec(remainder);
        if (sep) {
          const valueStart = j + sep[0].length;
          if (valueStart >= segmentEnd) return j;
          const valueChar = text[valueStart];
          if (valueChar === "[" || valueChar === "{" || valueChar === "(") {
            const close = findMatchingLiteralEnd(text, valueStart);
            if (close < 0 || close >= segmentEnd) return j;
          } else if (valueChar === '"' || valueChar === "'") {
            const parsed = parseStringLiteral(text, valueStart);
            if (!parsed || parsed.end > segmentEnd) return j;
          } else {
            return j;
          }
        }
      }
      j += 1;
    }
    if (fenceAt < 0) break;
    const fence = text.slice(fenceAt, fenceAt + 3);
    const closeFence = text.indexOf(fence, fenceAt + 3);
    if (closeFence < 0) break;
    i = closeFence + 3;
  }
  return -1;
}

/**
 * Recover the top-level `text`/`content` field from an artifact that is still
 * streaming (wrapper not closed yet). Only top-level `key: value` entries are
 * walked; nested keys inside `tool_calls` arguments are never inspected, so a
 * tool argument called `text` cannot leak into speech or the UI.
 */
function extractLooseArtifactText(text: string, start: number): string {
  const opener = text[start];
  const opened = opener === "(" || opener === "{";
  let i = opened ? start + 1 : start;
  let extracted = "";
  while (i < text.length) {
    i = skipSpaces(text, i);
    if (i >= text.length) break;
    const ch = text[i];
    if (ch === ",") {
      i += 1;
      continue;
    }
    if (ch === ")" || ch === "}") break;
    let key = "";
    if (ch === '"' || ch === "'") {
      const parsedKey = parseStringLiteral(text, i);
      if (!parsedKey) break;
      key = String(parsedKey.value);
      i = parsedKey.end;
    } else {
      const match = /^[A-Za-z_][A-Za-z0-9_-]*/.exec(text.slice(i));
      if (!match || !match[0]) break;
      key = match[0];
      i += match[0].length;
    }
    i = skipSpaces(text, i);
    if (text[i] !== ":" && text[i] !== "=") break;
    i = skipSpaces(text, i + 1);
    const parsed = parseLiteral(text, i);
    // An unclosed value (string/array/dict) cannot be spoken yet and we must
    // not scan inside it; stop and keep whatever top-level text was complete.
    if (!parsed) break;
    const lower = key.toLowerCase();
    if (lower === "text" || lower === "content") {
      const value = extractArtifactText(parsed.value);
      if (value) extracted = value;
    }
    i = skipSpaces(text, parsed.end);
    if (i >= text.length) break;
    if (text[i] === ",") continue;
    if (text[i] === ")" || text[i] === "}") break;
    break;
  }
  return extracted;
}

function stripCompleteAssistantArtifacts(text: string): string {
  // Repeat so an artifact whose inner text was itself another wrapper is also
  // flattened; ordinary prose/fences are unchanged after the first pass.
  let cleaned = text;
  for (let pass = 0; pass < 5; pass += 1) {
    const before = cleaned;
    cleaned = stripFencedToolBlocks(cleaned);
    cleaned = rewriteModelArtifactsOutsideFences(cleaned);
    if (cleaned === before) break;
  }
  return cleaned;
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
  let cleaned = stripCompleteAssistantArtifacts(text);
  const openStart = findUnclosedAssistantArtifactStart(cleaned);
  if (openStart >= 0) {
    const extracted = extractLooseArtifactText(cleaned, openStart);
    cleaned = cleaned.slice(0, openStart) + extracted;
  }
  return cleaned
    .split(/\r?\n/)
    .map((line) => line.replace(/[ \t]+$/g, ""))
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

/** Streaming variant: strips complete artifacts but keeps edges/chunks intact. */
function sanitizeStreamingAssistantText(text: string): string {
  if (!text) return "";
  if (!/```|~~~|[\{\[]|tool_calls?\s*[=:]/.test(text)) return text;
  return stripCompleteAssistantArtifacts(text);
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

const OFFICE_RESULT_ACTION_NAMES = new Set([
  "new_workbook",
  "add_sheet",
  "write_cells",
  "add_chart",
  "sample_chart",
  "new_document",
  "write_text",
  "list_workbooks",
  "select_workbook",
  "list_sheets",
  "select_sheet",
  "close_workbook",
  "close_other_workbooks",
  "delete_sheet",
  "clear_range",
  "delete_rows",
  "format_range",
]);

const BROWSER_ACTION_NAMES = new Set([
  "new_tab",
  "close_tab",
  "next_tab",
  "prev_tab",
  "reopen_tab",
  "back",
  "forward",
  "reload",
  "scroll",
  "click_link",
  "read_page",
  "select_tab",
  "search",
  "open_url",
]);

function nameFromRecord(value: unknown): string {
  if (typeof value === "string") return compactText(value, 80);
  const row = asRecord(value);
  if (!row) return "";
  return firstText(
    row.name,
    row.title,
    row.sheet,
    row.document,
    row.workbook,
    row.full_name,
    row.active_sheet,
  );
}

function nameListFrom(value: unknown, limit = 4): string[] {
  if (Array.isArray(value)) {
    const names: string[] = [];
    for (const item of value) {
      const name = nameFromRecord(item);
      if (name) names.push(name);
      if (names.length >= limit) break;
    }
    return names;
  }
  const single = nameFromRecord(value);
  return single ? [single] : [];
}

function looksLikeOfficeResult(row: Record<string, unknown>): boolean {
  if (row.app === "excel" || row.app === "word") return true;
  if (typeof row.action === "string") {
    if (OFFICE_RESULT_ACTION_NAMES.has(row.action.trim().toLowerCase())) {
      return true;
    }
  }
  return [
    "workbook",
    "workbooks",
    "sheet",
    "sheets",
    "active_workbook",
    "active_sheet",
    "document",
  ].some((key) => key in row);
}

function looksLikeBrowserResult(row: Record<string, unknown>): boolean {
  return (
    typeof row.action === "string" &&
    BROWSER_ACTION_NAMES.has(row.action.trim().toLowerCase())
  );
}

function parseSavedFlag(value: unknown): boolean | undefined {
  if (typeof value === "boolean") return value;
  if (typeof value === "number" && Number.isFinite(value)) {
    if (value === 1) return true;
    if (value === 0) return false;
    return undefined;
  }
  if (typeof value === "string") {
    const normalized = value.trim().toLowerCase();
    if (!normalized) return undefined;
    if (["true", "1", "yes", "saved", "ok", "success"].includes(normalized)) {
      return true;
    }
    if (
      [
        "false",
        "0",
        "no",
        "not saved",
        "not_saved",
        "unsaved",
        "failed",
      ].includes(normalized)
    ) {
      return false;
    }
  }
  return undefined;
}

function summarizeOfficeResult(row: Record<string, unknown>): string {
  const action = firstText(row.action).toLowerCase().slice(0, 60);
  const detail = cleanSummaryField(row.detail, 140);
  const workbook =
    nameFromRecord(row.workbook) ||
    nameFromRecord(row.workbook_name) ||
    nameFromRecord(row.active_workbook);
  const sheet =
    nameFromRecord(row.sheet) ||
    nameFromRecord(row.sheet_name) ||
    nameFromRecord(row.active_sheet) ||
    nameFromRecord(row.target_sheet);
  const document =
    nameFromRecord(row.document) || nameFromRecord(row.document_name);
  const saved = parseSavedFlag(row.saved);
  const closedNames = nameListFrom(row.closed_workbooks ?? row.closed);
  const keptName =
    nameFromRecord(row.kept) ||
    nameFromRecord(row.kept_workbook) ||
    nameFromRecord(row.keep);
  const workbooks = Array.isArray(row.workbooks) ? row.workbooks : null;
  const sheets = Array.isArray(row.sheets) ? row.sheets : null;
  const range = firstText(row.range, row.cell);
  const rowNumber =
    typeof row.row === "number" && Number.isFinite(row.row)
      ? Math.trunc(row.row)
      : null;
  const rowCount =
    typeof row.count === "number" && Number.isFinite(row.count)
      ? Math.max(1, Math.trunc(row.count))
      : 1;

  let base = detail;
  if (action === "list_workbooks" && workbooks) {
    base = summarizeList(workbooks, row.count, "workbook");
    if (!base && workbook) base = workbook;
  } else if (action === "list_sheets" && sheets) {
    const names = nameListFrom(sheets, 6);
    const plural = sheets.length === 1 ? "sheet" : "sheets";
    const listed = names.length
      ? `${sheets.length} ${plural}: ${names.join(", ")}`
      : summarizeList(sheets, row.count, "sheet");
    base = workbook ? `${workbook} — ${listed}` : listed;
    if (!base && sheet) base = `active sheet ${sheet}`;
  } else if (action === "close_workbook") {
    const target =
      closedNames[0] || workbook || nameFromRecord(row.name) || sheet;
    if (!base) base = target ? `closed ${target}` : "closed workbook";
    if (saved === true && !/\bsaved\b/i.test(base)) {
      base = /\bclosed\b/i.test(base)
        ? base.replace(/\bclosed\b/i, "saved and closed")
        : `${base} (saved)`;
    } else if (saved === false && !/not saved|without saving/i.test(base)) {
      base = `${base} (not saved)`;
    }
  } else if (action === "close_other_workbooks") {
    const kept = keptName || workbook;
    const parts: string[] = [];
    if (kept) parts.push(`kept ${kept}`);
    const others = closedNames.filter((name) => name !== kept);
    if (others.length > 0) parts.push(`closed ${others.join(", ")}`);
    else parts.push("no other workbooks open");
    base = parts.join("; ");
    if (saved === true && others.length > 0 && !/\bsaved\b/i.test(base)) {
      base += " (saved)";
    } else if (
      saved === false &&
      others.length > 0 &&
      !/not saved|without saving/i.test(base)
    ) {
      base += " (not saved)";
    }
  } else if (action === "select_workbook") {
    const target = workbook || nameFromRecord(row.name);
    if (!base)
      base = target ? `selected workbook ${target}` : "selected workbook";
  } else if (action === "select_sheet") {
    const target = sheet || nameFromRecord(row.name);
    if (!base) base = target ? `selected sheet ${target}` : "selected sheet";
  } else if (action === "delete_sheet") {
    const target = sheet || nameFromRecord(row.name);
    if (!base) base = target ? `deleted sheet ${target}` : "deleted sheet";
  } else if (action === "clear_range") {
    if (!base) {
      base = `cleared ${range || "range"}${sheet ? ` in ${sheet}` : ""}`;
    }
  } else if (action === "delete_rows") {
    if (!base) {
      const rowsLabel = rowCount === 1 ? "row" : "rows";
      base = `deleted ${rowCount} ${rowsLabel}${
        rowNumber !== null ? ` at row ${rowNumber}` : ""
      }${sheet ? ` in ${sheet}` : ""}`;
    }
  } else if (action === "format_range") {
    if (!base) {
      base = `formatted ${range || "range"}${sheet ? ` in ${sheet}` : ""}`;
    }
  } else if (action === "add_sheet") {
    const target = sheet || nameFromRecord(row.name);
    if (!base) base = target ? `added sheet ${target}` : "added a sheet";
  } else if (action === "write_cells") {
    if (!base) {
      base = `wrote cells${sheet ? ` in ${sheet}` : ""}${
        range ? ` at ${range}` : ""
      }`;
    }
  } else if (action === "new_workbook") {
    if (!base) {
      base = workbook
        ? `created workbook ${workbook}`
        : "created a new workbook";
    }
  } else if (action === "add_chart" || action === "sample_chart") {
    if (!base) base = `added a chart${sheet ? ` in ${sheet}` : ""}`;
  } else if (action === "new_document") {
    if (!base) {
      base = document
        ? `created document ${document}`
        : "created a new document";
    }
  } else if (action === "write_text") {
    if (!base) base = document ? `wrote text in ${document}` : "wrote text";
  } else if (!base && action) {
    base = action.replace(/_/g, " ");
  }

  if (action !== "close_other_workbooks") {
    const lowerBase = base.toLowerCase();
    const missing: string[] = [];
    if (workbook && !lowerBase.includes(workbook.toLowerCase())) {
      missing.push(workbook);
    }
    if (sheet && !lowerBase.includes(sheet.toLowerCase())) {
      missing.push(sheet);
    }
    if (document && !lowerBase.includes(document.toLowerCase())) {
      missing.push(document);
    }
    if (missing.length === 1) {
      const name = missing[0];
      if (!base) base = name;
      else if (action === "new_workbook" || action === "new_document") {
        base = `${base} (${name})`;
      } else if (action === "select_workbook" && name === sheet) {
        base = `${base} (active sheet ${name})`;
      } else base = `${base} in ${name}`;
    } else if (missing.length > 1) {
      base = base ? `${base} (${missing.join(", ")})` : missing.join(", ");
    }
  }
  return base;
}

function browserValueLabel(value: unknown, maxLength = 90): string {
  if (typeof value === "string") return cleanSummaryField(value, maxLength);
  if (typeof value === "number" && Number.isFinite(value)) {
    return compactText(String(value), maxLength);
  }
  const record = asRecord(value);
  if (!record) return "";
  for (const key of [
    "name",
    "text",
    "label",
    "title",
    "value",
    "clicked",
    "tab",
  ]) {
    const found = browserValueLabel(record[key], maxLength);
    if (found) return found;
  }
  return "";
}

function summarizeBrowserResult(row: Record<string, unknown>): string {
  const action = firstText(row.action).toLowerCase().slice(0, 60);
  const detail = cleanSummaryField(row.detail, 140);
  const url = firstText(row.url, row.href);
  const host = firstText(row.hostname, row.host);
  const title =
    cleanSummaryField(row.title, 90) || cleanSummaryField(row.window_title, 90);
  const windowLabel =
    cleanSummaryField(row.window, 90) ||
    cleanSummaryField(row.window_title, 90);
  const query = firstText(row.query, row.search);
  const clicked = browserValueLabel(row.clicked, 90);
  const linkText =
    clicked ||
    browserValueLabel(row.text, 90) ||
    browserValueLabel(row.link_text, 90) ||
    browserValueLabel(row.label, 90);
  const direction = firstText(row.direction);
  const amount =
    typeof row.amount === "number" && Number.isFinite(row.amount)
      ? Math.max(0, Math.trunc(row.amount))
      : 0;
  const tabLabel =
    firstText(row.tab_title, row.tab_name, title, row.active_tab, row.name) ||
    browserValueLabel(row.tab, 90);
  const target = host || url;

  let base = detail;
  if (!base) {
    switch (action) {
      case "open_url":
        base = target ? `opened ${target}` : "opened URL";
        break;
      case "search":
        base = query ? `searched for ${query}` : "searched the web";
        break;
      case "new_tab":
        base = tabLabel ? `opened new tab: ${tabLabel}` : "opened a new tab";
        break;
      case "close_tab":
        base = tabLabel ? `closed tab: ${tabLabel}` : "closed tab";
        break;
      case "next_tab":
        base = "switched to next tab";
        break;
      case "prev_tab":
        base = "switched to previous tab";
        break;
      case "reopen_tab":
        base = tabLabel ? `reopened tab: ${tabLabel}` : "reopened closed tab";
        break;
      case "back":
        base = target ? `went back to ${target}` : "went back";
        break;
      case "forward":
        base = target ? `went forward to ${target}` : "went forward";
        break;
      case "reload":
        base = target ? `reloaded ${target}` : "reloaded page";
        break;
      case "scroll":
        base = direction
          ? `scrolled ${direction}${amount > 0 ? ` ${amount}` : ""}`
          : "scrolled page";
        break;
      case "click_link":
        base = linkText ? `clicked ${linkText}` : "clicked link";
        break;
      case "read_page":
        base = windowLabel
          ? `read ${windowLabel}`
          : title
            ? `read ${title}`
            : target
              ? `read ${target}`
              : "read page";
        break;
      case "select_tab":
        base = tabLabel ? `selected tab ${tabLabel}` : "selected tab";
        break;
      default:
        base = action.replace(/_/g, " ");
    }
  }
  if (action === "read_page") {
    if (typeof row.text === "string" && row.text.trim() === "") {
      return base ? `${base} — no text found` : "no text found";
    }
    const preview = cleanSummaryField(row.text, 60);
    if (preview && !base.toLowerCase().includes(preview.toLowerCase())) {
      base = base ? `${base} — ${preview}` : preview;
    }
    return base;
  }
  const lowerBase = base.toLowerCase();
  const hostMentioned = host !== "" && lowerBase.includes(host.toLowerCase());
  let context = "";
  if (query && !lowerBase.includes(query.toLowerCase())) context = query;
  else if (title && !lowerBase.includes(title.toLowerCase())) context = title;
  else if (host && !hostMentioned) context = host;
  else if (url && !hostMentioned && !lowerBase.includes(url.toLowerCase())) {
    context = url;
  } else if (windowLabel && !lowerBase.includes(windowLabel.toLowerCase())) {
    const targetLabel =
      action === "click_link"
        ? linkText
        : action === "select_tab"
          ? tabLabel
          : "";
    if (!targetLabel || !lowerBase.includes(targetLabel.toLowerCase())) {
      context = windowLabel;
    }
  }
  if (context) base = base ? `${base} — ${context}` : context;
  return base;
}

/**
 * Compact, human-readable status for a tool_result row. Prefers structured
 * fields the tools actually return (news items/results, launched app/path,
 * opened URL, candidates, office workbook/sheet outcomes, browser actions)
 * and never dumps raw JSON.
 */
export function summarizeToolResult(result: unknown, toolId?: string): string {
  if (typeof result === "string") {
    const cleaned = stripAssistantToolBlocks(result).trim();
    if (!cleaned || cleaned.startsWith("{") || cleaned.startsWith("[")) {
      return "";
    }
    return compactText(cleaned);
  }
  const row = asRecord(result);
  if (!row) return "";

  const tool = (toolId ?? "").trim();
  if (tool === "office_document" || looksLikeOfficeResult(row)) {
    const office = summarizeOfficeResult(row);
    if (office) return office;
  }
  if (tool === "browser_control" || looksLikeBrowserResult(row)) {
    const browser = summarizeBrowserResult(row);
    if (browser) return browser;
  }

  const message = cleanSummaryField(row.message, 120);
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
  const summary = summarizeToolResult(event.result, event.tool_id);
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
  setStreamingText: (text) =>
    set({ streamingText: sanitizeStreamingAssistantText(text) }),
  appendStreamingText: (delta) =>
    set((prev) => ({
      streamingText: sanitizeStreamingAssistantText(prev.streamingText + delta),
    })),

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
        set((prev) => ({
          streamingText: sanitizeStreamingAssistantText(
            prev.streamingText + event.delta,
          ),
        }));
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
