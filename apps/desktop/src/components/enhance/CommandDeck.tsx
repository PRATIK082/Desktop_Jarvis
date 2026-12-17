import { useState, type ReactNode } from "react";
import {
  Activity,
  AlertTriangle,
  BrainCircuit,
  Eraser,
  Gauge,
  Highlighter,
  ListChecks,
  Loader2,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Stethoscope,
  Timer,
  type LucideIcon,
} from "lucide-react";
import type { ClockEntry } from "../../../../../packages/contracts/src/index.ts";
import { useActStore } from "../../stores/act";
import {
  useAssistantStore,
  stripAssistantToolBlocks,
} from "../../stores/assistant";
import { TaskSteps } from "./TaskSteps";
import { ModeSwitcher } from "./ModeSwitcher";
import { MODE_META, formatDuration } from "./format";

type Tone = "ok" | "warn" | "error" | "idle" | "live";

type CompanionState =
  | "idle"
  | "listening"
  | "thinking"
  | "working"
  | "confirming"
  | "guide"
  | "error"
  | "done";

const COMPANION_COLORS: Record<CompanionState, string> = {
  idle: "rgb(var(--accent))",
  listening: "rgb(var(--accent))",
  thinking: "rgb(var(--accent-2))",
  working: "rgb(var(--accent))",
  confirming: "#fbbf24",
  guide: "#34d399",
  error: "#f87171",
  done: "#4ade80",
};

const COMPANION_LABELS: Record<CompanionState, string> = {
  idle: "Standby",
  listening: "Listening",
  thinking: "Thinking",
  working: "Working",
  confirming: "Confirm",
  guide: "Guide",
  error: "Error",
  done: "Done",
};

type ClockKey =
  | "observation_ms"
  | "transport_ms"
  | "inference_ms"
  | "dispatch_ms"
  | "app_response_ms"
  | "feedback_ms";

const CLOCK_SEGMENTS: Array<{
  key: ClockKey;
  label: string;
  color: string;
  textClass: string;
}> = [
  {
    key: "observation_ms",
    label: "Obs",
    color: "#38bdf8",
    textClass: "text-sky-300",
  },
  {
    key: "transport_ms",
    label: "Trans",
    color: "#a78bfa",
    textClass: "text-violet-300",
  },
  {
    key: "inference_ms",
    label: "Infer",
    color: "rgb(var(--accent))",
    textClass: "text-accent-cyan",
  },
  {
    key: "dispatch_ms",
    label: "Disp",
    color: "#34d399",
    textClass: "text-emerald-300",
  },
  {
    key: "app_response_ms",
    label: "App",
    color: "#fbbf24",
    textClass: "text-amber-300",
  },
  {
    key: "feedback_ms",
    label: "Feed",
    color: "#fb7185",
    textClass: "text-rose-300",
  },
];

function humanize(value: string | null | undefined, fallback = "Unknown") {
  if (!value) return fallback;
  return value
    .replace(/_/g, " ")
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

function snippet(text: string, max = 96): string {
  const clean = text.replace(/\s+/g, " ").trim();
  if (clean.length <= max) return clean;
  return `${clean.slice(0, max - 1)}…`;
}

function clockNumber(entry: ClockEntry, key: ClockKey): number {
  const value = Number(entry[key]);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function clockTotal(entry: ClockEntry): number {
  const sum = CLOCK_SEGMENTS.reduce(
    (acc, segment) => acc + clockNumber(entry, segment.key),
    0,
  );
  const total = Number(entry.total_ms);
  return Number.isFinite(total) && total > sum ? total : sum;
}

function formatStamp(value: string | undefined): string {
  if (!value) return "no timestamp";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function DataCell({
  label,
  value,
  tone = "idle",
}: {
  label: string;
  value: string;
  tone?: Tone;
}) {
  return (
    <div className="hud-data-cell">
      <dt className="hud-data-label">
        <span className="hud-status-dot" data-tone={tone} aria-hidden="true" />
        <span className="truncate">{label}</span>
      </dt>
      <dd className="hud-data-value truncate" title={value}>
        {value}
      </dd>
    </div>
  );
}

function LevelMeter({
  label,
  value,
  tone,
}: {
  label: string;
  value: number;
  tone: "accent" | "secondary";
}) {
  const pct = Math.round(Math.min(1, Math.max(0, value)) * 100);
  return (
    <div className="deck-level">
      <div className="flex items-center justify-between gap-2 text-[10px] uppercase tracking-wider text-status-idle">
        <span>{label}</span>
        <span className="hud-readout text-light/80">{pct}%</span>
      </div>
      <div
        className="deck-level-track"
        role="meter"
        aria-label={`${label} audio level`}
        aria-valuenow={pct}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <span
          className={`deck-level-fill deck-level-fill-${tone}`}
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  );
}

function DeckHeader({
  icon: Icon,
  kicker,
  title,
  titleId,
  action,
}: {
  icon: LucideIcon;
  kicker: string;
  title: string;
  titleId: string;
  action?: ReactNode;
}) {
  return (
    <div className="hud-pane-header">
      <div className="flex min-w-0 items-start gap-2.5">
        <span className="deck-icon-frame" aria-hidden="true">
          <Icon className="h-3.5 w-3.5" />
        </span>
        <div className="min-w-0">
          <p className="hud-kicker">{kicker}</p>
          <h2 id={titleId} className="hud-pane-title">
            {title}
          </h2>
        </div>
      </div>
      {action ? <div className="shrink-0">{action}</div> : null}
    </div>
  );
}

/**
 * Persistent right-hand command deck. Every value is derived from the live
 * assistant and desktop-action stores so the rail never invents telemetry.
 */
export function CommandRail({ className = "" }: { className?: string }) {
  const assistant = useAssistantStore();
  const act = useActStore();
  const [busyAction, setBusyAction] = useState<"clocks" | "doctor" | null>(
    null,
  );

  const {
    sidecarConnected,
    state,
    ollamaHealthy,
    selectedModel,
    engineActive,
    audioStatus,
    micEnabled,
    micPermissionGranted,
    voiceState,
    isSpeaking,
    streamingText,
    audioLevelUser,
    audioLevelAi,
    latencyMetrics,
    setActiveScreen,
  } = assistant;
  const visibleStreaming = stripAssistantToolBlocks(streamingText);
  const {
    mode,
    pending,
    annotations,
    outcomes,
    tasks,
    lastResult,
    loading: actLoading,
    error: actError,
    doctor,
    clocks,
    baseUrl,
    refreshClocks,
    refreshDoctor,
    clearAnnotations,
  } = act;

  const modeMeta = MODE_META[mode] ?? MODE_META.dry_run;
  const modeColor = modeMeta.color;
  const micReady = micPermissionGranted && micEnabled;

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
  const resultFailed = Boolean(
    lastResult && !lastResult.ok && !lastResult.pending && !actLoading,
  );
  const hasActError =
    state === "error" ||
    resultFailed ||
    (Boolean(actError) && !actLoading && !pending);

  let companionState: CompanionState;
  if (pending) companionState = "confirming";
  else if (actLoading || state === "executing") companionState = "working";
  else if (hasActError) companionState = "error";
  else if (
    voiceState === "arming" ||
    voiceState === "listening" ||
    voiceState === "capturing"
  )
    companionState = "listening";
  else if (
    voiceState === "transcribing" ||
    voiceState === "thinking" ||
    voiceState === "speaking" ||
    isSpeaking ||
    visibleStreaming.trim().length > 0 ||
    state === "thinking" ||
    state === "speaking" ||
    state === "transcribing"
  )
    companionState = "thinking";
  else if (
    lastResult?.ok &&
    lastResult.done &&
    outcomes.length > 0 &&
    !actLoading
  )
    companionState = "done";
  else if (mode === "guide") companionState = "guide";
  else companionState = "idle";

  let companionDetail: string | null = null;
  if (companionState === "confirming" && pending) {
    companionDetail = snippet(
      pending.command_raw || pending.reason || "Waiting for confirmation",
    );
  } else if (companionState === "working") {
    companionDetail = latestOutcome
      ? snippet(
          `${latestOutcome.raw || latestOutcome.verb}${
            latestOutcome.message ? ` — ${latestOutcome.message}` : ""
          }`,
        )
      : "Running action script…";
  } else if (companionState === "error") {
    companionDetail = snippet(
      actError ||
        failedOutcome?.message ||
        (latestOutcome
          ? latestOutcome.message || latestOutcome.raw || latestOutcome.verb
          : "") ||
        "Action failed",
    );
  } else if (companionState === "listening") {
    companionDetail =
      voiceState === "arming" ? "Opening microphone…" : "Listening…";
  } else if (companionState === "thinking") {
    companionDetail = snippet(
      visibleStreaming.trim()
        ? visibleStreaming
        : isSpeaking || voiceState === "speaking"
          ? "Speaking…"
          : "Thinking…",
    );
  } else if (companionState === "done") {
    companionDetail = snippet(
      lastResult?.done ||
        latestOutcome?.message ||
        "Latest action script completed",
    );
  } else if (companionState === "guide") {
    companionDetail =
      annotations.length > 0
        ? `${annotations.length} annotation${
            annotations.length === 1 ? "" : "s"
          } on screen`
        : "Annotations only — nothing executes";
  }

  const sortedClocks = [...clocks].sort((a, b) => {
    const ta = Date.parse(a.timestamp);
    const tb = Date.parse(b.timestamp);
    return (Number.isNaN(tb) ? 0 : tb) - (Number.isNaN(ta) ? 0 : ta);
  });
  const latestClock = sortedClocks[0] ?? null;
  const latestTotal = latestClock ? clockTotal(latestClock) : 0;
  const latestLatency =
    latencyMetrics.length > 0
      ? latencyMetrics[latencyMetrics.length - 1]
      : null;

  const doctorChecks = doctor?.checks ?? [];
  const doctorOk = doctorChecks.filter((check) => check.status === "ok").length;
  const doctorWarn = doctorChecks.filter(
    (check) => check.status === "warn",
  ).length;
  const doctorFail = doctorChecks.filter(
    (check) => check.status === "fail",
  ).length;
  const doctorHealthy =
    doctor?.healthy ?? (doctorChecks.length > 0 && doctorFail === 0);
  const doctorTone: Tone = doctor
    ? doctorHealthy
      ? doctorWarn > 0
        ? "warn"
        : "ok"
      : "error"
    : "idle";

  const handleRefreshClocks = async () => {
    if (!baseUrl || busyAction) return;
    setBusyAction("clocks");
    try {
      await refreshClocks();
    } finally {
      setBusyAction(null);
    }
  };

  const handleRunDoctor = async () => {
    if (!baseUrl || busyAction) return;
    setBusyAction("doctor");
    try {
      await refreshDoctor();
    } finally {
      setBusyAction(null);
    }
  };

  const stateTone: Tone =
    state === "error"
      ? "error"
      : state === "booting" || state === "offline" || state === "degraded"
        ? "warn"
        : state === "idle"
          ? "ok"
          : "live";

  return (
    <div className={`command-deck ${className}`}>
      <div className="command-deck-top">
        <div className="flex items-center gap-2">
          <span className="hud-kicker">Command Deck</span>
        </div>
        <span className="command-deck-link">
          <span
            className="hud-status-dot"
            data-tone={sidecarConnected ? "live" : "error"}
            aria-hidden="true"
          />
          <span className="hud-readout">
            {sidecarConnected ? "LINK ACTIVE" : "NO LINK"}
          </span>
        </span>
      </div>

      <section
        className="hud-card hud-deck-card"
        aria-labelledby="deck-status-title"
      >
        <DeckHeader
          icon={Activity}
          kicker="Telemetry"
          title="System Status"
          titleId="deck-status-title"
        />
        <dl className="hud-data-grid">
          <DataCell
            label="Sidecar"
            value={sidecarConnected ? "Linked" : "Offline"}
            tone={sidecarConnected ? "ok" : "error"}
          />
          <DataCell
            label="Assistant"
            value={humanize(state)}
            tone={stateTone}
          />
          <DataCell
            label="Ollama"
            value={ollamaHealthy ? "Healthy" : "Down"}
            tone={ollamaHealthy ? "ok" : "error"}
          />
          <DataCell
            label="Model"
            value={selectedModel ?? "None"}
            tone={selectedModel ? "live" : "warn"}
          />
          <DataCell
            label="Voice"
            value={humanize(voiceState)}
            tone={voiceState === "off" ? "idle" : "live"}
          />
          <DataCell
            label="Mic"
            value={
              micReady ? "Ready" : micPermissionGranted ? "Disabled" : "Denied"
            }
            tone={micReady ? "ok" : micPermissionGranted ? "warn" : "error"}
          />
        </dl>

        <div className="deck-mini-readouts">
          <span>
            Engine{" "}
            <strong className="hud-readout">{engineActive ?? "unknown"}</strong>
          </span>
          <span>
            STT{" "}
            <strong className="hud-readout">
              {audioStatus
                ? audioStatus.stt_installed
                  ? audioStatus.stt_provider
                  : "not installed"
                : "pending"}
            </strong>
          </span>
          <span>
            TTS{" "}
            <strong className="hud-readout">
              {audioStatus
                ? audioStatus.tts_installed
                  ? audioStatus.tts_provider
                  : "not installed"
                : "pending"}
            </strong>
          </span>
        </div>

        <div className="deck-levels" aria-label="Live audio levels">
          <LevelMeter label="You" value={audioLevelUser} tone="accent" />
          <LevelMeter label="AI" value={audioLevelAi} tone="secondary" />
        </div>
      </section>

      <section
        className="hud-card hud-deck-card"
        aria-labelledby="deck-mode-title"
      >
        <DeckHeader
          icon={Gauge}
          kicker="Desktop Action"
          title="Act Mode"
          titleId="deck-mode-title"
        />
        <ModeSwitcher compact className="deck-mode-switcher" />
        <p className="deck-mode-description">
          <span
            className="inline-block h-1.5 w-1.5 shrink-0 rounded-full"
            style={{ backgroundColor: modeColor }}
            aria-hidden="true"
          />
          <span>
            <strong className="text-light">{modeMeta.label}</strong> ·{" "}
            {modeMeta.description}
          </span>
        </p>
        {pending ? (
          <div className="deck-alert deck-alert-warn" role="status">
            <ShieldAlert className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span className="min-w-0">
              <span className="block text-[10px] font-semibold uppercase tracking-wider">
                Awaiting confirmation
              </span>
              <span className="block truncate text-[11px] text-amber-100/80">
                {pending.command_raw || pending.reason}
              </span>
            </span>
          </div>
        ) : null}
        {actLoading ? (
          <p className="deck-inline-status">
            <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
            Action script running…
          </p>
        ) : null}
      </section>

      <section
        className="hud-card hud-deck-card"
        aria-labelledby="deck-companion-title"
        data-state={companionState}
      >
        <DeckHeader
          icon={Sparkles}
          kicker="Presence"
          title="Companion Status"
          titleId="deck-companion-title"
        />
        <div className="deck-companion">
          <span
            className="deck-companion-dot"
            style={{ backgroundColor: COMPANION_COLORS[companionState] }}
            aria-hidden="true"
          />
          <div className="min-w-0 flex-1">
            <p
              className={`companion-label ${
                companionState === "thinking" ? "companion-shimmer-text" : ""
              }`}
              role="status"
              aria-live="polite"
            >
              {COMPANION_LABELS[companionState]}
            </p>
            <p
              className="mt-0.5 line-clamp-2 break-words text-[11px] leading-snug text-slate-300"
              title={companionDetail ?? undefined}
            >
              {companionDetail ?? "Awaiting next command."}
            </p>
          </div>
        </div>
        <dl className="deck-stat-row">
          <div>
            <dt>Steps</dt>
            <dd className="hud-readout">{outcomes.length}</dd>
          </div>
          <div>
            <dt>Annotations</dt>
            <dd className="hud-readout">{annotations.length}</dd>
          </div>
          <div>
            <dt>Tasks</dt>
            <dd className="hud-readout">{tasks.length}</dd>
          </div>
        </dl>
      </section>

      <section
        className="hud-card hud-deck-card"
        aria-labelledby="deck-steps-title"
      >
        <DeckHeader
          icon={ListChecks}
          kicker="Execution"
          title="Task Stream"
          titleId="deck-steps-title"
        />
        <TaskSteps maxItems={4} />
      </section>

      <section
        className="hud-card hud-deck-card"
        aria-labelledby="deck-guide-title"
      >
        <DeckHeader
          icon={Highlighter}
          kicker="Overlay"
          title="Guide Annotations"
          titleId="deck-guide-title"
          action={
            annotations.length > 0 ? (
              <button
                type="button"
                className="hud-icon-btn"
                onClick={() => clearAnnotations()}
                title="Clear screen annotations"
                aria-label="Clear screen annotations"
              >
                <Eraser className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            ) : undefined
          }
        />
        {annotations.length === 0 ? (
          <p className="text-xs text-status-idle">No annotations on screen.</p>
        ) : (
          <>
            <p className="text-xs text-light/80">
              <span className="hud-readout text-accent-cyan">
                {annotations.length}
              </span>{" "}
              active annotation{annotations.length === 1 ? "" : "s"} on screen.
            </p>
            <ul className="deck-annotation-list">
              {annotations.slice(0, 4).map((annotation, index) => {
                const label = annotation.text?.trim();
                return (
                  <li
                    key={`${annotation.kind}-${index}`}
                    className="deck-annotation-item"
                  >
                    <span className="deck-annotation-kind">
                      {annotation.kind || "mark"}
                    </span>
                    <span
                      className="min-w-0 truncate"
                      title={label || undefined}
                    >
                      {label || "Unnamed annotation"}
                    </span>
                  </li>
                );
              })}
              {annotations.length > 4 ? (
                <li className="text-[10px] text-status-idle">
                  +{annotations.length - 4} more annotations
                </li>
              ) : null}
            </ul>
          </>
        )}
      </section>

      <section
        className="hud-card hud-deck-card"
        aria-labelledby="deck-clocks-title"
      >
        <DeckHeader
          icon={Timer}
          kicker="Timing"
          title="Clocks / Telemetry"
          titleId="deck-clocks-title"
          action={
            <button
              type="button"
              className="hud-icon-btn"
              onClick={() => void handleRefreshClocks()}
              disabled={!baseUrl || busyAction !== null}
              title="Refresh timing samples"
              aria-label="Refresh timing samples"
            >
              {busyAction === "clocks" ? (
                <Loader2
                  className="h-3.5 w-3.5 animate-spin"
                  aria-hidden="true"
                />
              ) : (
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              )}
            </button>
          }
        />
        {latestClock ? (
          <>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[10px] uppercase tracking-wider text-status-idle">
                Latest total
              </span>
              <span className="hud-readout text-base font-semibold text-accent-cyan">
                {formatDuration(latestTotal)}
              </span>
            </div>
            <div
              className="deck-clock-bar"
              role="img"
              aria-label={`Latest timing breakdown total ${formatDuration(
                latestTotal,
              )}`}
            >
              {CLOCK_SEGMENTS.map((segment) => {
                const value = clockNumber(latestClock, segment.key);
                if (value <= 0) return null;
                return (
                  <span
                    key={segment.key}
                    style={{
                      width: `${(value / Math.max(latestTotal, 1)) * 100}%`,
                      backgroundColor: segment.color,
                    }}
                    title={`${segment.label}: ${formatDuration(value)}`}
                  />
                );
              })}
            </div>
            <dl className="deck-clock-grid">
              {CLOCK_SEGMENTS.map((segment) => (
                <div key={segment.key} className="deck-clock-cell">
                  <dt>
                    <span
                      className="inline-block h-1.5 w-1.5 shrink-0 rounded-full"
                      style={{ backgroundColor: segment.color }}
                      aria-hidden="true"
                    />
                    {segment.label}
                  </dt>
                  <dd className={segment.textClass}>
                    {formatDuration(clockNumber(latestClock, segment.key))}
                  </dd>
                </div>
              ))}
            </dl>
            <p className="text-[10px] text-status-idle">
              {sortedClocks.length} sample
              {sortedClocks.length === 1 ? "" : "s"} ·{" "}
              {formatStamp(latestClock.timestamp)}
            </p>
          </>
        ) : (
          <p className="text-xs text-status-idle">No timing samples yet.</p>
        )}
        {latestLatency ? (
          <p className="deck-latency">
            <span>Latest latency</span>
            <span className="hud-readout text-light">
              {latestLatency.name} · {latestLatency.duration_ms.toFixed(0)} ms
            </span>
          </p>
        ) : null}
      </section>

      <section
        className="hud-card hud-deck-card"
        aria-labelledby="deck-doctor-title"
      >
        <DeckHeader
          icon={Stethoscope}
          kicker="Diagnostics"
          title="Doctor"
          titleId="deck-doctor-title"
          action={
            <button
              type="button"
              className="hud-icon-btn"
              onClick={() => void handleRunDoctor()}
              disabled={!baseUrl || busyAction !== null}
              title={doctor ? "Re-run diagnostics" : "Run diagnostics"}
              aria-label={doctor ? "Re-run diagnostics" : "Run diagnostics"}
            >
              {busyAction === "doctor" ? (
                <Loader2
                  className="h-3.5 w-3.5 animate-spin"
                  aria-hidden="true"
                />
              ) : (
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              )}
            </button>
          }
        />
        {doctor ? (
          <>
            <div className={`deck-doctor-badge deck-tone-${doctorTone}`}>
              {doctorTone === "ok" ? (
                <ShieldCheck className="h-4 w-4 shrink-0" aria-hidden="true" />
              ) : doctorTone === "error" ? (
                <ShieldAlert className="h-4 w-4 shrink-0" aria-hidden="true" />
              ) : (
                <AlertTriangle
                  className="h-4 w-4 shrink-0"
                  aria-hidden="true"
                />
              )}
              <span className="text-xs font-semibold" role="status">
                {doctorHealthy
                  ? doctorWarn > 0
                    ? `Healthy · ${doctorWarn} warning${doctorWarn === 1 ? "" : "s"}`
                    : "Healthy"
                  : "Needs attention"}
              </span>
            </div>
            <dl className="deck-stat-row">
              <div>
                <dt className="text-status-ok">Pass</dt>
                <dd className="hud-readout">{doctorOk}</dd>
              </div>
              <div>
                <dt className="text-status-warn">Warn</dt>
                <dd className="hud-readout">{doctorWarn}</dd>
              </div>
              <div>
                <dt className="text-status-error">Fail</dt>
                <dd className="hud-readout">{doctorFail}</dd>
              </div>
            </dl>
            <p className="text-[10px] leading-relaxed text-status-idle">
              {doctor.platform ? `${doctor.platform} · ` : ""}
              {formatStamp(doctor.generated_at)}
            </p>
          </>
        ) : (
          <p className="text-xs text-status-idle">
            Diagnostics have not run yet.
          </p>
        )}
        <button
          type="button"
          className="deck-link-btn"
          onClick={() => setActiveScreen("settings")}
        >
          <BrainCircuit className="h-3 w-3" aria-hidden="true" />
          Open diagnostics in Settings
        </button>
      </section>
    </div>
  );
}
