import { useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Gauge,
  Loader2,
  RefreshCw,
  Timer,
} from "lucide-react";
import type {
  ActMode,
  ClockEntry,
} from "../../../../../packages/contracts/src/index.ts";
import { Button } from "../common/Button";
import { useActStore } from "../../stores/act";
import { MODE_META, formatDuration } from "./format";

type ClockKey =
  | "observation_ms"
  | "transport_ms"
  | "inference_ms"
  | "dispatch_ms"
  | "app_response_ms"
  | "feedback_ms";

interface ClockSegment {
  key: ClockKey;
  label: string;
  bar: string;
  dot: string;
  text: string;
}

const CLOCKS: ClockSegment[] = [
  {
    key: "observation_ms",
    label: "Observation",
    bar: "bg-sky-400",
    dot: "bg-sky-400",
    text: "text-sky-300",
  },
  {
    key: "transport_ms",
    label: "Transport",
    bar: "bg-violet-400",
    dot: "bg-violet-400",
    text: "text-violet-300",
  },
  {
    key: "inference_ms",
    label: "Inference",
    bar: "bg-accent-cyan",
    dot: "bg-accent-cyan",
    text: "text-accent-cyan",
  },
  {
    key: "dispatch_ms",
    label: "Dispatch",
    bar: "bg-emerald-400",
    dot: "bg-emerald-400",
    text: "text-emerald-300",
  },
  {
    key: "app_response_ms",
    label: "App response",
    bar: "bg-amber-400",
    dot: "bg-amber-400",
    text: "text-amber-300",
  },
  {
    key: "feedback_ms",
    label: "Feedback",
    bar: "bg-rose-400",
    dot: "bg-rose-400",
    text: "text-rose-300",
  },
];

const KNOWN_MODES: readonly ActMode[] = [
  "dry_run",
  "background",
  "drive",
  "guide",
];

const MODE_BADGE: Record<ActMode, string> = {
  dry_run: "border-sky-400/30 bg-sky-400/10 text-sky-300",
  background: "border-violet-400/30 bg-violet-400/10 text-violet-300",
  drive: "border-amber-400/30 bg-amber-400/10 text-amber-300",
  guide: "border-emerald-400/30 bg-emerald-400/10 text-emerald-300",
};

function clockNumber(entry: ClockEntry, key: ClockKey): number {
  const raw = Number(entry[key]);
  return Number.isFinite(raw) && raw > 0 ? raw : 0;
}

function entryTotal(entry: ClockEntry): number {
  const sum = CLOCKS.reduce((acc, seg) => acc + clockNumber(entry, seg.key), 0);
  const total = Number(entry.total_ms);
  if (Number.isFinite(total) && total > sum) return total;
  return sum;
}

function isKnownMode(mode: string | null | undefined): mode is ActMode {
  return typeof mode === "string" && KNOWN_MODES.includes(mode as ActMode);
}

function modeLabel(mode: string | null | undefined): string {
  if (!mode) return "No mode";
  return isKnownMode(mode) ? MODE_META[mode].label : mode;
}

function modeBadgeClass(mode: string | null | undefined): string {
  if (mode && isKnownMode(mode)) return MODE_BADGE[mode];
  return "border-surface-panel bg-surface-panel/30 text-status-idle";
}

function formatClockTime(timestamp: string): string {
  if (!timestamp) return "Unknown time";
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return timestamp;
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function sortNewestFirst(entries: ClockEntry[]): ClockEntry[] {
  return entries
    .map((entry, index) => {
      const parsed = Date.parse(entry.timestamp);
      return { entry, index, time: Number.isNaN(parsed) ? 0 : parsed };
    })
    .sort((a, b) => (b.time !== a.time ? b.time - a.time : b.index - a.index))
    .map((item) => item.entry);
}

function StatTile({
  label,
  value,
  accent = false,
}: {
  label: string;
  value: string;
  accent?: boolean;
}) {
  return (
    <div className="rounded-xl border border-surface-panel/80 bg-surface-deep/40 px-3 py-2.5">
      <p className="text-[10px] font-medium uppercase tracking-wider text-status-idle">
        {label}
      </p>
      <p
        className={`mt-0.5 font-display text-base font-semibold tabular-nums ${
          accent ? "text-accent-cyan" : "text-light"
        }`}
      >
        {value}
      </p>
    </div>
  );
}

export function ClocksPanel({ className = "" }: { className?: string }) {
  const clocks = useActStore((s) => s.clocks);
  const baseUrl = useActStore((s) => s.baseUrl);
  const storeError = useActStore((s) => s.error);
  const refreshClocks = useActStore((s) => s.refreshClocks);

  const [refreshing, setRefreshing] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [attempted, setAttempted] = useState(false);

  useEffect(() => {
    // Wait for the sidecar connection config so mounting before the connection
    // exists cannot paint a spurious "not connected" error. Re-runs when the
    // base URL changes so a later connection still loads samples.
    if (clocks.length > 0 || !baseUrl) return;
    let cancelled = false;
    setAttempted(false);
    setRefreshing(true);
    void (async () => {
      try {
        await refreshClocks();
      } catch {
        // The store surfaces failures through `error`.
      } finally {
        if (!cancelled) {
          setRefreshing(false);
          setAttempted(true);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [baseUrl, clocks.length, refreshClocks]);

  const handleRefresh = async () => {
    setRefreshing(true);
    setLocalError(null);
    try {
      await refreshClocks();
      const after = useActStore.getState();
      if (after.error) setLocalError(after.error);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : String(err));
    } finally {
      setRefreshing(false);
      setAttempted(true);
    }
  };

  const sorted = sortNewestFirst(clocks);
  const totals = sorted.map(entryTotal);
  const averageTotal =
    totals.length > 0
      ? totals.reduce((acc, value) => acc + value, 0) / totals.length
      : 0;
  const slowest = totals.length > 0 ? Math.max(...totals) : 0;
  const latest = totals.length > 0 ? totals[0] : 0;

  const errorText = localError ?? storeError;
  const initialLoading = refreshing && clocks.length === 0 && !attempted;

  return (
    <section
      className={`panel hud-panel overflow-hidden ${className}`}
      aria-labelledby="clocks-panel-title"
    >
      <header className="flex flex-wrap items-start justify-between gap-3 border-b border-surface-panel px-4 py-3.5">
        <div className="flex min-w-0 items-start gap-3">
          <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-accent-cyan/30 bg-accent-cyan/10 text-accent-cyan">
            <Timer className="h-4 w-4" aria-hidden="true" />
          </div>
          <div className="min-w-0">
            <h2
              id="clocks-panel-title"
              className="text-sm font-semibold tracking-wide text-light"
            >
              Six-clock timing
            </h2>
            <p className="mt-0.5 text-xs leading-relaxed text-status-idle">
              Where each turn spends its time — from observation to feedback.
            </p>
          </div>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          onClick={() => void handleRefresh()}
          disabled={refreshing}
        >
          <RefreshCw
            className={`mr-1.5 h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          {refreshing ? "Refreshing…" : "Refresh"}
        </Button>
      </header>

      <div className="space-y-4 p-4">
        {errorText ? (
          <div
            role="alert"
            className="flex items-start gap-2 rounded-lg border border-status-error/30 bg-status-error/10 px-3 py-2 text-xs text-status-error"
          >
            <AlertTriangle
              className="mt-0.5 h-3.5 w-3.5 shrink-0"
              aria-hidden="true"
            />
            <span className="leading-relaxed">{errorText}</span>
          </div>
        ) : null}

        {initialLoading ? (
          <div
            className="flex flex-col items-center justify-center rounded-xl border border-surface-panel/70 bg-surface-deep/40 px-4 py-10 text-center"
            role="status"
            aria-live="polite"
          >
            <Loader2
              className="mb-3 h-6 w-6 animate-spin text-accent-cyan"
              aria-hidden="true"
            />
            <p className="text-sm text-light">Loading timing samples…</p>
            <p className="mt-1 text-xs text-status-idle">
              Reading the local six-clock log.
            </p>
          </div>
        ) : sorted.length === 0 ? (
          <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-surface-panel/80 bg-surface-deep/40 px-4 py-10 text-center">
            <div className="mb-3 flex h-11 w-11 items-center justify-center rounded-full border border-accent-cyan/30 bg-accent-cyan/10 text-accent-cyan">
              <Activity className="h-5 w-5" aria-hidden="true" />
            </div>
            <p className="text-sm font-medium text-light">
              No timing samples yet
            </p>
            <p className="mt-1 max-w-sm text-xs leading-relaxed text-status-idle">
              Six-clock timings appear here after JARVIS runs a command script —
              even a dry-run or guide-mode run records one. Nothing is running
              yet, so there is nothing to chart.
            </p>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="mt-4"
              onClick={() => void handleRefresh()}
              disabled={refreshing}
              isLoading={refreshing}
            >
              {refreshing ? "Refreshing…" : "Check again"}
            </Button>
          </div>
        ) : (
          <>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <StatTile label="Samples" value={String(sorted.length)} />
              <StatTile
                label="Latest total"
                value={formatDuration(latest)}
                accent
              />
              <StatTile
                label="Average total"
                value={formatDuration(averageTotal)}
              />
              <StatTile label="Slowest" value={formatDuration(slowest)} />
            </div>

            <div
              className="flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-lg border border-surface-panel/70 bg-surface-deep/30 px-3 py-2 text-[11px] text-status-idle"
              aria-label="Timing color legend"
            >
              {CLOCKS.map((seg) => (
                <span
                  key={seg.key}
                  className="inline-flex items-center gap-1.5"
                >
                  <span
                    className={`h-2 w-2 rounded-sm ${seg.dot}`}
                    aria-hidden="true"
                  />
                  {seg.label}
                </span>
              ))}
              <span className="ml-auto inline-flex items-center gap-1.5 font-medium text-light/80">
                <Gauge className="h-3 w-3" aria-hidden="true" />
                {sorted.length === 1
                  ? "Latest sample shown first"
                  : "Newest sample shown first"}
              </span>
            </div>

            <ol className="space-y-2.5">
              {sorted.map((entry, index) => {
                const sum = CLOCKS.reduce(
                  (acc, seg) => acc + clockNumber(entry, seg.key),
                  0,
                );
                const total = entryTotal(entry);
                const scale = Math.max(total, sum, 1);
                const shownTotal = total;
                const breakdown = CLOCKS.map(
                  (seg) =>
                    `${seg.label} ${formatDuration(clockNumber(entry, seg.key))}`,
                ).join(", ");
                const turnId = entry.turn_id ?? "";
                return (
                  <li
                    key={`${entry.timestamp}-${index}`}
                    className="rounded-xl border border-surface-panel/70 bg-surface-graphite/60 px-3.5 py-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <time
                          dateTime={entry.timestamp || undefined}
                          className="text-xs font-medium text-light/90"
                          title={entry.timestamp || undefined}
                        >
                          {formatClockTime(entry.timestamp)}
                        </time>
                        <span
                          className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${modeBadgeClass(entry.mode)}`}
                        >
                          {modeLabel(entry.mode)}
                        </span>
                        {turnId ? (
                          <span
                            className="font-mono text-[10px] text-status-idle"
                            title={turnId}
                          >
                            turn {turnId.slice(0, 8)}
                          </span>
                        ) : null}
                      </div>
                      <span className="font-display text-sm font-semibold tabular-nums text-accent-cyan">
                        {formatDuration(shownTotal)}
                      </span>
                    </div>

                    <div
                      className="mt-2.5 flex h-2.5 w-full overflow-hidden rounded-full bg-surface-deep ring-1 ring-inset ring-surface-panel/60"
                      role="img"
                      aria-label={`Timing breakdown: ${breakdown}. Total ${formatDuration(shownTotal)}.`}
                    >
                      {CLOCKS.map((seg) => {
                        const value = clockNumber(entry, seg.key);
                        if (value <= 0) return null;
                        const pct = (value / scale) * 100;
                        return (
                          <span
                            key={seg.key}
                            className={`${seg.bar} block h-full transition-[width] duration-500`}
                            style={{
                              width: `${pct}%`,
                              minWidth: "2px",
                            }}
                            title={`${seg.label}: ${formatDuration(value)}`}
                          />
                        );
                      })}
                    </div>

                    <dl className="mt-2.5 grid grid-cols-2 gap-1.5 sm:grid-cols-3 lg:grid-cols-6">
                      {CLOCKS.map((seg) => (
                        <div
                          key={seg.key}
                          className="rounded-lg border border-surface-panel/60 bg-surface-deep/40 px-2.5 py-1.5"
                        >
                          <dt className="flex items-center gap-1.5 text-[10px] font-medium uppercase tracking-wide text-status-idle">
                            <span
                              className={`h-1.5 w-1.5 shrink-0 rounded-full ${seg.dot}`}
                              aria-hidden="true"
                            />
                            <span className="truncate">{seg.label}</span>
                          </dt>
                          <dd
                            className={`mt-0.5 font-mono text-xs font-medium tabular-nums ${seg.text}`}
                          >
                            {formatDuration(clockNumber(entry, seg.key))}
                          </dd>
                        </div>
                      ))}
                    </dl>
                  </li>
                );
              })}
            </ol>
          </>
        )}
      </div>
    </section>
  );
}
