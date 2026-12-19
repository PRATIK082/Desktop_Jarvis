import { sanitizeSpeechText, stableSpeechPrefix } from "../../speech";

export interface SpeechStreamStep {
  /** True when fresh sanitized text was forwarded into the sentence buffer. */
  fresh: boolean;
  /** Complete sentence batch ready to queue, or null while still buffering. */
  chunk: string | null;
}

export interface SpeechFinishStep {
  /** A final transcript for this turn was already handled; do not speak again. */
  duplicate: boolean;
  /** Remaining partial sentence to flush before settling. */
  tail: string;
  /** Sanitized full reply when nothing was streamed (REST / non-stream path). */
  fallbackFull: string | null;
  /** Sanitized full reply, for the echo-similarity reference. */
  cleanFull: string;
}

export interface SpeechFinishOptions {
  /**
   * When false (REST fallback already has the complete reply), stream deltas
   * are not expected; finish still dedupes repeated finals within the turn.
   */
  streamed?: boolean;
}

const SENTENCE_BOUNDARY = /[.!?](?=\s|$)|\n/g;

/**
 * Per-turn speech stream coordinator. Keeps the sanitization hooks
 * (sanitizeSpeechText / stableSpeechPrefix) in one testable place and makes
 * "speak the final reply once" an explicit invariant:
 *
 *  - stream deltas queue completed sentences as they arrive,
 *  - finish() flushes the tail, or falls back to the full text only when no
 *    stream text was queued,
 *  - repeated final transcripts and late stream chunks are ignored until the
 *    next turn is reset (handleSend) — which prevents duplicate TTS when a
 *    backend replays or double-emits the final transcript,
 *  - suppressUntilNextTurn() lets Stop/mute silence the rest of the turn.
 */
export class SpeechTurnController {
  private rawStream = "";
  private spokenLen = 0;
  private buffer = "";
  private streamed = false;
  private finalized = false;

  get isFinalized(): boolean {
    return this.finalized;
  }

  get hasStreamed(): boolean {
    return this.streamed;
  }

  /** Start a fresh user turn: clear duplicate guards and stream buffers. */
  resetTurn(): void {
    this.rawStream = "";
    this.spokenLen = 0;
    this.buffer = "";
    this.streamed = false;
    this.finalized = false;
  }

  /** Feed one stream delta; returns a ready chunk when a sentence completed. */
  feed(delta: string): SpeechStreamStep {
    if (!delta || this.finalized) return { fresh: false, chunk: null };
    this.rawStream += delta;
    const cleanStream = stableSpeechPrefix(this.rawStream);
    const fresh = cleanStream.slice(this.spokenLen);
    if (!fresh) return { fresh: false, chunk: null };
    this.spokenLen = cleanStream.length;
    this.streamed = true;
    this.buffer += fresh;
    let lastEnd = -1;
    SENTENCE_BOUNDARY.lastIndex = 0;
    let match: RegExpExecArray | null;
    while ((match = SENTENCE_BOUNDARY.exec(this.buffer)) !== null) {
      lastEnd = match.index + 1;
    }
    if (lastEnd <= 0) return { fresh: true, chunk: null };
    const chunk = this.buffer.slice(0, lastEnd).trim();
    this.buffer = this.buffer.slice(lastEnd);
    return { fresh: true, chunk: chunk ? chunk : null };
  }

  /**
   * Finalize the turn. Returns the pending tail / full fallback exactly once;
   * duplicate final events return `{ duplicate: true }` and speak nothing.
   */
  finish(
    fullText: string,
    options: SpeechFinishOptions = {},
  ): SpeechFinishStep {
    if (this.finalized) {
      return { duplicate: true, tail: "", fallbackFull: null, cleanFull: "" };
    }
    this.finalized = true;
    const streamed = options.streamed ?? this.streamed;
    const tail = this.buffer;
    this.rawStream = "";
    this.spokenLen = 0;
    this.buffer = "";
    this.streamed = false;
    const cleanFull = sanitizeSpeechText(fullText);
    return {
      duplicate: false,
      tail,
      fallbackFull: streamed ? null : cleanFull,
      cleanFull,
    };
  }

  /** User stopped/muted the turn: ignore finals and late chunks until reset. */
  suppressUntilNextTurn(): void {
    this.finalized = true;
    this.rawStream = "";
    this.spokenLen = 0;
    this.buffer = "";
    this.streamed = false;
  }
}
