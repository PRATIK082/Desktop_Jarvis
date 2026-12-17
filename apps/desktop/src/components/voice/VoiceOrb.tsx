import { useEffect, useState } from "react";
import {
  useAssistantStore,
  voiceStateShowsListening,
} from "../../stores/assistant";
import { Badge } from "../common/Badge";
import { interimVoiceFeedback } from "./voiceFeedback";

interface VoiceOrbProps {
  className?: string;
}

export function VoiceOrb({ className = "" }: VoiceOrbProps) {
  const state = useAssistantStore((s) => s.state);
  const audioLevel = useAssistantStore((s) => s.audioLevel);
  const micEnabled = useAssistantStore((s) => s.micEnabled);
  const reducedMotion = useAssistantStore((s) => s.reducedMotion);
  const voiceState = useAssistantStore((s) => s.voiceState);
  const voiceStatus = useAssistantStore((s) => s.voiceStatus);

  // The orb reads the one authoritative voice state; the legacy turn machine
  // is only a fallback for paths that have not migrated to voiceState yet.
  const legacyState = voiceState === "off" ? state : null;
  const isListening =
    voiceStateShowsListening(voiceState) ||
    legacyState === "recording" ||
    legacyState === "wake_word_listening" ||
    legacyState === "transcribing";
  const isSpeaking = voiceState === "speaking" || legacyState === "speaking";
  // Follow the assistant turn machine too: in hands-free full duplex the
  // capture pipeline keeps voiceState in a listening/capturing state while
  // the model is working, and the user still needs immediate thinking feedback.
  const isThinking =
    voiceState === "thinking" ||
    state === "thinking" ||
    state === "proposing_action" ||
    state === "executing";
  const liveFeedback = interimVoiceFeedback({ voiceState, state });
  const isError = state === "error";
  const label = isError
    ? "error"
    : voiceState !== "off"
      ? voiceState
      : state === "proposing_action"
        ? "thinking"
        : state;

  // Elapsed-time counter while thinking, so the user sees progress even when
  // the model takes 30-120s to emit the first token.
  const [thinkingElapsed, setThinkingElapsed] = useState(0);
  useEffect(() => {
    if (!isThinking) {
      setThinkingElapsed(0);
      return;
    }
    const start = Date.now();
    const id = setInterval(() => {
      const next = Math.floor((Date.now() - start) / 1000);
      setThinkingElapsed((prev) => (prev === next ? prev : next));
    }, 500);
    return () => clearInterval(id);
  }, [isThinking]);

  // Base size scales with audio level when listening; scale + glow follow
  // the live level while speaking. Sizes go through inline style because
  // Tailwind cannot generate classes from runtime values.
  const baseSize = 160;
  const levelSize = isListening ? baseSize + audioLevel * 60 : baseSize;
  const scale = isSpeaking ? 1 + audioLevel * 0.12 : 1;
  const glow =
    isListening || isSpeaking
      ? `0 0 ${Math.round(24 + audioLevel * 32)}px rgb(var(--accent) / ${(
          0.25 +
          audioLevel * 0.45
        ).toFixed(2)})`
      : undefined;

  let animationClass = "";
  let borderColor = "border-surface-panel";
  let shadowColor = "shadow-[0_0_30px_rgba(148,163,184,0.15)]";

  if (isError) {
    animationClass = reducedMotion ? "" : "animate-pulse-slow";
    borderColor = "border-status-error/50";
    shadowColor = "shadow-[0_0_30px_rgba(248,113,113,0.2)]";
  } else if (isListening) {
    animationClass = reducedMotion ? "" : "animate-orb-listen";
    borderColor = "border-accent-cyan/60";
    shadowColor = "shadow-[0_0_40px_rgb(var(--accent)/0.35)]";
  } else if (isSpeaking) {
    animationClass = reducedMotion ? "" : "animate-orb-breath";
    borderColor = "border-accent-blue/60";
    shadowColor = "shadow-[0_0_40px_rgb(var(--accent-2)/0.35)]";
  } else if (isThinking) {
    animationClass = reducedMotion ? "" : "animate-pulse-slow";
    borderColor = "border-accent-blue/40";
    shadowColor = "shadow-[0_0_30px_rgb(var(--accent-2)/0.2)]";
  }

  return (
    <div className={`relative flex flex-col items-center gap-2 ${className}`}>
      <div
        className={`voice-orb ${animationClass} ${borderColor} ${shadowColor}`}
        style={{
          width: levelSize,
          height: levelSize,
          transform: `scale(${scale.toFixed(3)})`,
          boxShadow: glow,
        }}
        role="status"
        aria-label={`JARVIS voice orb, state: ${label}`}
        aria-live="polite"
        aria-busy={isThinking}
      >
        {/* Inner pulse ring */}
        <div
          className={`absolute inset-0 rounded-full border border-current ${isListening ? "animate-orb-listen opacity-60" : "opacity-30"}`}
        />
        {/* State indicator dot */}
        <div
          className={`absolute -right-1 -top-1 w-3 h-3 rounded-full ${
            isError
              ? "bg-status-error"
              : isListening
                ? "bg-status-ok animate-pulse"
                : "bg-surface-panel"
          }`}
        />
      </div>
      <div className="flex items-center gap-1 text-xs">
        <Badge
          variant={
            isError
              ? "error"
              : isListening || isSpeaking
                ? "ok"
                : voiceState === "off" && state === "idle"
                  ? "idle"
                  : "warn"
          }
        >
          {label
            .replace(/_/g, " ")
            .replace(/\b\w/g, (c: string) => c.toUpperCase())}
          {isThinking && thinkingElapsed > 0 ? ` · ${thinkingElapsed}s` : ""}
        </Badge>
      </div>
      {voiceStatus ? (
        <p
          className="max-w-[20rem] text-center text-xs text-status-idle"
          role="status"
          aria-live="polite"
        >
          {voiceStatus}
        </p>
      ) : !isThinking && liveFeedback ? (
        <p
          className="max-w-[20rem] text-center text-xs text-status-idle"
          role="status"
          aria-live="polite"
        >
          {liveFeedback}
        </p>
      ) : null}
      {isThinking && (
        <p className="text-xs text-status-idle">Generating reply…</p>
      )}
      {!micEnabled && (
        <p className="text-xs text-status-idle">Microphone disabled</p>
      )}
    </div>
  );
}
