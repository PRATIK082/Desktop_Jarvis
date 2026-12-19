import { useEffect, useState, type CSSProperties } from "react";
import {
  AlertTriangle,
  BrainCircuit,
  Check,
  Eraser,
  Loader2,
  Mic,
  PenTool,
  ShieldAlert,
  Sparkles,
  Square,
  type LucideIcon,
} from "lucide-react";
import { useActStore } from "../../stores/act";
import {
  useAssistantStore,
  stripAssistantToolBlocks,
} from "../../stores/assistant";
import { MODE_META } from "./format";

type CompanionState =
  | "idle"
  | "listening"
  | "thinking"
  | "working"
  | "confirming"
  | "guide"
  | "error"
  | "done";

const STATE_ICONS: Record<CompanionState, LucideIcon> = {
  idle: Sparkles,
  listening: Mic,
  thinking: BrainCircuit,
  working: Loader2,
  confirming: ShieldAlert,
  guide: PenTool,
  error: AlertTriangle,
  done: Check,
};

const STATE_COLORS: Record<CompanionState, string> = {
  idle: "rgb(var(--accent))",
  listening: "rgb(var(--accent))",
  thinking: "rgb(var(--accent-2))",
  working: "rgb(var(--accent))",
  confirming: "#fbbf24",
  guide: "#34d399",
  error: "#f87171",
  done: "#4ade80",
};

function snippet(text: string, max = 92): string {
  const clean = text.replace(/\s+/g, " ").trim();
  if (clean.length <= max) return clean;
  return `${clean.slice(0, max - 1)}…`;
}

const pillButtonClass =
  "glass-pill pointer-events-auto grid h-9 w-9 place-items-center text-slate-200 transition-colors hover:text-white";

export interface CompanionOverlayProps {
  className?: string;
}

/**
 * Floating bottom-right companion orb. Summarises voice, assistant and action
 * state in one glanceable presence; only the orb and its controls capture
 * pointer events so the rest of the desktop UI stays usable.
 */
export function CompanionOverlay({ className = "" }: CompanionOverlayProps) {
  const voiceState = useAssistantStore((state) => state.voiceState);
  const assistantState = useAssistantStore((state) => state.state);
  const isSpeaking = useAssistantStore((state) => state.isSpeaking);
  const streamingText = useAssistantStore((state) => state.streamingText);
  const visibleStreaming = stripAssistantToolBlocks(streamingText);
  const setIsSpeaking = useAssistantStore((state) => state.setIsSpeaking);

  const mode = useActStore((state) => state.mode);
  const loading = useActStore((state) => state.loading);
  const pending = useActStore((state) => state.pending);
  const outcomes = useActStore((state) => state.outcomes);
  const annotations = useActStore((state) => state.annotations);
  const tasks = useActStore((state) => state.tasks);
  const lastResult = useActStore((state) => state.lastResult);
  const actError = useActStore((state) => state.error);
  const clearAnnotations = useActStore((state) => state.clearAnnotations);

  const [expanded, setExpanded] = useState(false);
  const [recentDone, setRecentDone] = useState(false);

  useEffect(() => {
    const resultOutcomes = lastResult?.outcomes ?? [];
    if (
      !lastResult ||
      !lastResult.ok ||
      lastResult.pending ||
      resultOutcomes.length === 0 ||
      resultOutcomes.some(
        (outcome) => outcome.status === "awaiting_confirmation",
      )
    ) {
      setRecentDone(false);
      return;
    }
    setRecentDone(true);
    const id = window.setTimeout(() => setRecentDone(false), 2600);
    return () => window.clearTimeout(id);
  }, [lastResult]);

  const voiceListening =
    voiceState === "arming" ||
    voiceState === "listening" ||
    voiceState === "capturing";
  const voiceThinking =
    voiceState === "transcribing" ||
    voiceState === "thinking" ||
    voiceState === "speaking" ||
    isSpeaking ||
    visibleStreaming.trim().length > 0 ||
    assistantState === "thinking" ||
    assistantState === "speaking" ||
    assistantState === "transcribing";
  const working = loading || assistantState === "executing";
  const resultFailed = Boolean(
    lastResult && !lastResult.ok && !lastResult.pending && !loading,
  );
  const hasError =
    assistantState === "error" ||
    resultFailed ||
    (Boolean(actError) && !loading && !pending);

  let state: CompanionState;
  if (pending) state = "confirming";
  else if (working) state = "working";
  else if (hasError) state = "error";
  else if (voiceListening) state = "listening";
  else if (recentDone) state = "done";
  else if (voiceThinking) state = "thinking";
  else if (mode === "guide") state = "guide";
  else state = "idle";

  const speakingNow = isSpeaking || voiceState === "speaking";
  const stateLabel: Record<CompanionState, string> = {
    idle: "Idle",
    listening: voiceState === "arming" ? "Arming" : "Listening",
    thinking: speakingNow ? "Speaking" : "Thinking",
    working: "Working",
    confirming: "Confirm",
    guide: "Guide",
    error: "Error",
    done: "Done",
  };

  const latestOutcome =
    outcomes.length > 0 ? outcomes[outcomes.length - 1] : null;
  const failedOutcome = [...outcomes]
    .reverse()
    .find(
      (outcome) =>
        outcome.status === "failed" ||
        outcome.status === "blocked" ||
        outcome.status === "skipped",
    );

  let detail: string | null = null;
  if (state === "confirming" && pending) {
    detail = snippet(pending.command_raw || "Waiting for confirmation");
  } else if (state === "working") {
    detail = latestOutcome
      ? snippet(
          `${latestOutcome.raw || latestOutcome.verb}${
            latestOutcome.message ? ` — ${latestOutcome.message}` : ""
          }`,
        )
      : "Running action script…";
  } else if (state === "error") {
    detail = snippet(
      actError ||
        failedOutcome?.message ||
        (latestOutcome
          ? latestOutcome.message || latestOutcome.raw || latestOutcome.verb
          : "") ||
        "Action failed",
    );
  } else if (state === "listening") {
    detail = voiceState === "arming" ? "Opening microphone…" : "Listening…";
  } else if (state === "done") {
    detail = snippet(
      lastResult?.done ||
        latestOutcome?.message ||
        "Script completed successfully",
    );
  } else if (state === "thinking") {
    detail = snippet(
      visibleStreaming.trim()
        ? visibleStreaming
        : speakingNow
          ? "Speaking…"
          : "Thinking…",
    );
  } else if (state === "guide") {
    detail =
      annotations.length > 0
        ? `${annotations.length} annotation${
            annotations.length === 1 ? "" : "s"
          } on screen`
        : "Annotations only — nothing executes";
  }

  const meta = MODE_META[mode] ?? MODE_META.dry_run;
  const Icon = STATE_ICONS[state];
  const stateColor = STATE_COLORS[state];
  const openTasks = tasks.filter((task) => task.status !== "done").length;
  const activeTask = tasks.find((task) => task.active);

  const handleStopSpeaking = () => {
    try {
      if (typeof window !== "undefined" && "speechSynthesis" in window) {
        window.speechSynthesis.cancel();
      }
    } catch {
      // Speech synthesis may be unavailable in embedded contexts.
    }
    try {
      // Mirror the dock stop button: settle the speech state immediately so
      // the echo gate reopens even if WebView2 leaves speaking stuck true.
      useAssistantStore.getState().setSpeechSettledAt(Date.now());
      if (typeof window !== "undefined") {
        window.dispatchEvent(new CustomEvent("jarvis:speech-stopped"));
      }
    } catch {
      // Event dispatch can fail in non-DOM test environments.
    }
    setIsSpeaking(false);
  };

  return (
    <div
      className={`companion-root ${className}`}
      data-state={state}
      style={{ "--companion-state": stateColor } as CSSProperties}
    >
      <div className="flex flex-col items-end gap-2">
        <div
          className="glass-panel-soft pointer-events-none max-w-[17rem] rounded-2xl px-3 py-2 text-right"
          aria-hidden={false}
        >
          <div className="flex items-center justify-end gap-1.5">
            <span
              className="inline-block h-1.5 w-1.5 rounded-full"
              style={{ backgroundColor: meta.color }}
              aria-hidden="true"
            />
            <span
              role="status"
              aria-live="polite"
              aria-atomic="true"
              className={`companion-label ${
                state === "thinking" ? "companion-shimmer-text" : ""
              }`}
            >
              {stateLabel[state]}
            </span>
          </div>
          {detail ? (
            <p
              className="mt-0.5 line-clamp-2 break-words text-[11px] leading-snug text-slate-300"
              title={detail}
            >
              {detail}
            </p>
          ) : null}
          {expanded ? (
            <div className="mt-2 space-y-0.5 border-t border-white/10 pt-1.5 text-left text-[11px] leading-snug text-slate-400">
              <p className="text-slate-300">{meta.label} mode</p>
              <p>
                {outcomes.length} step{outcomes.length === 1 ? "" : "s"} ·{" "}
                {annotations.length} annotation
                {annotations.length === 1 ? "" : "s"}
              </p>
              {tasks.length > 0 ? (
                <p>
                  {activeTask
                    ? `Active task: ${snippet(activeTask.title, 40)}`
                    : `${openTasks} open task${openTasks === 1 ? "" : "s"}`}
                </p>
              ) : null}
              {lastResult?.done ? (
                <p className="text-slate-300">{snippet(lastResult.done, 80)}</p>
              ) : null}
              {actError ? (
                <p className="break-words text-rose-300">
                  {snippet(actError, 80)}
                </p>
              ) : null}
            </div>
          ) : null}
        </div>

        <div className="flex items-center gap-2">
          {speakingNow ? (
            <button
              type="button"
              className={pillButtonClass}
              onClick={handleStopSpeaking}
              title="Stop speaking"
              aria-label="Stop speaking"
            >
              <Square className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          ) : null}
          {annotations.length > 0 ? (
            <button
              type="button"
              className={pillButtonClass}
              onClick={() => clearAnnotations()}
              title="Clear screen annotations"
              aria-label="Clear screen annotations"
            >
              <Eraser className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          ) : null}
          <button
            type="button"
            className="companion-orb pointer-events-auto h-14 w-14 p-0 text-inherit"
            data-state={state}
            onClick={() => setExpanded((value) => !value)}
            aria-expanded={expanded}
            aria-label={`JARVIS companion — ${stateLabel[state]}${
              detail ? `: ${detail}` : ""
            }`}
            title={`${stateLabel[state]} · ${meta.label} mode`}
          >
            {state === "listening" ? (
              <>
                <span className="companion-ring" aria-hidden="true" />
                <span className="companion-ring" aria-hidden="true" />
              </>
            ) : null}
            {state === "working" ? (
              <>
                <span className="companion-trail" aria-hidden="true" />
                <span className="companion-pulse" aria-hidden="true" />
              </>
            ) : null}
            {state === "confirming" ? (
              <span className="companion-confirm-pulse" aria-hidden="true" />
            ) : null}
            <span
              className="companion-core h-11 w-11"
              style={{ color: stateColor }}
            >
              <Icon
                className={`h-5 w-5 ${state === "working" ? "animate-spin" : ""}`}
                aria-hidden="true"
              />
            </span>
          </button>
        </div>
      </div>
    </div>
  );
}
