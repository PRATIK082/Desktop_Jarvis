// Text preparation for the speech synthesizer.
//
// Replies arrive as one long string, and the synthesizer hangs on very long
// utterances. It also only reports onend between utterances, so a single
// 60-second news reply gives the stall watchdog no progress to observe and
// looks identical to a hung queue. Splitting into sentences keeps every chunk
// short and gives the watchdog a heartbeat.
import {
  findUnclosedAssistantArtifactStart,
  stripAssistantToolBlocks,
} from "./stores/assistant";

export const SPEECH_MAX_CHUNK_CHARS = 220;

// Titles and dotted abbreviations that are followed by a space but do not end
// the sentence. Without this, "Dr. Smith" is queued as two utterances and the
// synthesizer inserts an audible pause (and an extra onend heartbeat) mid-name.
const SENTENCE_ABBREVIATIONS = new Set([
  "mr",
  "mrs",
  "ms",
  "dr",
  "prof",
  "sr",
  "jr",
  "st",
  "vs",
  "etc",
  "e.g",
  "i.e",
  "a.m",
  "p.m",
  "u.s",
  "u.k",
  "vol",
  "fig",
]);

const CLOSING_PUNCTUATION = new Set(['"', "'", ")", "]", "}", "”", "’"]);

function isAbbreviationBefore(
  text: string,
  segmentStart: number,
  dotIndex: number,
): boolean {
  let start = dotIndex;
  while (start > segmentStart) {
    const prev = text[start - 1];
    if (/\s/.test(prev) || "([{\"'“‘".includes(prev)) break;
    start -= 1;
  }
  const token = text.slice(start, dotIndex);
  if (!token) return false;
  // A single-letter initial ("J. Smith") or dotted acronym ("U.S.").
  if (/^[A-Z](?:\.[A-Z])*$/.test(token)) return true;
  return SENTENCE_ABBREVIATIONS.has(token.toLowerCase());
}

function splitIntoSentences(text: string): string[] {
  const sentences: string[] = [];
  const length = text.length;
  let start = 0;

  const push = (end: number) => {
    const piece = text.slice(start, end).trim();
    if (piece) sentences.push(piece);
    start = end;
  };

  let i = 0;
  while (i < length) {
    const ch = text[i];
    if (ch === "\n" || ch === "\r") {
      push(i);
      while (i < length && (text[i] === "\n" || text[i] === "\r")) i += 1;
      start = i;
      continue;
    }
    if (ch === "." || ch === "!" || ch === "?") {
      let runEnd = i;
      while (
        runEnd < length &&
        (text[runEnd] === "." || text[runEnd] === "!" || text[runEnd] === "?")
      ) {
        runEnd += 1;
      }
      let closeEnd = runEnd;
      while (closeEnd < length && CLOSING_PUNCTUATION.has(text[closeEnd])) {
        closeEnd += 1;
      }
      const next = closeEnd < length ? text[closeEnd] : "";
      // Only a lone period needs a following space/end to be a boundary:
      // that keeps "3.14" and "example.com" whole. Exclamation marks, question
      // marks and ellipsis runs terminate a sentence even without a space
      // (chat-style "Hi!How are you?").
      const isSinglePeriod = ch === "." && runEnd - i === 1;
      const atBoundary =
        !isSinglePeriod || closeEnd >= length || /\s/.test(next);
      // A period in "Dr. Smith" or "e.g." is not a sentence boundary either.
      const abbreviation =
        isSinglePeriod && isAbbreviationBefore(text, start, i);
      if (atBoundary && !abbreviation) {
        push(closeEnd);
        i = closeEnd;
        continue;
      }
      i = runEnd;
      continue;
    }
    i += 1;
  }

  if (start < length) push(length);
  return sentences;
}

function splitLongSegment(segment: string, maxChars: number): string[] {
  const chunks: string[] = [];
  let remaining = segment;

  while (remaining.length > maxChars) {
    const window = remaining.slice(0, maxChars);
    const minCut = Math.max(1, Math.floor(window.length * 0.35));
    let cut = -1;

    // Prefer the last word boundary so words are never split mid-token.
    for (let i = window.length; i > minCut; i -= 1) {
      if (/\s/.test(window[i - 1])) {
        cut = i;
        break;
      }
    }
    if (cut < 0) {
      // No spaces: fall back to clause punctuation, then a hard cut.
      for (let i = window.length; i > minCut; i -= 1) {
        const ch = window[i - 1];
        if (ch === "," || ch === ";" || ch === ":" || ch === "—") {
          cut = i;
          break;
        }
      }
    }
    if (cut < 0) cut = window.length;

    const piece = remaining.slice(0, cut).trim();
    if (piece) chunks.push(piece);
    remaining = remaining.slice(cut).trim();
  }

  if (remaining) chunks.push(remaining);
  return chunks;
}

/**
 * Prepare streamed or final assistant text for the synthesizer: drop private
 * thinking blocks and any fenced/unfenced pseudo tool-call JSON so raw tool
 * payloads are never spoken.
 */
export function sanitizeSpeechText(text: string): string {
  if (!text) return "";
  const withoutThinking = text
    .replace(/\x3cthink>[\s\S]*?\x3c\/think>/gi, "")
    .replace(/\x3c\/?think>/gi, "");
  return stripAssistantToolBlocks(withoutThinking);
}

/**
 * Index of a trailing unclosed JSON-ish `{...`/`[...` fragment, or -1.
 * Partial tool calls can arrive split across stream chunks; hold them back
 * until they close so the sentence splitter never voices a half payload.
 */
function findUnclosedJsonTailStart(text: string): number {
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    if (ch !== "{" && ch !== "[") {
      i += 1;
      continue;
    }
    const next = text.slice(i + 1).trimStart()[0] ?? "";
    const jsonish =
      ch === "{"
        ? next === '"' || next === "'" || next === "}"
        : next === '"' ||
          next === "'" ||
          next === "{" ||
          next === "[" ||
          next === "]" ||
          next === "-" ||
          next === "t" ||
          next === "f" ||
          next === "n" ||
          /[0-9]/.test(next);
    if (!jsonish) {
      i += 1;
      continue;
    }
    let depth = 0;
    let quote: string | null = null;
    let escaped = false;
    let end = -1;
    for (let j = i; j < text.length; j += 1) {
      const c = text[j];
      if (quote) {
        if (escaped) {
          escaped = false;
        } else if (c === "\\") {
          escaped = true;
        } else if (c === quote) {
          quote = null;
        }
        continue;
      }
      if (c === '"' || c === "'") {
        quote = c;
      } else if (c === "{" || c === "[") {
        depth += 1;
      } else if (c === "}" || c === "]") {
        depth -= 1;
        if (depth === 0) {
          end = j;
          break;
        }
      }
    }
    if (end < 0) return i;
    i = end + 1;
  }
  return -1;
}

function findUnclosedFenceStart(text: string): number {
  let i = 0;
  while (i < text.length) {
    const tick = text.indexOf("```", i);
    const tilde = text.indexOf("~~~", i);
    if (tick < 0 && tilde < 0) return -1;
    const start = tick < 0 ? tilde : tilde < 0 ? tick : Math.min(tick, tilde);
    const fence = text.slice(start, start + 3);
    const close = text.indexOf(fence, start + 3);
    if (close < 0) return start;
    i = close + 3;
  }
  return -1;
}

function findPartialFenceTailStart(text: string): number {
  let end = text.length;
  while (end > 0 && (text[end - 1] === "~" || text[end - 1] === "`")) {
    end -= 1;
  }
  const run = text.length - end;
  if (run <= 0 || run >= 3) return -1;
  let lineStart = end;
  while (lineStart > 0) {
    const code = text.charCodeAt(lineStart - 1);
    if (code !== 32 && code !== 9) break;
    lineStart -= 1;
  }
  if (lineStart > 0) {
    const prev = text.charCodeAt(lineStart - 1);
    if (prev !== 10 && prev !== 13) return -1;
  }
  return end;
}

/**
 * Stable sanitized prefix for incremental streaming: identical to
 * sanitizeSpeechText except an incomplete fence or JSON tail is withheld until
 * the next chunk completes (or discards) it.
 */
export function stableSpeechPrefix(raw: string): string {
  const clean = sanitizeSpeechText(raw);
  if (!clean) return "";
  const fenceHold = findUnclosedFenceStart(clean);
  const partialFenceHold = findPartialFenceTailStart(clean);
  const artifactHold = findUnclosedAssistantArtifactStart(clean);
  const fenceHolds = [fenceHold, partialFenceHold, artifactHold].filter(
    (hold) => hold >= 0,
  );
  if (fenceHolds.length > 0) {
    return clean.slice(0, Math.min(...fenceHolds)).trimEnd();
  }
  const hold = findUnclosedJsonTailStart(clean);
  if (hold < 0) return clean;
  return clean.slice(0, hold).trimEnd();
}

export function splitForSpeech(text: string): string[] {
  const chunks: string[] = [];
  for (const sentence of splitIntoSentences(text)) {
    if (sentence.length <= SPEECH_MAX_CHUNK_CHARS) {
      chunks.push(sentence);
    } else {
      chunks.push(...splitLongSegment(sentence, SPEECH_MAX_CHUNK_CHARS));
    }
  }
  return chunks;
}
