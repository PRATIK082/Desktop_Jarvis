import type { VoiceState } from "../../stores/assistant";

/** How long a transient voice status line stays before the watchdog clears it. */
export const VOICE_STATUS_TTL_MS = 6_000;
/** Suppress re-publishing the same advisory status (e.g. a repeated VAD blip). */
export const VOICE_STATUS_REPEAT_MS = 15_000;

export interface InterimVoiceFeedbackArgs {
  voiceState: VoiceState;
  state: string;
  isSpeaking?: boolean;
  muted?: boolean;
}

/**
 * Immediate, derived activity feedback for the voice UI. Unlike store
 * voiceStatus (which is debounced and reserved for errors/advisories), this is
 * a pure function of the current state so "Listening…", "Transcribing…",
 * "Thinking…" and "Speaking…" appear on the same render as the transition and
 * disappear as soon as the pipeline goes idle.
 */
export function interimVoiceFeedback(
  args: InterimVoiceFeedbackArgs,
): string | null {
  if (args.muted) return null;
  if (args.state === "error") return null;
  const { voiceState, state } = args;
  if (voiceState === "speaking" || args.isSpeaking || state === "speaking") {
    return "Speaking…";
  }
  if (voiceState === "transcribing" || state === "transcribing") {
    return "Transcribing…";
  }
  if (
    voiceState === "thinking" ||
    state === "thinking" ||
    state === "proposing_action" ||
    state === "executing"
  ) {
    return "Thinking…";
  }
  if (
    voiceState === "arming" ||
    voiceState === "capturing" ||
    voiceState === "listening" ||
    state === "recording" ||
    state === "wake_word_listening"
  ) {
    return "Listening…";
  }
  return null;
}

export interface PublishedVoiceStatus {
  text: string;
  at: number;
}

/**
 * Extra repeat guard on top of the store's short debounce. The watchdog clears
 * a status line after VOICE_STATUS_TTL_MS; without remembering it, a hands-free
 * rejection loop would flash the same "still listening" line again every few
 * seconds. Identical messages are suppressed for VOICE_STATUS_REPEAT_MS; a
 * different message (or an explicit clear) passes immediately.
 */
export function shouldPublishRepeatedStatus(
  last: PublishedVoiceStatus | null,
  next: string,
  nowMs: number,
  repeatMs: number = VOICE_STATUS_REPEAT_MS,
): boolean {
  if (!next) return false;
  if (!last) return true;
  if (last.text !== next) return true;
  return nowMs - last.at >= repeatMs;
}
