import { useEffect, useRef, useState } from "react";
import {
  Activity,
  BookOpen,
  Bot,
  Brain,
  Clock,
  Gauge,
  Home,
  MessageSquare,
  Mic,
  Settings,
  ShieldCheck,
  Sparkles,
  type LucideIcon,
} from "lucide-react";
import {
  useAssistantStore,
  voiceStateShowsListening,
  voiceStateTimeout,
  stripAssistantToolBlocks,
} from "../../stores/assistant";
import type { TurnMode, VoiceState } from "../../stores/assistant";
import { useActStore } from "../../stores/act";
import { MODE_META } from "../enhance/format";
import { ModeSwitcher } from "../enhance/ModeSwitcher";
import { VoiceOrb } from "../voice/VoiceOrb";
import {
  VOICE_STATUS_TTL_MS,
  interimVoiceFeedback,
  shouldPublishRepeatedStatus,
  type PublishedVoiceStatus,
} from "../voice/voiceFeedback";

// Minimal Web Speech API shapes (not in this project's TS DOM lib).
interface SpeechRecognitionInstance {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  maxAlternatives: number;
  onresult: ((ev: SpeechRecognitionResultEvent) => void) | null;
  onerror: ((ev: { error?: string }) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop?: () => void;
}
interface SpeechRecognitionResultEvent {
  results?: ArrayLike<ArrayLike<{ transcript?: string }>>;
}
import { Badge } from "../common/Badge";
import { Button } from "../common/Button";

const NAV_ITEMS: { id: string; label: string; icon: LucideIcon }[] = [
  { id: "home", label: "Home", icon: Home },
  { id: "conversations", label: "Conversations", icon: MessageSquare },
  { id: "memory", label: "Memory", icon: Brain },
  { id: "knowledge", label: "Knowledge", icon: BookOpen },
  { id: "automations", label: "Automations", icon: Clock },
  { id: "activity", label: "Activity", icon: Activity },
  { id: "models", label: "Models", icon: Bot },
  { id: "settings", label: "Settings", icon: Settings },
];

import { useLayoutPrefs } from "../../hooks/useLayoutPrefs";

// Whisper/browser STT boilerplate phrases that are almost never real user
// speech. Mirrors services/assistant/src/jarvis/audio/providers.py.
export const STT_HALLUCINATION_PHRASES: ReadonlySet<string> = new Set([
  "thank you",
  "thanks for watching",
  "thank you for watching",
  "ill see you in the next video",
  "see you in the next video",
  "thats what im talking about",
  "where did the big house go",
  "please subscribe",
  "like and subscribe",
  "subtitles by",
  "bye",
  "okay",
  "you",
  "the",
  "so",
  "i love you",
  "sorry",
  "oh",
  "hmm",
  "um",
  "uh",
  "yeah",
  "yes",
  "no",
  "thanks",
  "a",
  "i",
  "it",
  "oh my god",
  "im unable to plan that action right now",
  "oh i cant believe it",
  "i cant believe it",
]);

// eslint-disable-next-line react-refresh/only-export-components
export function normalizeSttTranscript(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9 ]+/g, "")
    .trim();
}

// eslint-disable-next-line react-refresh/only-export-components
export function isIgnorableTranscript(text: string): boolean {
  const norm = normalizeSttTranscript(text);
  if (norm.length < 3) return true;
  if (STT_HALLUCINATION_PHRASES.has(norm)) return true;
  const sentences = norm
    .split(/[.!?]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (sentences.length >= 3 && new Set(sentences).size === 1) return true;
  return false;
}

// Aliases for compatibility with backend naming / possible test imports.
// eslint-disable-next-line react-refresh/only-export-components
export const isHallucinated = isIgnorableTranscript;
// eslint-disable-next-line react-refresh/only-export-components
export const _is_hallucinated = isIgnorableTranscript;
// eslint-disable-next-line react-refresh/only-export-components
export const shouldIgnoreTranscript = isIgnorableTranscript;
// eslint-disable-next-line react-refresh/only-export-components
export const isSttNoise = isIgnorableTranscript;

// ── Echo hard-gate ─────────────────────────────────────────────────
// The hands-free mic must never capture JARVIS's own speechSynthesis
// output: transcribing it feeds the self-talk loop (phantom turns the
// assistant then answers). The store's isSpeaking flag flickers between
// queued utterances, so the gate reads the actual speechSynthesis state
// plus the settle timestamp maintained by the App speech pipeline
// (store.speechSettledAt).

/** Cooldown after speech fully settles before hands-free may listen again.
 * Kept short: the reply-similarity guard (isEchoOfReply) already blocks real
 * echo, so a long wait only delayed the next command. */
export const SPEECH_SETTLE_COOLDOWN_MS = 300;
/**
 * Chrome/WebView2 can leave `speechSynthesis.speaking` stuck true after a
 * cancel or pause, and `speechSettledAt` is 0 while speech is considered live.
 * Without a ceiling that combination makes isEchoUnsafe() true forever, which
 * parked the hands-free loop for minutes (observed: 186s with no retry).
 * After this long of continuous "busy" with no settle evidence, treat the flag
 * as stuck and let the mic reopen; the reply-similarity guard still drops any
 * echo that slips through. Kept short enough that a stuck flag costs seconds,
 * not half a minute.
 */
export const ECHO_STUCK_BUSY_MS = 8000;
/** A stale "settled" timestamp plus a still-busy synth is treated as stuck
 * after this long, so the mic is not blocked for a full reply length. */
export const ECHO_STUCK_SETTLED_MS = 2500;
/** Consecutive parks allowed before the restart loop force-kicks the mic. */
export const HANDS_FREE_MAX_PARK_RETRIES = 12;
/** Barge-in needs sustained loud speech, not ambient TV noise. */
export const BARGE_IN_RMS = 0.09;
export const BARGE_IN_FRAMES = 8; // consecutive 100ms frames
/**
 * Mic-driven barge-in is off. WebView2's echo cancellation leaks the
 * synthesiser's own voice into the microphone, so speaker bleed crossed the
 * 0.09 threshold and cancelled replies after ten or twenty words. Interrupting
 * a reply now uses the Stop button; the mic never cuts speech mid-sentence.
 */
export const MIC_BARGE_IN_ENABLED = false;
/** Hands-free VAD thresholds (per 100ms frame).
 * Real mics (with echo cancellation + noise suppression) produce ~0.007-0.010
 * RMS for normal speech. The old 0.015 floor discarded every quiet clip
 * client-side as "heard nothing", so it is set just above the digital-silence
 * floor (0.0005) and well below measured speech. */
export const HANDS_FREE_VOICED_RMS = 0.004;
/** A spoken command as short as "open Excel" is about 400ms of voiced audio,
 * so the old 800ms floor silently rejected every short command — the reported
 * "only 7-9 of 10 utterances are taken". The backend confidence gate still
 * rejects noise decodes, so a low floor here costs nothing. */
export const HANDS_FREE_MIN_VOICED_MS = 350;
/** Silence that ends a clip. Must exceed a natural mid-sentence pause:
 * at 1200ms the loop cut users off mid-question and answered half of it, but
 * 2.2s added noticeable lag after the user finished speaking. 1.6s tolerates
 * normal pauses while submitting faster. */
export const HANDS_FREE_SILENCE_STOP_MS = 1600;
/** Hard bound for a clip that never reached the voiced minimum: keep waiting
 * for the user to finish, but do not stall the loop forever on a blip. */
export const HANDS_FREE_ABANDON_MS = 4000;
export const HANDS_FREE_NO_SPEECH_MS = 6000;
export const HANDS_FREE_QUIET_PEAK_RMS = 0.004;

/** True while the browser synthesizer is speaking or has utterances queued. */
// eslint-disable-next-line react-refresh/only-export-components
export function isSpeechSynthesisBusy(): boolean {
  try {
    const synth = window.speechSynthesis;
    return !!synth && (synth.speaking || synth.pending);
  } catch {
    return false;
  }
}

/** When the synthesizer first reported "busy" in the current streak (0 = idle). */
let echoBusySince = 0;

/**
 * True while opening the mic would risk recording JARVIS's own TTS: the
 * synthesizer is speaking/pending (speech live, speechSettledAt === 0), or
 * speech has not been quiet for SPEECH_SETTLE_COOLDOWN_MS yet. After a
 * settle/cancel the timestamp is authoritative — Chrome leaves speaking
 * stuck true after cancel().
 */
// eslint-disable-next-line react-refresh/only-export-components
export function isEchoUnsafe(nowMs: number = Date.now()): boolean {
  const { speechSettledAt, speechCancelled } = useAssistantStore.getState();
  const settledRecently =
    speechSettledAt > 0 && nowMs - speechSettledAt < SPEECH_SETTLE_COOLDOWN_MS;
  const busy = isSpeechSynthesisBusy();
  // Track how long the synth has claimed to be busy with no settle evidence.
  // Chrome leaves speechSynthesis.speaking stuck true after cancel(), so a
  // permanently-true flag must not block the mic forever (it parked the
  // hands-free loop for minutes). Reset whenever the synth reports idle.
  if (!busy) {
    echoBusySince = 0;
  } else if (echoBusySince === 0) {
    echoBusySince = nowMs;
  }
  const stuckBusy =
    busy && speechSettledAt === 0 && nowMs - echoBusySince > ECHO_STUCK_BUSY_MS;
  // Chrome leaves speechSynthesis.speaking stuck true after cancel(). Once
  // speech has been settled for longer than the cooldown, treat the synth as
  // stuck and unblock the mic instead of waiting forever.
  const stuckSettled =
    speechSettledAt > 0 && nowMs - speechSettledAt > ECHO_STUCK_SETTLED_MS;
  if (stuckSettled || stuckBusy) return false;
  // A busy synth is unsafe unless a cancel has already settled it. A fresh
  // speech start resets the settle timestamp to 0, so it re-blocks even when
  // the previous utterance had been cancelled.
  return (
    (busy && (speechSettledAt === 0 || !speechCancelled)) || settledRecently
  );
}

/** Test hook: clears the stuck-busy clock so tests start from a clean slate. */
// eslint-disable-next-line react-refresh/only-export-components
export function resetEchoBusyClock(): void {
  echoBusySince = 0;
}

/**
 * What a hands-free kick should do right now. While JARVIS speaks we listen
 * for a barge-in instead of recording: recording over TTS only produced full
 * 20s clips of our own echo that transcribed to no_speech, starving the loop.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function handsFreeKickAction(input: {
  recording: boolean;
  speaking: boolean;
}): "retry" | "barge_in_monitor" | "record" {
  if (input.recording) return "retry";
  if (input.speaking) return "barge_in_monitor";
  return "record";
}

/** Restart parks are bounded so a stuck gate can never park the loop. */
// eslint-disable-next-line react-refresh/only-export-components
export function handsFreeShouldForceKick(parkRetries: number): boolean {
  return parkRetries >= HANDS_FREE_MAX_PARK_RETRIES;
}

/** Minimum token overlap (Jaccard) that marks a transcript as our own reply. */
export const ECHO_JACCARD_THRESHOLD = 0.6;
/** A partial capture this long relative to the reply is treated as echo. */
export const ECHO_SUBSTRING_RATIO = 0.6;

function transcriptTokens(normalized: string): Set<string> {
  return new Set(normalized.split(" ").filter((token) => token.length > 0));
}

/**
 * Reply-similarity guard for full duplex. Hardware AEC cannot remove every
 * sample of JARVIS's own voice, so instead of muting the mic while speaking we
 * compare the transcript with the last spoken reply: an exact/partial capture
 * of it, or one sharing >=60% of its tokens, is echo and must be dropped.
 * Genuine new sentences and loose paraphrases stay (they differ in tokens).
 */
// eslint-disable-next-line react-refresh/only-export-components
export function isEchoOfReply(transcript: string, reply: string): boolean {
  const said = normalizeSttTranscript(transcript);
  const spoken = normalizeSttTranscript(reply);
  if (!said || !spoken) return false;
  if (
    said.length >= Math.floor(spoken.length * ECHO_SUBSTRING_RATIO) &&
    (spoken.includes(said) || said.includes(spoken))
  ) {
    return true;
  }
  const saidTokens = transcriptTokens(said);
  const spokenTokens = transcriptTokens(spoken);
  let shared = 0;
  saidTokens.forEach((token) => {
    if (spokenTokens.has(token)) shared += 1;
  });
  const union = saidTokens.size + spokenTokens.size - shared;
  return union > 0 && shared / union >= ECHO_JACCARD_THRESHOLD;
}

/** Mutable state tracked across the 100ms VAD frames of one clip. */
export interface HandsFreeVadState {
  heardSpeech: boolean;
  voicedMs: number;
  silenceMs: number;
  noSpeechMs: number;
  peakRms: number;
}

// eslint-disable-next-line react-refresh/only-export-components
export function initialHandsFreeVadState(): HandsFreeVadState {
  return {
    heardSpeech: false,
    voicedMs: 0,
    silenceMs: 0,
    noSpeechMs: 0,
    peakRms: 0,
  };
}

/**
 * One 100ms VAD frame of the hands-free monitor. "stop" ends the clip for
 * submission, "discard" ends it without transcription.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function handsFreeVadFrame(
  state: HandsFreeVadState,
  rms: number,
): { state: HandsFreeVadState; action: "continue" | "stop" | "discard" } {
  const next: HandsFreeVadState = {
    ...state,
    peakRms: Math.max(state.peakRms, rms),
  };
  if (rms > HANDS_FREE_VOICED_RMS) {
    next.heardSpeech = true;
    next.voicedMs = state.voicedMs + 100;
    next.silenceMs = 0;
    return { state: next, action: "continue" };
  }
  if (state.heardSpeech) {
    next.silenceMs = state.silenceMs + 100;
    // Never end a clip that is still below the voiced minimum: the
    // acceptance rule would throw it away and the turn would be lost
    // silently. Keep listening so the user can finish their sentence.
    if (
      next.silenceMs >= HANDS_FREE_SILENCE_STOP_MS &&
      state.voicedMs >= HANDS_FREE_MIN_VOICED_MS
    ) {
      return { state: next, action: "stop" };
    }
    // Abandoned clip: never enough speech, and the user has gone quiet.
    if (next.silenceMs >= HANDS_FREE_ABANDON_MS) {
      return { state: next, action: "stop" };
    }
    return { state: next, action: "continue" };
  }
  next.noSpeechMs = state.noSpeechMs + 100;
  if (next.noSpeechMs >= HANDS_FREE_NO_SPEECH_MS) {
    // Quiet mics may never cross the speech threshold: only discard when
    // the window was truly silent.
    return {
      state: next,
      action: next.peakRms < HANDS_FREE_QUIET_PEAK_RMS ? "discard" : "stop",
    };
  }
  return { state: next, action: "continue" };
}

/**
 * Acceptance rule for a finished hands-free clip: it may only be submitted
 * for transcription when the VAD observed at least HANDS_FREE_MIN_VOICED_MS
 * of cumulative voiced speech. Clips that overlapped TTS (discard flag) or
 * that were too short/blippy are thrown away.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function handsFreeClipAccepted(
  voicedMs: number,
  vadRan: boolean,
  discard: boolean,
): boolean {
  if (discard) return false;
  if (vadRan && voicedMs < HANDS_FREE_MIN_VOICED_MS) return false;
  return true;
}

/**
 * Steady "listening" state for the left mic button. In continuous mode the
 * per-clip record/stop cycle is an internal detail: tying the indicator to
 * `isRecording` made it blink on every rejected clip and immediate restart.
 * While the hands-free loop is armed the button stays lit across restarts.
 */
/** Record one voice-pipeline hop for the Diagnostics panel. */
function voiceTrace(hop: string, detail?: string): void {
  useAssistantStore.getState().pushVoiceTrace(hop, detail);
}

// eslint-disable-next-line react-refresh/only-export-components
export function micButtonListening(args: {
  isListeningSTT: boolean;
  isRecording: boolean;
  continuousListening: boolean;
  muted: boolean;
  micPermissionGranted: boolean;
  /** Authoritative state; when present it replaces the flag combination. */
  voiceState?: VoiceState;
}): boolean {
  if (args.muted) return false;
  if (args.voiceState !== undefined) {
    return voiceStateShowsListening(args.voiceState);
  }
  if (args.isListeningSTT || args.isRecording) return true;
  return args.continuousListening && args.micPermissionGranted;
}

export function LeftNav({ onOpenGuide }: { onOpenGuide?: () => void } = {}) {
  const { activeScreen, setActiveScreen, ollamaHealthy, micEnabled } =
    useAssistantStore();
  const { prefs } = useLayoutPrefs();
  const collapsed = prefs.navCollapsed;
  const handleOpenGuide = () => {
    if (onOpenGuide) onOpenGuide();
    else window.dispatchEvent(new Event("jarvis:open-onboarding"));
  };

  return (
    <nav
      className={`hud-sidebar fixed left-0 top-0 bottom-0 z-20 flex flex-col border-r border-surface-panel transition-[width] duration-150 ${
        collapsed ? "w-16" : "w-64"
      }`}
      style={{
        backgroundColor: `rgba(9, 15, 28, ${prefs.panelOpacity})`,
        backgroundImage:
          "linear-gradient(180deg, rgb(var(--accent) / 0.08), transparent 26%)",
        backdropFilter: prefs.panelOpacity < 0.95 ? "blur(12px)" : undefined,
      }}
      aria-label="Main navigation"
    >
      <div className="border-b border-surface-panel/70 p-4">
        <div className="flex items-center gap-3">
          <div
            className="hud-brand-mark flex h-9 w-9 shrink-0 items-center justify-center font-display text-base font-bold"
            aria-hidden="true"
          >
            J
          </div>
          {!collapsed && (
            <div className="min-w-0">
              <span className="block truncate font-display text-sm font-bold tracking-[0.2em] text-light">
                JARVIS
              </span>
              <span className="block truncate text-[9px] uppercase tracking-[0.22em] text-accent-cyan/75">
                Command OS
              </span>
            </div>
          )}
        </div>
      </div>

      <div className="scrollbar-hud flex-1 space-y-1 overflow-y-auto px-2 py-3">
        <p
          className={
            collapsed
              ? "sr-only"
              : "px-3 pb-1 text-[9px] font-semibold uppercase tracking-[0.22em] text-status-idle/70"
          }
        >
          Modules
        </p>
        {NAV_ITEMS.map((item) => {
          const active = activeScreen === item.id;
          const Icon = item.icon;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => setActiveScreen(item.id as any)}
              title={collapsed ? item.label : undefined}
              className={`hud-nav-item w-full px-3 py-2.5 text-sm ${
                active ? "hud-nav-item-active" : ""
              } ${collapsed ? "justify-center" : ""}`}
              aria-pressed={active}
              aria-label={collapsed ? item.label : undefined}
            >
              <Icon className="h-[18px] w-[18px] shrink-0" aria-hidden="true" />
              {!collapsed && <span className="truncate">{item.label}</span>}
              {!collapsed && active && (
                <span
                  className="hud-status-dot ml-auto"
                  data-tone="live"
                  aria-hidden="true"
                />
              )}
            </button>
          );
        })}
      </div>

      <div className="space-y-1 border-t border-surface-panel/70 p-3">
        <button
          type="button"
          onClick={handleOpenGuide}
          title={collapsed ? "Open guide" : undefined}
          aria-label="Open guide"
          className={`hud-nav-item mb-2 w-full px-3 py-2 text-sm ${
            collapsed ? "justify-center" : ""
          }`}
        >
          <BookOpen className="h-[18px] w-[18px] shrink-0" aria-hidden="true" />
          {!collapsed && <span>Guide</span>}
        </button>
        <CardStatusRow label="Ollama" healthy={ollamaHealthy} />
        <CardStatusRow label="Microphone" healthy={micEnabled} />
      </div>
    </nav>
  );
}

function CardStatusRow({
  label,
  healthy,
}: {
  label: string;
  healthy: boolean;
}) {
  return (
    <div className="flex items-center justify-between gap-2 px-3 py-1.5 text-[10px] uppercase tracking-wider">
      <span className="truncate text-status-idle">{label}</span>
      <span className="inline-flex shrink-0 items-center gap-1.5 text-light/80">
        <span
          className="hud-status-dot"
          data-tone={healthy ? "ok" : "error"}
          aria-hidden="true"
        />
        {healthy ? "ok" : "offline"}
      </span>
    </div>
  );
}

export function TelemetryHeader({
  title,
  subtitle,
  onOpenGuide,
}: {
  title: string;
  subtitle: string;
  onOpenGuide?: () => void;
}) {
  const {
    state,
    sidecarConnected,
    ollamaHealthy,
    selectedModel,
    micEnabled,
    micPermissionGranted,
    audioLevelUser,
    audioLevelAi,
    inputDeviceId,
    setAudioLevel,
    setAudioLevelUser,
    reducedMotion,
  } = useAssistantStore();

  const levelUser = Math.round(Math.min(1, Math.max(0, audioLevelUser)) * 100);
  const levelAi = Math.round(Math.min(1, Math.max(0, audioLevelAi)) * 100);
  const micReady = micPermissionGranted && micEnabled;

  // Real microphone level: AnalyserNode RMS pushed to store.audioLevel.
  useEffect(() => {
    if (!micPermissionGranted || !micEnabled) {
      setAudioLevel(0);
      setAudioLevelUser(0);
      return;
    }
    let stopped = false;
    let rafId = 0;
    let stream: MediaStream | null = null;
    let ctx: AudioContext | null = null;
    const teardown = () => {
      stopped = true;
      cancelAnimationFrame(rafId);
      stream?.getTracks().forEach((t) => t.stop());
      stream = null;
      void ctx?.close().catch(() => undefined);
      ctx = null;
    };
    const constraints: MediaStreamConstraints = {
      audio: inputDeviceId ? { deviceId: { exact: inputDeviceId } } : true,
    };
    navigator.mediaDevices
      ?.getUserMedia(constraints)
      .then((s) => {
        if (stopped) {
          s.getTracks().forEach((t) => t.stop());
          return;
        }
        stream = s;
        ctx = new AudioContext();
        const src = ctx.createMediaStreamSource(s);
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 1024;
        src.connect(analyser);
        const buf = new Uint8Array(analyser.fftSize);
        let smoothed = 0;
        let peak = 0;
        let peakHold = 0;
        let lastPush = 0;
        const tick = () => {
          if (stopped) return;
          analyser.getByteTimeDomainData(buf);
          let sum = 0;
          for (let i = 0; i < buf.length; i++) {
            const v = (buf[i] - 128) / 128;
            sum += v * v;
          }
          const rawRms = Math.sqrt(sum / buf.length);
          const rms = rawRms < 0.003 ? 0 : Math.min(1, rawRms * 2.2);
          if (rms >= peak) {
            peak = rms;
            peakHold = 6;
          } else if (peakHold > 0) {
            peakHold -= 1;
          } else {
            peak = Math.max(rms, peak * 0.88);
          }
          const target = Math.max(rms, peak);
          smoothed = smoothed * 0.6 + target * 0.4;
          // Push to the store at ~10Hz, not per animation frame: every
          // store write re-renders all whole-store subscribers (App).
          const now = performance.now();
          if (now - lastPush > 100) {
            lastPush = now;
            setAudioLevel(Number(smoothed.toFixed(3)));
            setAudioLevelUser(Number(smoothed.toFixed(3)));
          }
          rafId = requestAnimationFrame(tick);
        };
        tick();
      })
      .catch(() => {
        setAudioLevel(0);
        setAudioLevelUser(0);
      });
    return teardown;
  }, [
    micPermissionGranted,
    micEnabled,
    inputDeviceId,
    setAudioLevel,
    setAudioLevelUser,
  ]);

  return (
    <header
      className="hud-panel hud-telemetry mb-5 flex flex-wrap items-center gap-x-5 gap-y-3 px-4 py-3.5"
      aria-label="Assistant telemetry"
    >
      <div className="min-w-[14rem] flex-1">
        <div className="flex items-center gap-2">
          <span className="hud-kicker">JARVIS // Command Center</span>
          <span
            className="hud-status-dot"
            data-tone={sidecarConnected ? "live" : "error"}
            aria-hidden="true"
          />
        </div>
        <h1 className="mt-1 truncate font-display text-xl font-semibold tracking-wide text-light">
          {title}
        </h1>
        <p className="text-xs text-status-idle">{subtitle}</p>
        <div
          className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2"
          aria-label="Live voice"
        >
          <div className="flex items-center gap-2" aria-label="User audio">
            <span
              className="inline-block h-3 w-3 rounded-full bg-accent-cyan"
              style={{
                transform: `scale(${(1 + audioLevelUser * 0.8).toFixed(2)})`,
                boxShadow: `0 0 ${Math.round(8 + audioLevelUser * 20)}px rgb(var(--accent) / ${(
                  0.3 +
                  audioLevelUser * 0.5
                ).toFixed(2)})`,
                animation: reducedMotion
                  ? "none"
                  : "pulse 1.2s ease-in-out infinite",
              }}
            />
            <span className="hud-readout text-[10px] uppercase tracking-wider text-status-idle">
              you {Math.round(audioLevelUser * 100)}%
            </span>
          </div>
          <div className="flex items-center gap-2" aria-label="AI audio">
            <span
              className="inline-block h-3 w-3 rounded-full bg-accent-blue"
              style={{
                transform: `scale(${(1 + audioLevelAi * 0.8).toFixed(2)})`,
                boxShadow: `0 0 ${Math.round(8 + audioLevelAi * 20)}px rgb(var(--accent) / ${(
                  0.3 +
                  audioLevelAi * 0.5
                ).toFixed(2)})`,
                animation: reducedMotion
                  ? "none"
                  : "pulse 1.2s ease-in-out infinite",
              }}
            />
            <span className="hud-readout text-[10px] uppercase tracking-wider text-status-idle">
              ai {Math.round(audioLevelAi * 100)}%
            </span>
          </div>
        </div>
        <div className="mt-2 flex w-full max-w-xs gap-2">
          <div
            className="hud-meter flex-1"
            role="meter"
            aria-valuenow={levelUser}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label="Audio level user"
          >
            <div
              className="h-full bg-accent-cyan transition-[width] duration-100"
              style={{ width: `${levelUser}%` }}
            />
          </div>
          <div
            className="hud-meter flex-1"
            role="meter"
            aria-valuenow={levelAi}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label="Audio level ai"
          >
            <div
              className="h-full bg-accent-blue transition-[width] duration-100"
              style={{ width: `${levelAi}%` }}
            />
          </div>
        </div>
      </div>
      <div className="flex min-w-0 flex-col items-end gap-2">
        <div className="flex flex-wrap items-center justify-end gap-1.5 text-xs">
          <Badge variant={isListeningState(state) ? "ok" : "idle"}>
            {(state ?? "idle").replace(/_/g, " ")}
          </Badge>
          <Badge variant={sidecarConnected ? "ok" : "error"}>
            {sidecarConnected ? "sidecar" : "no sidecar"}
          </Badge>
          <Badge variant={ollamaHealthy ? "ok" : "error"}>
            {ollamaHealthy ? "ollama" : "ollama down"}
          </Badge>
          <Badge variant={selectedModel ? "idle" : "error"}>
            {selectedModel ?? "no model"}
          </Badge>
          <Badge variant={micReady ? "ok" : "idle"}>
            mic {micReady ? "ready" : "off"}
          </Badge>
        </div>
        <div className="flex flex-wrap items-center justify-end gap-2">
          <ModeSwitcher compact />
          {onOpenGuide ? (
            <Button
              variant="ghost"
              size="sm"
              className="hud-button"
              onClick={onOpenGuide}
              title="Open the quick guide"
            >
              <BookOpen className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
              Guide
            </Button>
          ) : null}
        </div>
      </div>
    </header>
  );
}

function isListeningState(state: string): boolean {
  return (
    state === "recording" ||
    state === "wake_word_listening" ||
    state === "transcribing" ||
    state === "speaking"
  );
}

/**
 * Hands-free auto-submits must never cancel the in-flight turn: each VAD
 * blip submitting in interrupt mode silently killed the reply being
 * generated ("sent but no response"). Queued mode keeps turns strictly
 * sequential; only a real barge-in (loud sustained speech over TTS) may
 * interrupt. Push-to-talk and typed sends keep the user's turnMode.
 */
export const HANDS_FREE_AUTO_SUBMIT_MODE: TurnMode = "queued";

/**
 * Hands-free listening always runs on the local sidecar path
 * (MediaRecorder → /v1/transcribe), which works fully offline. Browser
 * SpeechRecognition needs internet: with it enabled the local loop was
 * disabled entirely and hands-free did nothing except show the
 * "browser voice recognition lost its connection" error. Browser recognition
 * stays available for the explicit push-to-talk button only.
 */
export const BROWSER_STT_DRIVES_HANDS_FREE = false;

/**
 * What a finished recording should do:
 *   send   → submit the transcript as a turn immediately
 *   insert → fill the composer so the user can review/edit before sending
 */
export type CaptureTarget = "send" | "insert";

/**
 * The one capture-pipeline decision: which target a clip has. Push-to-talk
 * auto-sends by default (the user must never have to press Send); dictation
 * mode is the only explicit opt-in to "insert". Hands-free and barge-in clips
 * always send — a barge-in has to interrupt, and hands-free must stay
 * conversational.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function selectCaptureTarget(args: {
  handsFree: boolean;
  bargeIn: boolean;
  dictationMode: boolean;
}): CaptureTarget {
  if (args.handsFree || args.bargeIn) return "send";
  return args.dictationMode ? "insert" : "send";
}

interface BottomDockProps {
  onSendMessage: (text?: string, opts?: { mode?: TurnMode }) => void;
  inputValue: string;
  onInputChange: (value: string) => void;
}

export function BottomDock({
  onSendMessage,
  inputValue,
  onInputChange,
}: BottomDockProps) {
  const {
    state,
    micEnabled,
    micPermissionGranted,
    selectedModel,
    sidecarConnected,
    sidecarUrl,
    authToken,
    sidePanelOpen,
    setSidePanelOpen,
    setMicPermissionGranted,
    setMicEnabled,
    setLastError,
    inputDeviceId,
    continuousListening,
    setContinuousListening,
    muted,
    setMuted,
    browserSttEnabled,
    setBrowserSttEnabled,
    isSpeaking,
    dictationMode,
    setLiveTranscript,
    voiceState,
    setVoiceState,
    voiceStatus,
    setVoiceStatus,
  } = useAssistantStore();

  // One authoritative state drives the dock: the legacy `state` flags are
  // only a fallback for paths that have not migrated yet.
  const isListening =
    voiceState !== "off" ||
    state === "recording" ||
    state === "transcribing" ||
    state === "speaking";

  const handleInputKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      onSendMessage();
    }
  };

  // Push-to-talk: browser SpeechRecognition (no sidecar STT endpoint yet).
  // Result transcript is bridged straight into onSendMessage so voice turns
  // work end-to-end today; local faster-whisper can replace this later.
  const recognitionRef = useRef<SpeechRecognitionInstance | null>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const recordedChunksRef = useRef<Blob[]>([]);
  const recordingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [isListeningSTT, setIsListeningSTT] = useState(false);
  const [isRecording, setIsRecording] = useState(false);

  // Advisory status lines are debounced in the store and expire via the
  // watchdog; remember the last one so a repeated hands-free rejection does
  // not flash the same message again right after it expires.
  const lastVoiceStatusRef = useRef<PublishedVoiceStatus | null>(null);
  const publishVoiceStatus = (message: string | null) => {
    if (message === null) {
      lastVoiceStatusRef.current = null;
      setVoiceStatus(null);
      return;
    }
    const before = useAssistantStore.getState().voiceStatus;
    if (before === message) return;
    const now = Date.now();
    if (
      !shouldPublishRepeatedStatus(lastVoiceStatusRef.current, message, now)
    ) {
      return;
    }
    setVoiceStatus(message);
    if (useAssistantStore.getState().voiceStatus === message) {
      lastVoiceStatusRef.current = { text: message, at: now };
    }
  };
  const clearVoiceStatus = () => {
    lastVoiceStatusRef.current = null;
    setVoiceStatus(null);
  };

  // Latest flags for timer/event callbacks (avoids stale closures).
  const continuousListeningRef = useRef(continuousListening);
  continuousListeningRef.current = continuousListening;
  const mutedRef = useRef(muted);
  mutedRef.current = muted;
  const sidecarUrlRef = useRef(sidecarUrl);
  sidecarUrlRef.current = sidecarUrl;
  const authTokenRef = useRef(authToken);
  authTokenRef.current = authToken;

  // Hands-free loop for the sidecar STT path (MediaRecorder → /v1/transcribe).
  const handsFreeStartRef = useRef<(() => void) | null>(null);
  const handsFreeRecordingRef = useRef(false);
  const handsFreeMonitorRef = useRef<ReturnType<typeof setInterval> | null>(
    null,
  );
  const handsFreeAudioCtxRef = useRef<AudioContext | null>(null);
  // Per-clip VAD state: cumulative voiced ms, trailing silence, etc.
  const handsFreeVadRef = useRef<HandsFreeVadState>(initialHandsFreeVadState());
  // True when the per-clip RMS monitor actually ran (analyser available).
  const handsFreeVadRanRef = useRef(false);
  // Consecutive hands-free clips recorded without a working analyser.
  const handsFreeBlindClipRef = useRef(0);
  // True when this clip started from a barge-in (user talked over TTS):
  // that clip alone may interrupt the in-flight turn, the rest queue.
  const handsFreeBargeInRef = useRef(false);

  // Stop spoken output everywhere it can be interrupted (barge-in, mute,
  // stop button) and tell the app to drop its pending-TTS buffer.
  const stopSpeechOutput = () => {
    try {
      window.speechSynthesis?.cancel();
    } catch {
      // Speech synthesis unavailable.
    }
    try {
      // Mark speech as settled right here too (the app listener mirrors
      // this): the echo gate must open again after a cancel even if Chrome
      // leaves speechSynthesis.speaking stuck true.
      useAssistantStore.getState().setSpeechSettledAt(Date.now());
      // A stopped/muted reply must not leave a stale listening advisory up.
      useAssistantStore.getState().setVoiceStatus(null);
    } catch {
      // ignore
    }
    try {
      window.dispatchEvent(new CustomEvent("jarvis:speech-stopped"));
    } catch {
      // ignore
    }
  };
  const handsFreeDiscardRef = useRef(false);
  const handsFreeRestartTimerRef = useRef<ReturnType<typeof setTimeout> | null>(
    null,
  );
  // Consecutive parks while the echo gate blocks the restart. Bounded so a
  // stuck synthesizer flag can delay the mic but never park it indefinitely.
  const handsFreeParkRetriesRef = useRef(0);

  // Barge-in: listen while the assistant speaks so the user can interrupt.
  const bargeInStreamRef = useRef<MediaStream | null>(null);
  const bargeInCtxRef = useRef<AudioContext | null>(null);
  const bargeInTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const bargeInFramesRef = useRef(0);
  const bargeInDuckedRef = useRef(false);

  // Full duplex without muting: while the user talks over JARVIS, pause the
  // synthesizer (the only reliable volume control in browsers) and resume it
  // if the speech was not a real barge-in.
  /**
   * Ducking is trace-only now. WebView2's speechSynthesis pause()/resume() is
   * unreliable: a pause that never resumes truncates the reply mid-sentence,
   * which is exactly what users reported ("it covered two or three sentences
   * and then the voice just stopped"). A real barge-in still stops speech
   * outright through stopSpeechOutput().
   */
  const duckSpeechOutput = (ducked: boolean) => {
    if (bargeInDuckedRef.current === ducked) return;
    bargeInDuckedRef.current = ducked;
    voiceTrace(ducked ? "tts_ducked" : "tts_resumed");
  };

  /**
   * The single capture-pipeline sink. Browser SpeechRecognition and the
   * MediaRecorder/sidecar path both end here with an explicit target, so
   * "send" vs "insert" can never diverge between paths.
   */
  const submitTranscript = (
    rawText: string,
    target: CaptureTarget,
    ctx: { handsFree: boolean; bargeIn: boolean },
  ) => {
    const text = rawText.trim();
    if (!text) return;
    // A usable transcript clears any prior "still listening" advisory so it
    // cannot linger into the new turn.
    clearVoiceStatus();
    voiceTrace(
      "submit_target",
      `target=${target} handsFree=${ctx.handsFree} bargeIn=${ctx.bargeIn} chars=${text.length}`,
    );
    if (target === "insert") {
      onInputChange(text);
      setLiveTranscript(text);
      document.getElementById("jarvis-chat-input")?.focus();
      return;
    }
    onSendMessage(
      text,
      ctx.handsFree
        ? { mode: ctx.bargeIn ? "interrupt" : HANDS_FREE_AUTO_SUBMIT_MODE }
        : undefined,
    );
  };

  const startListening = async () => {
    const w = window as unknown as {
      SpeechRecognition?: new () => SpeechRecognitionInstance;
      webkitSpeechRecognition?: new () => SpeechRecognitionInstance;
    };
    const SR = w.SpeechRecognition ?? w.webkitSpeechRecognition;
    if (typeof SR !== "function") {
      // Fallback: focus typed input so user can still talk via OS dictation.
      document.getElementById("jarvis-chat-input")?.focus();
      return;
    }
    if (!browserSttEnabled) {
      setLastError({
        code: "stt_disabled",
        message:
          "Browser voice recognition is off (offline mode). Enable it in Settings → Voice, or use typed input.",
        recoverable: true,
      });
      document.getElementById("jarvis-chat-input")?.focus();
      return;
    }
    // "aborted" / "already started" errors from the browser.
    if (recognitionRef.current) {
      try {
        recognitionRef.current.stop?.();
      } catch {
        // ignore
      }
      recognitionRef.current = null;
    }
    // Barge-in: the user takes the floor - stop any ongoing speech first.
    clearVoiceStatus();
    setVoiceState("arming", "capture");
    stopSpeechOutput();
    // Open the selected mic for the audio-level meter + permission.
    try {
      const stream = await navigator.mediaDevices?.getUserMedia({
        audio: inputDeviceId ? { deviceId: { exact: inputDeviceId } } : true,
      });
      stream?.getTracks().forEach((t) => t.stop());
      setMicPermissionGranted(true);
      // Capture works — keep the mic status indicator truthful.
      setMicEnabled(true);
    } catch {
      setMicPermissionGranted(false);
    }
    try {
      const rec = new SR();
      recognitionRef.current = rec;
      rec.lang = "en-US";
      rec.interimResults = false;
      rec.maxAlternatives = 1;
      setIsListeningSTT(true);
      rec.onresult = (ev: SpeechRecognitionResultEvent) => {
        const transcript: string = ev?.results?.[0]?.[0]?.transcript ?? "";
        const trimmed = transcript.trim();
        if (!trimmed) {
          setLastError({
            code: "heard_nothing",
            message:
              "No speech detected. Check microphone selection in Settings → Microphone and try again.",
            recoverable: true,
          });
          setTimeout(() => {
            useAssistantStore.getState().clearLastError();
          }, 3000);
          return;
        }
        if (isIgnorableTranscript(trimmed)) {
          // Ignore noise / phantom transcripts.
          voiceTrace("stt_ignorable", `text="${trimmed.slice(0, 40)}"`);
          return;
        }
        // Push-to-talk never needs the Send button: the target helper sends
        // unless dictation was explicitly enabled.
        submitTranscript(
          trimmed,
          selectCaptureTarget({
            handsFree: false,
            bargeIn: false,
            dictationMode,
          }),
          { handsFree: false, bargeIn: false },
        );
      };
      rec.onerror = (ev: { error?: string }) => {
        const kind = ev?.error ?? "unknown";
        // "aborted" fires when we (or the browser) stopped recognition
        // mid-flight; treat it as a benign no-op rather than an error.
        if (kind === "aborted" || kind === "no-speech") {
          return;
        }
        if (kind === "network") {
          setLastError({
            code: "stt_network",
            message:
              "Browser voice recognition needs an internet connection. Disable it in Settings → Voice or use typed input.",
            recoverable: true,
          });
          setBrowserSttEnabled(false);
          return;
        }
        const message =
          kind === "not-allowed"
            ? "Microphone blocked — allow access in the browser prompt."
            : kind === "audio-capture"
              ? "No microphone found — check the input device."
              : `Voice input failed (${kind}).`;
        setLastError({ code: `stt_${kind}`, message, recoverable: true });
      };
      rec.onend = () => {
        recognitionRef.current = null;
        setIsListeningSTT(false);
        // A submitted push-to-talk turn has already moved the voice UI to
        // "thinking"; its recognition end must not overwrite that with off.
        if (useAssistantStore.getState().voiceState !== "thinking") {
          setVoiceState("off", "capture");
        }
      };
      rec.start();
      setVoiceState("listening", "capture");
    } catch {
      recognitionRef.current = null;
      setIsListeningSTT(false);
      setVoiceState("off", "capture");
      document.getElementById("jarvis-chat-input")?.focus();
    }
  };

  // ── Offline STT: record via MediaRecorder → sidecar /v1/transcribe ──
  const cleanupHandsFreeMonitor = () => {
    if (handsFreeMonitorRef.current) {
      clearInterval(handsFreeMonitorRef.current);
      handsFreeMonitorRef.current = null;
    }
    const ctx = handsFreeAudioCtxRef.current;
    handsFreeAudioCtxRef.current = null;
    if (ctx) {
      void ctx.close().catch(() => undefined);
    }
  };

  // Barge-in: while the assistant is speaking, watch the mic (echo-cancelled)
  // and stop the speech the moment the user starts talking over it.
  const cleanupBargeIn = () => {
    if (bargeInTimerRef.current) {
      clearInterval(bargeInTimerRef.current);
      bargeInTimerRef.current = null;
    }
    const ctx = bargeInCtxRef.current;
    bargeInCtxRef.current = null;
    bargeInStreamRef.current?.getTracks().forEach((t) => t.stop());
    bargeInStreamRef.current = null;
    bargeInFramesRef.current = 0;
    // Never leave the synthesizer paused after the monitor stops.
    duckSpeechOutput(false);
    if (ctx) {
      void ctx.close().catch(() => undefined);
    }
  };

  const startBargeInMonitor = () => {
    if (bargeInTimerRef.current || bargeInStreamRef.current) return;
    if (!continuousListeningRef.current || mutedRef.current) return;
    // A full-duplex clip already monitors the mic for barge-in; a second
    // stream would only duplicate work.
    if (handsFreeRecordingRef.current) return;
    void (async () => {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            ...(inputDeviceId ? { deviceId: { exact: inputDeviceId } } : {}),
          },
        });
        if (!isSpeakingRef.current) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        bargeInStreamRef.current = stream;
        const ctx = new AudioContext();
        bargeInCtxRef.current = ctx;
        void ctx.resume().catch(() => undefined);
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 512;
        ctx.createMediaStreamSource(stream).connect(analyser);
        const data = new Uint8Array(analyser.fftSize);
        bargeInTimerRef.current = setInterval(() => {
          analyser.getByteTimeDomainData(data);
          let sum = 0;
          for (let i = 0; i < data.length; i++) {
            const v = (data[i] - 128) / 128;
            sum += v * v;
          }
          const rms = Math.sqrt(sum / data.length);
          // Barge-in requires sustained, clearly-loud speech. The old
          // RMS>0.06 × 3 frames fired on ambient TV noise, cancelling the
          // reply and handing the mic to the TV (echo loop feeder).
          if (rms > BARGE_IN_RMS) {
            bargeInFramesRef.current += 1;
            duckSpeechOutput(true);
          } else {
            bargeInFramesRef.current = 0;
            duckSpeechOutput(false);
          }
          if (
            MIC_BARGE_IN_ENABLED &&
            bargeInFramesRef.current >= BARGE_IN_FRAMES &&
            useAssistantStore.getState().voiceState === "speaking"
          ) {
            voiceTrace("barge_in", `rms=${rms.toFixed(3)} monitor=speech`);
            stopSpeechOutput();
            duckSpeechOutput(false);
            const store = useAssistantStore.getState();
            store.setIsSpeaking(false);
            if (store.state === "speaking") store.setState("idle");
            isSpeakingRef.current = false;
            cleanupBargeIn();
            // A real barge-in takes the voice UI over from TTS and the next
            // clip carries the user's interruption (target send, interrupt).
            setVoiceState("capturing", "capture");
            handsFreeBargeInRef.current = true;
            scheduleHandsFreeRestart(50);
          }
        }, 100);
      } catch {
        // Mic unavailable: skip barge-in silently.
      }
    })();
  };

  // Self-healing restart for hands-free. Full duplex: the mic may reopen while
  // JARVIS is still speaking (echo is dropped later by the reply-similarity
  // guard), so only an already-running clip defers the restart. The post-speech
  // settle cooldown is still honoured as a cheap guard against capturing the
  // tail of an utterance.
  const scheduleHandsFreeRestart = (delayMs = 300) => {
    if (!continuousListeningRef.current || mutedRef.current) return;
    if (handsFreeRestartTimerRef.current) {
      clearTimeout(handsFreeRestartTimerRef.current);
    }
    handsFreeRestartTimerRef.current = setTimeout(() => {
      handsFreeRestartTimerRef.current = null;
      if (!continuousListeningRef.current || mutedRef.current) return;
      if (
        handsFreeRecordingRef.current ||
        mediaRecorderRef.current?.state === "recording"
      ) {
        scheduleHandsFreeRestart(200);
        return;
      }
      const speechJustSettled = isEchoUnsafe() && !isSpeakingRef.current;
      if (speechJustSettled) {
        // Short post-speech settle cooldown — restart promptly instead of
        // opening the mic over the tail while keeping the next command snappy.
        handsFreeParkRetriesRef.current += 1;
        if (handsFreeShouldForceKick(handsFreeParkRetriesRef.current)) {
          // The gate has blocked long enough that it may be stuck; kick
          // anyway. startRecording re-checks the gate, and any echo that
          // slips through is dropped by the reply-similarity guard.
          voiceTrace(
            "hf_force_kick",
            `parks=${handsFreeParkRetriesRef.current}`,
          );
          handsFreeParkRetriesRef.current = 0;
          cleanupBargeIn();
          handsFreeStartRef.current?.();
          return;
        }
        scheduleHandsFreeRestart(150);
        return;
      }
      handsFreeParkRetriesRef.current = 0;
      cleanupBargeIn();
      handsFreeStartRef.current?.();
    }, delayMs);
  };

  const startRecording = async (handsFree = false) => {
    if (mediaRecorderRef.current?.state === "recording") return;
    if (!sidecarUrl || !authToken) {
      if (handsFree) scheduleHandsFreeRestart(1000);
      else {
        setLastError({
          code: "sidecar_disconnected",
          message: "Sidecar is not connected yet.",
          recoverable: true,
        });
        setTimeout(() => {
          useAssistantStore.getState().clearLastError();
        }, 3000);
      }
      return;
    }
    if (!handsFree) clearVoiceStatus();
    if (handsFree) {
      // Full duplex: recording during TTS is allowed (hardware AEC + the
      // reply-similarity guard keep our own voice out of the turn). Only a
      // clip that is already running defers a new one.
      if (isSpeakingRef.current) {
        voiceTrace("capture_during_tts", "full-duplex capture");
      } else if (isEchoUnsafe()) {
        // Post-speech settle cooldown: too soon after our own voice.
        voiceTrace("hf_gate_blocked", `echoUnsafe=true state=${state}`);
        scheduleHandsFreeRestart(150);
        return;
      }
    }
    // A new user clip takes the floor: stop any ongoing speech. While TTS is
    // speaking in full duplex the voice state stays "speaking" until the
    // monitor confirms a real barge-in — and a hands-free clip must NOT cancel
    // the reply it was started alongside.
    if (!isSpeakingRef.current) setVoiceState("arming", "capture");
    if (!handsFree) stopSpeechOutput();
    try {
      // Echo cancellation keeps JARVIS's own spoken replies out of the
      // recording, otherwise Whisper transcribes them as user speech.
      const audioConstraints: MediaTrackConstraints = {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      };
      if (inputDeviceId) audioConstraints.deviceId = { exact: inputDeviceId };
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: audioConstraints,
      });
      setMicPermissionGranted(true);
      // Capture demonstrably works — the mic status indicator must say so
      // (micReady = permission && micEnabled was stuck "off" before).
      setMicEnabled(true);
      recordedChunksRef.current = [];
      const mimeType = MediaRecorder.isTypeSupported("audio/webm")
        ? "audio/webm"
        : MediaRecorder.isTypeSupported("audio/mp4")
          ? "audio/mp4"
          : "";
      const mr = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
      mediaRecorderRef.current = mr;
      const blobType = mimeType || "audio/webm";
      mr.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) recordedChunksRef.current.push(e.data);
      };
      mr.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        cleanupHandsFreeMonitor();
        handsFreeRecordingRef.current = false;
        mediaRecorderRef.current = null;
        setIsRecording(false);
        setVoiceState("transcribing", "capture");
        if (handsFree) {
          // Echo/VAD acceptance rule: clips that overlapped TTS (discard
          // flag set by the monitor) or that never accumulated >=800ms of
          // voiced audio are thrown away without transcription — phantom
          // blips must not become turns. Never silently: every reject is
          // traced and surfaced in the single voice status line.
          if (
            !handsFreeClipAccepted(
              handsFreeVadRef.current.voicedMs,
              handsFreeVadRanRef.current,
              handsFreeDiscardRef.current,
            )
          ) {
            voiceTrace(
              "hf_clip_rejected",
              `voiced=${handsFreeVadRef.current.voicedMs}ms vadRan=${
                handsFreeVadRanRef.current
              } discard=${handsFreeDiscardRef.current} peak=${handsFreeVadRef.current.peakRms.toFixed(
                4,
              )}`,
            );
            publishVoiceStatus(
              "Heard only a blip — still listening. Speak a full sentence.",
            );
            handsFreeDiscardRef.current = false;
            setVoiceState("listening", "capture");
            scheduleHandsFreeRestart(100);
            return;
          }
        }
        const blob = new Blob(recordedChunksRef.current, { type: blobType });
        recordedChunksRef.current = [];
        const suffix = blobType === "audio/mp4" ? ".mp4" : ".webm";
        voiceTrace(
          "clip_ready",
          `bytes=${blob.size} handsFree=${handsFree} dictation=${dictationMode}`,
        );
        if (blob.size < 1000) {
          // Not silent any more: trace + status + immediate restart so the
          // hands-free loop is never parked by a micro-clip.
          voiceTrace("clip_too_small", `bytes=${blob.size}`);
          if (handsFree) {
            voiceTrace(
              "hf_clip_rejected",
              `reason=too_small bytes=${blob.size}`,
            );
          }
          publishVoiceStatus(
            "Microphone clip was too short — still listening.",
          );
          if (handsFree) {
            setVoiceState("listening", "capture");
            scheduleHandsFreeRestart(80);
            return;
          }
          setLastError({
            code: "heard_nothing",
            message: "Recording too short — hold the mic longer.",
            recoverable: true,
          });
          setTimeout(() => {
            useAssistantStore.getState().clearLastError();
          }, 3000);
          setVoiceState("off", "capture");
          return;
        }
        try {
          const form = new FormData();
          form.append("file", blob, `audio${suffix}`);
          const res = await fetch(`${sidecarUrl}/v1/transcribe`, {
            method: "POST",
            headers: { Authorization: `Bearer ${authToken}` },
            body: form,
          });
          if (!res.ok) throw new Error(`transcribe HTTP ${res.status}`);
          const data = await res.json();
          const text = typeof data.text === "string" ? data.text.trim() : "";
          voiceTrace(
            "stt_result",
            `chars=${text.length} error=${String(data.error ?? "none")}`,
          );
          const bargeIn = handsFree && handsFreeBargeInRef.current;
          if (text && isIgnorableTranscript(text)) {
            voiceTrace("stt_ignorable", `text="${text.slice(0, 40)}"`);
            if (handsFree) {
              voiceTrace("hf_clip_rejected", "reason=ignorable");
            }
            publishVoiceStatus("Ignored background noise — still listening.");
            handsFreeBargeInRef.current = false;
            setVoiceState(handsFree ? "listening" : "off", "capture");
            if (handsFree) scheduleHandsFreeRestart(120);
            return;
          }
          if (
            text &&
            isEchoOfReply(text, useAssistantStore.getState().lastSpokenReply)
          ) {
            // Self-talk guard: AEC leaves some of our own reply behind, so a
            // transcript that matches it is dropped as echo (not muted).
            voiceTrace(
              "echo_dropped",
              `chars=${text.length} replyChars=${
                useAssistantStore.getState().lastSpokenReply.length
              }`,
            );
            if (handsFree) {
              voiceTrace("hf_clip_rejected", "reason=echo");
            }
            publishVoiceStatus("Ignored my own reply — go ahead.");
            handsFreeBargeInRef.current = false;
            setVoiceState(handsFree ? "listening" : "off", "capture");
            if (handsFree) scheduleHandsFreeRestart(120);
            return;
          }
          if (text) {
            handsFreeBargeInRef.current = false;
            // Release the capture-owned "transcribing" state before submitting
            // so the new turn can immediately take the voice UI as "thinking".
            setVoiceState(handsFree ? "listening" : "off", "capture");
            submitTranscript(
              text,
              selectCaptureTarget({ handsFree, bargeIn, dictationMode }),
              { handsFree, bargeIn },
            );
            // If the send handler did not enter "thinking" (e.g. validation
            // or custom handler), keep the capture state truthful instead.
            if (useAssistantStore.getState().voiceState !== "thinking") {
              setVoiceState(handsFree ? "listening" : "off", "capture");
            }
            // Re-arm fast: the echo gate parks this again the moment the
            // reply starts, so a long delay only dropped back-to-back commands.
            if (handsFree) scheduleHandsFreeRestart(120);
          } else {
            voiceTrace("stt_empty", `error=${String(data.error ?? "none")}`);
            if (handsFree) {
              voiceTrace("hf_clip_rejected", "reason=empty_transcript");
            }
            const rawError = typeof data.error === "string" ? data.error : "";
            const friendly =
              rawError === "no_speech"
                ? "No speech detected. Try again or use typed input."
                : rawError ||
                  "No speech detected. Try again or use typed input.";
            publishVoiceStatus(friendly);
            handsFreeBargeInRef.current = false;
            setVoiceState(handsFree ? "listening" : "off", "capture");
            if (!handsFree) {
              setLastError({
                code: "heard_nothing",
                message: friendly,
                recoverable: true,
              });
              setTimeout(() => {
                useAssistantStore.getState().clearLastError();
              }, 3000);
            }
            if (handsFree) scheduleHandsFreeRestart(150);
          }
        } catch (err) {
          setLastError({
            code: "stt_failed",
            message: `Transcription failed: ${err}`,
            recoverable: true,
          });
          publishVoiceStatus("Transcription failed — still listening.");
          setVoiceState(handsFree ? "listening" : "off", "capture");
          if (handsFree) scheduleHandsFreeRestart(700);
        }
      };
      mr.start();
      voiceTrace("rec_start", `handsFree=${handsFree} state=${state}`);
      setIsRecording(true);
      if (isSpeakingRef.current) {
        // Full duplex: keep "speaking" until sustained speech proves a real
        // barge-in (the monitor then flips to "capturing").
        voiceTrace("capture_duplex", "clip running while TTS speaks");
      } else {
        setVoiceState("capturing", "capture");
      }
      if (handsFree) {
        handsFreeRecordingRef.current = true;
        handsFreeDiscardRef.current = false;
        handsFreeVadRef.current = initialHandsFreeVadState();
        handsFreeVadRanRef.current = false;
        try {
          // Simple RMS monitor: auto-stop after speech + ~1.2s silence,
          // discard after 10s of pure silence (keeps the loop alive), and
          // detect a real barge-in while JARVIS is speaking.
          // Some WebView2 builds only expose the webkit-prefixed constructor
          // and a suspended context reports all-zero samples.
          const AudioCtor =
            window.AudioContext ??
            (
              window as unknown as {
                webkitAudioContext?: typeof AudioContext;
              }
            ).webkitAudioContext;
          if (!AudioCtor) throw new Error("AudioContext unavailable");
          const ctx = new AudioCtor();
          handsFreeAudioCtxRef.current = ctx;
          if (ctx.state === "suspended") void ctx.resume();
          const source = ctx.createMediaStreamSource(stream);
          const analyser = ctx.createAnalyser();
          analyser.fftSize = 1024;
          source.connect(analyser);
          const data = new Uint8Array(analyser.fftSize);
          handsFreeMonitorRef.current = setInterval(() => {
            analyser.getByteTimeDomainData(data);
            let sum = 0;
            for (let i = 0; i < data.length; i += 1) {
              const v = (data[i] - 128) / 128;
              sum += v * v;
            }
            const rms = Math.sqrt(sum / data.length);
            const speakingNow =
              useAssistantStore.getState().voiceState === "speaking";
            if (speakingNow && rms > BARGE_IN_RMS) {
              // Sustained user-level energy over TTS: duck it, and hand the
              // floor over once it is clearly a barge-in.
              bargeInFramesRef.current += 1;
              duckSpeechOutput(true);
            } else if (speakingNow) {
              bargeInFramesRef.current = 0;
              duckSpeechOutput(false);
            }
            if (
              MIC_BARGE_IN_ENABLED &&
              speakingNow &&
              bargeInFramesRef.current >= BARGE_IN_FRAMES
            ) {
              voiceTrace("barge_in", `rms=${rms.toFixed(3)} monitor=clip`);
              stopSpeechOutput();
              duckSpeechOutput(false);
              const store = useAssistantStore.getState();
              store.setIsSpeaking(false);
              if (store.state === "speaking") store.setState("idle");
              isSpeakingRef.current = false;
              handsFreeBargeInRef.current = true;
              // This clip is the user's interruption: interrupt the stale
              // turn instead of queueing behind it.
              setVoiceState("capturing", "capture");
              bargeInFramesRef.current = 0;
            }
            // While TTS is live, only loud user speech counts; echo bleed is
            // ignored so a reply cannot keep a clip alive.
            const vadRms =
              speakingNow && (!MIC_BARGE_IN_ENABLED || rms <= BARGE_IN_RMS)
                ? 0
                : rms;
            const frame = handsFreeVadFrame(handsFreeVadRef.current, vadRms);
            handsFreeVadRef.current = frame.state;
            if (frame.action === "discard") {
              handsFreeDiscardRef.current = true;
              stopRecording();
            } else if (frame.action === "stop") {
              stopRecording();
            }
          }, 100);
          handsFreeVadRanRef.current = true;
          handsFreeBlindClipRef.current = 0;
        } catch {
          // Without a live analyser we cannot tell speech from room tone.
          // Recording anyway produced a blind 20s clip that STT rejected on
          // every cycle, so the app looked like it was listening while
          // capturing nothing. End this clip now and say so instead.
          voiceTrace(
            "hf_monitor_unavailable",
            "AudioContext/AnalyserNode failed",
          );
          handsFreeBlindClipRef.current += 1;
          handsFreeDiscardRef.current = true;
          if (handsFreeBlindClipRef.current >= 2) {
            publishVoiceStatus(
              "Microphone audio is not reaching the analyser — check the input device.",
            );
            setLastError({
              code: "mic_no_signal",
              message:
                "Hands-free cannot read the microphone signal. Choose another input device in Settings → Microphone, or use push-to-talk.",
              recoverable: true,
            });
          }
          // Deferred: stopRecording is declared after startRecording.
          window.setTimeout(() => stopRecording(), 0);
        }
      }
      if (recordingTimerRef.current) clearTimeout(recordingTimerRef.current);
      recordingTimerRef.current = setTimeout(
        () => {
          if (mediaRecorderRef.current?.state === "recording") {
            mediaRecorderRef.current.stop();
          }
        },
        handsFree ? 20000 : 15000,
      );
    } catch (err) {
      setMicPermissionGranted(false);
      setVoiceState("off", "capture");
      setLastError({
        code: "mic_access_failed",
        message: `Could not access microphone: ${err}`,
        recoverable: true,
      });
      publishVoiceStatus("Microphone unavailable — check the input device.");
      if (handsFree) scheduleHandsFreeRestart(1500);
    }
  };

  const handsFreeKick = () => {
    if (!continuousListeningRef.current || mutedRef.current) return;
    // Hands-free always uses the local sidecar path. Browser SpeechRecognition
    // needs internet, so it must never block (or replace) offline HF listening;
    // it stays available only for the explicit push-to-talk button.
    const action = handsFreeKickAction({
      recording: handsFreeRecordingRef.current,
      speaking: isSpeakingRef.current,
    });
    if (action === "retry") {
      voiceTrace(
        "hf_kick_blocked",
        `recording=${handsFreeRecordingRef.current}`,
      );
      scheduleHandsFreeRestart(250);
      return;
    }
    if (action === "barge_in_monitor") {
      // Recording over TTS only captured our own echo for the full 20s cap and
      // transcribed to no_speech. Listen for a sustained barge-in instead, then
      // record the user's actual interruption.
      voiceTrace("hf_kick", "while speaking -> barge-in monitor");
      startBargeInMonitor();
      scheduleHandsFreeRestart(350);
      return;
    }
    voiceTrace("hf_kick");
    void startRecording(true);
  };
  handsFreeStartRef.current = handsFreeKick;

  const stopRecording = () => {
    if (recordingTimerRef.current) {
      clearTimeout(recordingTimerRef.current);
      recordingTimerRef.current = null;
    }
    if (mediaRecorderRef.current?.state === "recording") {
      mediaRecorderRef.current.stop();
    }
  };

  // Hard timeouts: the voice state can never stick (arming > 5s,
  // capturing > 20s, transcribing > 60s, thinking > 90s). The reducer is pure
  // and unit-tested; this is the only place that acts on it.
  useEffect(() => {
    const watchdog = setInterval(() => {
      const store = useAssistantStore.getState();
      const now = Date.now();
      if (
        store.voiceStatus !== null &&
        now - store.voiceStatusAt > VOICE_STATUS_TTL_MS
      ) {
        store.setVoiceStatus(null);
      }
      if (store.voiceStateEnteredAt === 0) return;
      const action = voiceStateTimeout(
        store.voiceState,
        store.voiceStateEnteredAt,
        now,
      );
      if (action.kind === "none") return;
      voiceTrace("voicestate_timeout", action.reason);
      if (action.kind === "force_stop") {
        stopRecording();
        store.setVoiceStatus(
          "Recording hit the 20s limit — transcribing what was captured.",
        );
        store.setVoiceState(action.next, "capture");
        return;
      }
      if (action.kind === "error") {
        stopRecording();
        store.setLastError({
          code: action.code,
          message: action.message,
          recoverable: true,
        });
        store.setVoiceStatus(action.message);
        store.setVoiceState(action.next, "capture");
        return;
      }
      store.setVoiceStatus("Voice input timed out — ready when you are.");
      store.setVoiceState("off", "capture");
    }, 1000);
    return () => clearInterval(watchdog);
    // stopRecording only touches refs; the interval reads live store state.
  }, []);

  // Continuous (hands-free) listening mode.
  const continuousRecRef = useRef<SpeechRecognitionInstance | null>(null);
  const accumulatedRef = useRef<string>("");
  const silenceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const continuousRestartTimerRef = useRef<ReturnType<
    typeof setTimeout
  > | null>(null);
  const isSpeakingRef = useRef(false);
  const continuousStartRef = useRef<(() => void) | null>(null);
  const continuousRetryDelayRef = useRef(250);

  useEffect(() => {
    if (
      !BROWSER_STT_DRIVES_HANDS_FREE ||
      !continuousListening ||
      muted ||
      !browserSttEnabled
    ) {
      if (continuousRecRef.current) {
        try {
          continuousRecRef.current.stop?.();
        } catch {
          // ignore
        }
        continuousRecRef.current = null;
      }
      if (silenceTimerRef.current) {
        clearTimeout(silenceTimerRef.current);
        silenceTimerRef.current = null;
      }
      if (continuousRestartTimerRef.current) {
        clearTimeout(continuousRestartTimerRef.current);
        continuousRestartTimerRef.current = null;
      }
      setVoiceState("off", "capture");
      return;
    }

    const w = window as unknown as {
      SpeechRecognition?: new () => SpeechRecognitionInstance;
      webkitSpeechRecognition?: new () => SpeechRecognitionInstance;
    };
    const SR = w.SpeechRecognition ?? w.webkitSpeechRecognition;
    if (typeof SR !== "function") {
      setContinuousListening(false);
      setLastError({
        code: "stt_unsupported",
        message: "Continuous listening requires browser Speech Recognition.",
        recoverable: true,
      });
      return;
    }

    const startRec = () => {
      if (continuousRecRef.current) return;
      // Full duplex: opening the mic while JARVIS speaks is allowed; echo is
      // dropped by isEchoOfReply after transcription. Only the post-speech
      // settle cooldown is still respected.
      if (isEchoUnsafe() && !isSpeakingRef.current) {
        if (continuousRestartTimerRef.current) {
          clearTimeout(continuousRestartTimerRef.current);
        }
        continuousRestartTimerRef.current = setTimeout(startRec, 400);
        return;
      }
      try {
        setVoiceState("arming", "capture");
        const rec = new SR();
        continuousRecRef.current = rec;
        rec.lang = "en-US";
        rec.continuous = true;
        rec.interimResults = true;
        rec.maxAlternatives = 1;
        accumulatedRef.current = "";

        rec.onresult = (ev: SpeechRecognitionResultEvent) => {
          let finalChunk = "";
          let interim = "";
          const results = ev?.results;
          if (!results) return;
          for (let i = 0; i < results.length; i++) {
            const r = results[i];
            const t = r?.[0]?.transcript ?? "";
            if (r && (r as { isFinal?: boolean }).isFinal) {
              finalChunk += t + " ";
            } else {
              interim += t;
            }
          }
          if (finalChunk.trim()) {
            continuousRetryDelayRef.current = 250;
            accumulatedRef.current += finalChunk;
            // Reset silence timer: send after a short pause in finals.
            if (silenceTimerRef.current) clearTimeout(silenceTimerRef.current);
            silenceTimerRef.current = setTimeout(() => {
              const text = accumulatedRef.current.trim();
              accumulatedRef.current = "";
              if (!text) return;
              // Ignore phantom short transcripts (noise, single chars).
              if (isIgnorableTranscript(text)) {
                voiceTrace("stt_ignorable", `text="${text.slice(0, 40)}"`);
                voiceTrace(
                  "hf_clip_rejected",
                  "reason=ignorable source=browser",
                );
                publishVoiceStatus(
                  "Ignored background noise — still listening.",
                );
                return;
              }
              // Self-talk guard: drop our own reply instead of muting the mic.
              if (
                isEchoOfReply(
                  text,
                  useAssistantStore.getState().lastSpokenReply,
                )
              ) {
                voiceTrace(
                  "echo_dropped",
                  `chars=${text.length} source=browser`,
                );
                voiceTrace("hf_clip_rejected", "reason=echo source=browser");
                publishVoiceStatus("Ignored my own reply — go ahead.");
                return;
              }
              // Voice commands.
              const lower = text.toLowerCase();
              if (/\bmute\b/.test(lower) && !/\bunmute\b/.test(lower)) {
                setMuted(true);
                stopSpeechOutput();
                return;
              }
              if (/\bunmute\b/.test(lower)) {
                setMuted(false);
                return;
              }
              if (/disable listening|turn off listening/.test(lower)) {
                setContinuousListening(false);
                return;
              }
              if (/enable listening|turn on listening/.test(lower)) {
                setContinuousListening(true);
                return;
              }
              // Browser hands-free auto-submit always targets "send" and
              // queues behind the in-flight turn (HANDS_FREE_AUTO_SUBMIT_MODE).
              submitTranscript(text, "send", {
                handsFree: true,
                bargeIn: false,
              });
            }, 800);
          }
        };
        rec.onerror = (ev: { error?: string }) => {
          const kind = ev?.error ?? "unknown";
          if (kind === "no-speech" || kind === "aborted") return;
          if (kind === "network") {
            // Transient (internet blip): back off and retry instead of
            // permanently disabling hands-free.
            continuousRetryDelayRef.current = Math.min(
              continuousRetryDelayRef.current * 2,
              8000,
            );
            setLastError({
              code: "stt_network",
              message:
                "Browser voice recognition lost its connection. Retrying…",
              recoverable: true,
            });
            return;
          }
          setLastError({
            code: `stt_${kind}`,
            message: `Voice input failed (${kind}).`,
            recoverable: true,
          });
        };
        rec.onend = () => {
          continuousRecRef.current = null;
          // Auto-restart unless muted-off or disabled.
          if (continuousListeningRef.current && !mutedRef.current) {
            // Full duplex: a restart during TTS is allowed; only the
            // post-speech settle cooldown delays it.
            const delay =
              isEchoUnsafe() && !isSpeakingRef.current
                ? 500
                : continuousRetryDelayRef.current;
            if (continuousRestartTimerRef.current) {
              clearTimeout(continuousRestartTimerRef.current);
            }
            continuousRestartTimerRef.current = setTimeout(startRec, delay);
          }
        };
        // Open mic for level meter.
        try {
          navigator.mediaDevices
            ?.getUserMedia({
              audio: inputDeviceId
                ? { deviceId: { exact: inputDeviceId } }
                : true,
            })
            .then((s) => s.getTracks().forEach((t) => t.stop()))
            .catch(() => undefined);
        } catch {
          // ignore
        }
        rec.start();
        setVoiceState("listening", "capture");
      } catch {
        continuousRecRef.current = null;
        setVoiceState("off", "capture");
        // "already started" / transient failures: retry instead of dying.
        if (
          continuousListeningRef.current &&
          !mutedRef.current &&
          !continuousRestartTimerRef.current
        ) {
          continuousRestartTimerRef.current = setTimeout(startRec, 1000);
        }
      }
    };

    continuousStartRef.current = startRec;
    startRec();

    return () => {
      if (continuousRecRef.current) {
        try {
          continuousRecRef.current.stop?.();
        } catch {
          // ignore
        }
        continuousRecRef.current = null;
      }
      if (silenceTimerRef.current) {
        clearTimeout(silenceTimerRef.current);
        silenceTimerRef.current = null;
      }
      if (continuousRestartTimerRef.current) {
        clearTimeout(continuousRestartTimerRef.current);
        continuousRestartTimerRef.current = null;
      }
      setVoiceState("off", "capture");
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [continuousListening, muted, browserSttEnabled]);

  // Hands-free loop for the sidecar STT path (MediaRecorder → /v1/transcribe).
  // This is the only hands-free engine: it is local, so it works offline and
  // does not depend on the browser-recognition setting.
  useEffect(() => {
    if (!continuousListening || muted) {
      setVoiceState("off", "capture");
      return;
    }
    handsFreeStartRef.current?.();
    // Self-healing watchdog: state-transition effects can leave the mic
    // parked forever if a backend state never returns to idle. Re-kick only
    // when nothing is recording, so this cannot open a second MediaRecorder.
    // Full duplex means speaking does not block a kick.
    const watchdog = setInterval(() => {
      if (!continuousListeningRef.current || mutedRef.current) return;
      if (!sidecarUrlRef.current || !authTokenRef.current) return;
      if (
        !handsFreeRecordingRef.current &&
        mediaRecorderRef.current?.state !== "recording"
      ) {
        handsFreeStartRef.current?.();
      }
    }, 1500);
    return () => {
      clearInterval(watchdog);
      if (handsFreeRestartTimerRef.current) {
        clearTimeout(handsFreeRestartTimerRef.current);
        handsFreeRestartTimerRef.current = null;
      }
      if (handsFreeRecordingRef.current) {
        handsFreeDiscardRef.current = true;
        if (mediaRecorderRef.current?.state === "recording") {
          mediaRecorderRef.current.stop();
        }
      }
      cleanupHandsFreeMonitor();
      cleanupBargeIn();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [continuousListening, muted, browserSttEnabled]);

  // Pause/resume continuous listening around assistant speech.
  useEffect(() => {
    // Only block the mic for actual TTS output. During thinking/transcribing
    // the user must still be able to speak (barge-in / interrupt), otherwise
    // hands-free stays parked for the whole model inference (30-120s).
    isSpeakingRef.current = isSpeaking || state === "speaking";
    // Mirror the backend turn machine into the authoritative voice state.
    // The resolve rules keep capture states intact, so this never fights a
    // clip that is running in full duplex.
    if (isSpeakingRef.current) {
      setVoiceState("speaking", "speech");
    } else if (
      state === "thinking" ||
      state === "proposing_action" ||
      state === "executing"
    ) {
      setVoiceState("thinking", "speech");
    } else {
      setVoiceState("off", "speech");
    }
    if (!isSpeakingRef.current) cleanupBargeIn();
    // The browser STT loop runs continuously; the sidecar loop restarts per
    // clip, so it is kicked explicitly. Neither is stopped during TTS any
    // more (full duplex), only barge-in is armed as a fallback.
    if (
      isSpeakingRef.current ||
      state === "thinking" ||
      state === "proposing_action" ||
      state === "executing"
    ) {
      // The assistant turn now owns the feedback; drop stale listening
      // advisories immediately instead of waiting for the status TTL.
      lastVoiceStatusRef.current = null;
      useAssistantStore.getState().setVoiceStatus(null);
    }
    if (continuousListening && isSpeakingRef.current) {
      startBargeInMonitor();
    } else if (continuousListening) {
      scheduleHandsFreeRestart(200);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state, continuousListening, isSpeaking, browserSttEnabled]);

  useEffect(() => {
    if (!muted) return;
    lastVoiceStatusRef.current = null;
    useAssistantStore.getState().setVoiceStatus(null);
  }, [muted]);

  useEffect(() => {
    if (continuousListening) return;
    lastVoiceStatusRef.current = null;
    useAssistantStore.getState().setVoiceStatus(null);
  }, [continuousListening]);

  // Speak reply only if not muted.
  // (handled in handleSend's speak block — but handleSend is in App.
  //  We'll gate speaking via a global. For now, store.muted is read in App.)

  const liveVoiceFeedback = interimVoiceFeedback({
    voiceState,
    state,
    isSpeaking,
    muted,
  });
  const statusLine = voiceStatus ?? liveVoiceFeedback;

  const requestMicPermission = async () => {
    try {
      if (navigator.mediaDevices?.getUserMedia) {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: true,
        });
        stream.getTracks().forEach((t) => t.stop());
        setMicPermissionGranted(true);
        setMicEnabled(true);
      }
    } catch {
      setMicPermissionGranted(false);
    }
  };

  return (
    <div
      className={`hud-dock fixed bottom-0 left-0 right-0 z-20 flex h-24 items-center justify-between gap-3 border-t border-surface-panel bg-surface-graphite px-4`}
      aria-label="Interaction dock"
    >
      {/* Left: mic controls */}
      <div className="flex min-w-0 shrink-0 items-center gap-3">
        <MicButtonDock
          onPress={() => {
            if (browserSttEnabled) void startListening();
            else void startRecording();
          }}
          onRelease={() => {
            if (!browserSttEnabled) stopRecording();
          }}
          onClick={() => {
            if (muted) {
              setLastError({
                code: "muted",
                message: "Microphone is muted. Click Mute to unmute.",
                recoverable: true,
              });
              return;
            }
            if (!micPermissionGranted) void requestMicPermission();
            else if (isRecording) stopRecording();
            else if (browserSttEnabled) void startListening();
            else void startRecording();
          }}
          disabled={muted || isListeningSTT}
          listening={micButtonListening({
            isListeningSTT,
            isRecording,
            continuousListening,
            muted,
            micPermissionGranted,
            voiceState,
          })}
        />
        {statusLine ? (
          <span
            className="max-w-[16rem] truncate text-xs text-status-idle"
            role="status"
            aria-live="polite"
            title={statusLine}
          >
            {statusLine}
          </span>
        ) : null}
      </div>

      {/* Center: typed input + model indicator */}
      <div className="flex min-w-0 max-w-2xl flex-1 items-center gap-3">
        <div className="flex w-full min-w-0 gap-2">
          <input
            id="jarvis-chat-input"
            className="hud-command-input min-w-0 flex-1 rounded-lg border border-surface-panel bg-surface-deep px-3 py-2.5 text-sm text-light placeholder:text-surface-panel/60 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan"
            placeholder={
              sidecarConnected
                ? "Type a message…"
                : "Sidecar starting… you can type, sending waits for connection"
            }
            value={inputValue}
            onChange={(e) => onInputChange(e.target.value)}
            onKeyDown={handleInputKeyDown}
          />
          <Button
            variant="primary"
            className="hud-button shrink-0"
            onClick={() => {
              onSendMessage();
            }}
            disabled={!inputValue.trim()}
          >
            Send
          </Button>
        </div>
        <div className="hidden shrink-0 xl:block">
          <div className="hud-chip items-center gap-2 px-3 py-1.5 text-xs">
            <span className="text-status-idle">Model</span>
            <span className="hud-readout max-w-[12rem] truncate text-light">
              {selectedModel ?? "none"}
            </span>
          </div>
        </div>
      </div>

      {/* Right: stop + privacy + panel toggle */}
      <div className="flex shrink-0 items-center gap-2">
        <Button
          variant={continuousListening ? "primary" : "ghost"}
          size="sm"
          onClick={() => setContinuousListening(!continuousListening)}
          title={
            continuousListening
              ? "Stop hands-free listening"
              : browserSttEnabled
                ? "Start hands-free listening (browser STT)"
                : "Start hands-free listening (offline STT via sidecar)"
          }
        >
          {continuousListening ? "HF on" : "HF off"}
        </Button>
        <Button
          variant={muted ? "danger" : "ghost"}
          size="sm"
          onClick={() => setMuted(!muted)}
          title="Mute/unmute voice output"
        >
          {muted ? "Muted" : "Mute"}
        </Button>
        <span
          className={`text-xs font-medium ${
            isListening ? "text-accent-cyan" : "text-surface-panel"
          }`}
        >
          {(state ?? "idle")
            .replace(/_/g, " ")
            .replace(/\b\w/g, (c: string) => c.toUpperCase())}
        </span>
        <Button
          variant="danger"
          size="sm"
          onClick={() => {
            stopSpeechOutput();
          }}
          disabled={!isListening}
          title="Stop"
        >
          <span className="sr-only">Stop</span>
          <svg
            className="w-4 h-4"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth="2"
              d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z"
            />
          </svg>
        </Button>
        <Badge variant={micEnabled ? "ok" : "idle"}>
          {micEnabled ? "mic on" : "mic off"}
        </Badge>
        <Button
          variant="ghost"
          size="sm"
          onClick={() => setSidePanelOpen(!sidePanelOpen)}
          title="Context panel"
        >
          <span className="sr-only">Toggle context panel</span>
          <svg
            className="w-4 h-4"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth="2"
              d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z"
            />
          </svg>
        </Button>
      </div>
    </div>
  );
}

function MicButtonDock({
  onPress,
  onRelease,
  onClick,
  disabled,
  listening = false,
}: {
  onPress: () => void;
  onRelease: () => void;
  onClick: () => void;
  disabled: boolean;
  listening?: boolean;
}) {
  const { state, micPermissionGranted } = useAssistantStore();
  const isActive =
    listening ||
    state === "recording" ||
    state === "transcribing" ||
    state === "speaking";

  return (
    <button
      id="jarvis-mic-button"
      type="button"
      onMouseDown={(e) => {
        e.preventDefault();
        if (!disabled && micPermissionGranted) onPress();
      }}
      onMouseUp={(e) => {
        e.preventDefault();
        if (!disabled && micPermissionGranted) onRelease();
      }}
      onMouseLeave={(e) => {
        e.preventDefault();
        if (!disabled && micPermissionGranted) onRelease();
      }}
      onClick={onClick}
      onKeyDown={(e) => {
        if (e.key === " " || e.key === "Enter") {
          e.preventDefault();
          if (!disabled && micPermissionGranted) onPress();
        }
      }}
      onKeyUp={(e) => {
        if (e.key === " " || e.key === "Enter") {
          e.preventDefault();
          if (!disabled && micPermissionGranted) onRelease();
        }
      }}
      role="button"
      tabIndex={disabled ? -1 : 0}
      aria-pressed={isActive}
      aria-label="Push-to-talk"
      className={`hud-mic-button flex h-12 w-12 shrink-0 items-center justify-center rounded-full transition-all duration-200 ${
        isActive
          ? "bg-accent-cyan text-surface-deep shadow-[0_0_30px_rgb(var(--accent)/0.6)]"
          : "border border-surface-panel bg-surface-panel text-light"
      } ${disabled ? "pointer-events-none opacity-50" : ""}`}
    >
      <svg
        className="w-5 h-5"
        fill="none"
        stroke="currentColor"
        viewBox="0 0 24 24"
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeWidth={2}
          d="M15.536 8.464a5 5 0 010 7.072l2.828 2.829a1 1 0 01-1.414 1.414l-2.829-2.829a1 1 0 010-1.414l0 0L1.415 9.171a1 1 0 010-1.414l14.121-14.121A1 1 0 0115.536 8.464z"
        ></path>
      </svg>
    </button>
  );
}

export function RightPanel() {
  const { sidePanelOpen, state, latencyMetrics } = useAssistantStore();
  const { prefs, update } = useLayoutPrefs();
  const [dragging, setDragging] = useState(false);

  if (!sidePanelOpen) return null;

  const startDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragging(true);
    const startX = e.clientX;
    const startWidth = prefs.rightPanelWidth;
    const onMove = (ev: PointerEvent) => {
      const next = startWidth + (startX - ev.clientX);
      update({ rightPanelWidth: Math.min(520, Math.max(240, next)) });
    };
    const onUp = () => {
      setDragging(false);
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  };

  return (
    <aside
      className="hud-context-panel fixed right-0 top-0 bottom-0 z-20 flex flex-col border-l border-surface-panel"
      style={{
        width: prefs.rightPanelWidth,
        backgroundColor: `rgba(9, 15, 28, ${prefs.panelOpacity})`,
        backgroundImage:
          "linear-gradient(180deg, rgb(var(--accent) / 0.07), transparent 30%)",
        backdropFilter: prefs.panelOpacity < 0.95 ? "blur(12px)" : undefined,
      }}
      aria-label="Context panel"
    >
      {/* Resize handle */}
      <div
        onPointerDown={startDrag}
        className={`absolute left-0 top-0 bottom-0 w-1 cursor-col-resize hover:bg-accent-cyan/40 ${
          dragging ? "bg-accent-cyan/60" : ""
        }`}
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize context panel"
      />
      <div className="border-b border-surface-panel/70 p-4">
        <span className="hud-kicker">Side Layer</span>
        <div className="mt-1 flex items-center justify-between gap-2">
          <h2 className="font-display text-sm font-semibold tracking-wide text-light">
            Context
          </h2>
          <span className="hud-chip">
            <span
              className="hud-status-dot"
              data-tone={isListeningState(state) ? "live" : "idle"}
              aria-hidden="true"
            />
            {(state ?? "idle").replace(/_/g, " ")}
          </span>
        </div>
      </div>
      <div className="scrollbar-hud flex-1 space-y-4 overflow-y-auto p-4">
        <div className="space-y-2">
          <h3 className="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-[0.18em] text-status-idle">
            <Gauge className="h-3 w-3" aria-hidden="true" />
            Latency
          </h3>
          {latencyMetrics.length === 0 ? (
            <p className="text-xs text-status-idle">No metrics yet</p>
          ) : (
            latencyMetrics
              .slice(-5)
              .map((m: { name: string; duration_ms: number }, i: number) => (
                <div
                  key={i}
                  className="flex items-center justify-between gap-3 rounded border border-white/5 bg-surface-deep/50 px-2.5 py-1.5 text-xs"
                >
                  <span className="truncate text-status-idle">{m.name}</span>
                  <span className="hud-readout shrink-0 text-light">
                    {m.duration_ms.toFixed(0)} ms
                  </span>
                </div>
              ))
          )}
        </div>
        <div className="border-t border-surface-panel/70 pt-3">
          <h3 className="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-[0.18em] text-status-idle">
            <ShieldCheck className="h-3 w-3" aria-hidden="true" />
            Privacy
          </h3>
          <p className="mt-1.5 text-xs text-light">
            All processing local. No cloud.
          </p>
        </div>
      </div>
    </aside>
  );
}

export function HomeDashboard({
  onOpenGuide,
}: { onOpenGuide?: () => void } = {}) {
  const {
    state,
    ollamaHealthy,
    micEnabled,
    micPermissionGranted,
    audioLevelUser,
    audioLevelAi,
    reducedMotion,
    voiceState,
    messages,
    streamingText,
    selectedModel,
  } = useAssistantStore();
  const actMode = useActStore((s) => s.mode);
  const modeMeta = MODE_META[actMode] ?? MODE_META.dry_run;
  const handleOpenGuide = () => {
    if (onOpenGuide) onOpenGuide();
    else window.dispatchEvent(new Event("jarvis:open-onboarding"));
  };
  const focusComposer = () => {
    window.dispatchEvent(new Event("jarvis:focus-input"));
    document.getElementById("jarvis-chat-input")?.focus();
  };
  const triggerPushToTalk = () => {
    window.dispatchEvent(new Event("jarvis:push-to-talk"));
    document.getElementById("jarvis-mic-button")?.click();
  };

  const micReady = micPermissionGranted && micEnabled;
  const activeState = (state ?? "idle").replace(/_/g, " ");
  const recentMessages = messages.slice(-5);
  const visibleStreaming = stripAssistantToolBlocks(streamingText);
  const stateTone =
    state === "error"
      ? "error"
      : state === "booting" || state === "offline" || state === "degraded"
        ? "warn"
        : state === "idle"
          ? "ok"
          : "live";
  const voiceTone = voiceState === "off" ? "idle" : "live";
  const micTone = micReady ? "ok" : micPermissionGranted ? "warn" : "error";

  return (
    <div className="command-home space-y-4">
      <section
        className="hud-card command-hero"
        aria-labelledby="home-voice-title"
      >
        <div className="hud-pane-header">
          <div className="flex min-w-0 items-start gap-2.5">
            <span className="deck-icon-frame" aria-hidden="true">
              <Sparkles className="h-3.5 w-3.5" />
            </span>
            <div className="min-w-0">
              <p className="hud-kicker">Command Uplink</p>
              <h2 id="home-voice-title" className="hud-pane-title">
                Voice Interface
              </h2>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="hud-chip">
              <span
                className="hud-status-dot"
                data-tone={stateTone}
                aria-hidden="true"
              />
              {activeState}
            </span>
            <span className="hud-chip">
              <span
                className="hud-status-dot"
                data-tone={voiceTone}
                aria-hidden="true"
              />
              voice {voiceState}
            </span>
          </div>
        </div>

        <div className="command-hero-body">
          <div className="flex min-w-0 flex-col items-center justify-center gap-4 py-2">
            <div className={reducedMotion ? "" : "hud-orb-float"}>
              <VoiceOrb />
            </div>
            <div className="flex w-full flex-col items-center justify-center gap-5 sm:flex-row">
              <div className="flex flex-col items-center gap-1">
                <span className="text-[10px] uppercase tracking-[0.18em] text-status-idle">
                  You
                </span>
                <LiveVoiceWave
                  audioLevel={audioLevelUser}
                  reducedMotion={reducedMotion}
                />
              </div>
              <div className="flex flex-col items-center gap-1">
                <span className="text-[10px] uppercase tracking-[0.18em] text-status-idle">
                  JARVIS
                </span>
                <LiveVoiceWave
                  audioLevel={audioLevelAi}
                  reducedMotion={reducedMotion}
                />
              </div>
            </div>
          </div>

          <div className="min-w-0 space-y-3">
            <dl className="hud-data-grid">
              <div className="hud-data-cell">
                <dt className="hud-data-label">
                  <span
                    className="hud-status-dot"
                    data-tone={stateTone}
                    aria-hidden="true"
                  />
                  Assistant
                </dt>
                <dd className="hud-data-value truncate">{activeState}</dd>
              </div>
              <div className="hud-data-cell">
                <dt className="hud-data-label">
                  <span
                    className="hud-status-dot"
                    data-tone={ollamaHealthy ? "ok" : "error"}
                    aria-hidden="true"
                  />
                  Ollama
                </dt>
                <dd className="hud-data-value truncate">
                  {ollamaHealthy ? "Healthy" : "Unavailable"}
                </dd>
              </div>
              <div className="hud-data-cell">
                <dt className="hud-data-label">
                  <span
                    className="hud-status-dot"
                    data-tone={micTone}
                    aria-hidden="true"
                  />
                  Microphone
                </dt>
                <dd className="hud-data-value truncate">
                  {micReady
                    ? "Ready"
                    : micPermissionGranted
                      ? "Disabled"
                      : "Denied"}
                </dd>
              </div>
              <div className="hud-data-cell">
                <dt className="hud-data-label">
                  <span
                    className="hud-status-dot"
                    data-tone="live"
                    aria-hidden="true"
                  />
                  Act mode
                </dt>
                <dd className="hud-data-value truncate">{modeMeta.label}</dd>
              </div>
            </dl>
            <div className="command-model-strip">
              <span className="text-[10px] uppercase tracking-[0.18em] text-status-idle">
                Model
              </span>
              <span className="hud-readout min-w-0 truncate text-xs text-light">
                {selectedModel ?? "none"}
              </span>
            </div>
            <p className="text-xs leading-relaxed text-status-idle">
              {modeMeta.description}
            </p>
          </div>
        </div>
      </section>

      <section
        className="hud-card command-stream-panel"
        aria-labelledby="home-stream-title"
      >
        <div className="hud-pane-header">
          <div className="flex min-w-0 items-start gap-2.5">
            <span className="deck-icon-frame" aria-hidden="true">
              <MessageSquare className="h-3.5 w-3.5" />
            </span>
            <div className="min-w-0">
              <p className="hud-kicker">Live Feed</p>
              <h2 id="home-stream-title" className="hud-pane-title">
                Conversation Stream
              </h2>
            </div>
          </div>
          <span className="hud-chip hud-readout">
            {messages.length} msg{messages.length === 1 ? "" : "s"}
          </span>
        </div>
        <div
          className="command-stream-list scrollbar-hud"
          role="log"
          aria-live="polite"
          aria-label="Recent conversation"
        >
          {recentMessages.length === 0 && !visibleStreaming ? (
            <div className="hud-empty">
              <MessageSquare className="h-5 w-5" aria-hidden="true" />
              <p className="text-sm font-medium text-slate-300">
                No messages yet
              </p>
              <p className="mt-0.5 text-xs text-status-idle">
                Type below or use push-to-talk to start a command.
              </p>
            </div>
          ) : (
            <ol className="space-y-2">
              {recentMessages.map((message) => (
                <li
                  key={message.id}
                  className={`command-stream-row command-stream-row-${message.role}`}
                >
                  <span className="command-stream-role">{message.role}</span>
                  <p className="command-stream-text">{message.text}</p>
                </li>
              ))}
              {visibleStreaming ? (
                <li className="command-stream-row command-stream-row-assistant">
                  <span className="command-stream-role">assistant</span>
                  <p className="command-stream-text">
                    {visibleStreaming}
                    <span className="typing-cursor" aria-hidden="true" />
                  </p>
                </li>
              ) : null}
            </ol>
          )}
        </div>
      </section>

      <section className="hud-card" aria-labelledby="home-actions-title">
        <div className="hud-pane-header">
          <div className="flex min-w-0 items-start gap-2.5">
            <span className="deck-icon-frame" aria-hidden="true">
              <Mic className="h-3.5 w-3.5" />
            </span>
            <div className="min-w-0">
              <p className="hud-kicker">Command Input</p>
              <h2 id="home-actions-title" className="hud-pane-title">
                Quick Actions
              </h2>
            </div>
          </div>
          <span className="hud-chip">{modeMeta.label} mode</span>
        </div>
        <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap">
          <Button
            variant="primary"
            className="hud-button"
            onClick={focusComposer}
          >
            <MessageSquare className="mr-2 h-4 w-4" aria-hidden="true" />
            Typed chat
          </Button>
          <Button
            variant="ghost"
            className="hud-button"
            onClick={triggerPushToTalk}
          >
            <Mic className="mr-2 h-4 w-4" aria-hidden="true" />
            Push-to-talk
          </Button>
          <Button
            variant="ghost"
            className="hud-button"
            onClick={handleOpenGuide}
            title="Open the quick guide"
          >
            <BookOpen className="mr-2 h-4 w-4" aria-hidden="true" />
            Open guide
          </Button>
        </div>
      </section>

      <section
        className="hud-card command-examples"
        aria-labelledby="home-examples-title"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="home-examples-title" className="hud-pane-title">
            Example Commands
          </h2>
          <span className="hud-kicker">Hint</span>
        </div>
        <ul className="mt-3 grid gap-1.5 text-xs text-status-idle sm:grid-cols-2">
          <li className="command-example-chip">"What time is it?"</li>
          <li className="command-example-chip">"Open my documents folder"</li>
          <li className="command-example-chip">
            "Create a reminder to call mom at 6pm"
          </li>
          <li className="command-example-chip">
            "Search my knowledge base for project notes"
          </li>
        </ul>
      </section>
    </div>
  );
}

function LiveVoiceWave({
  audioLevel,
  reducedMotion,
}: {
  audioLevel: number;
  reducedMotion: boolean;
}) {
  const bars = 12;
  return (
    <div
      className="flex items-end justify-center gap-1 h-12"
      aria-label="Live voice level"
      role="meter"
      aria-valuenow={Math.round(audioLevel * 100)}
      aria-valuemin={0}
      aria-valuemax={100}
    >
      {Array.from({ length: bars }).map((_, i) => {
        const phase = (i / bars) * Math.PI * 2;
        const h = Math.max(
          4,
          Math.round(
            4 +
              audioLevel * 44 * (0.5 + 0.5 * Math.sin(phase + audioLevel * 4)),
          ),
        );
        return (
          <span
            key={i}
            className="wave-bar w-1.5 rounded-full bg-accent-cyan/80"
            style={{
              height: `${h}px`,
              animation: reducedMotion
                ? "none"
                : `jarvis-bar-bounce ${0.6 + (i % 3) * 0.15}s ease-in-out infinite`,
              animationDelay: `${i * 0.05}s`,
              opacity: 0.4 + audioLevel * 0.6,
            }}
          />
        );
      })}
    </div>
  );
}
