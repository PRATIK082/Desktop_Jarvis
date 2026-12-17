import { useState } from "react";
import {
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Circle,
  CircleDot,
  Clock,
  Highlighter,
  ListChecks,
  Loader2,
  ShieldAlert,
  ShieldX,
  SkipForward,
  XCircle,
  type LucideIcon,
} from "lucide-react";
import type { ActOutcome } from "../../../../../packages/contracts/src/index.ts";
import { useActStore } from "../../stores/act";
import { statusTone, type StatusTone } from "./format";

export interface TaskStepsProps {
  /** How many trailing steps to show before collapsing the rest. */
  maxItems?: number;
  className?: string;
}

const DEFAULT_MAX_ITEMS = 8;

const STATUS_ICONS: Record<string, LucideIcon> = {
  done: CheckCircle2,
  planned: Clock,
  annotated: Highlighter,
  skipped: SkipForward,
  blocked: ShieldX,
  failed: XCircle,
  awaiting_confirmation: ShieldAlert,
};

const STATUS_LABELS: Record<string, string> = {
  done: "Done",
  planned: "Planned",
  annotated: "Annotated",
  skipped: "Skipped",
  blocked: "Blocked",
  failed: "Failed",
  awaiting_confirmation: "Awaiting confirmation",
};

const TONE_BADGE: Record<StatusTone, string> = {
  ok: "border-emerald-400/30 bg-emerald-400/10 text-emerald-300",
  run: "border-accent-cyan/30 bg-accent-cyan/10 text-accent-cyan",
  warn: "border-amber-400/30 bg-amber-400/10 text-amber-300",
  err: "border-rose-400/30 bg-rose-400/10 text-rose-300",
  idle: "border-slate-400/25 bg-slate-400/10 text-slate-300",
  info: "border-sky-400/30 bg-sky-400/10 text-sky-300",
};

const TONE_TEXT: Record<StatusTone, string> = {
  ok: "text-emerald-300",
  run: "text-accent-cyan",
  warn: "text-amber-300",
  err: "text-rose-300",
  idle: "text-slate-400",
  info: "text-sky-300",
};

function statusLabel(status: string): string {
  const key = (status || "").trim().toLowerCase();
  if (STATUS_LABELS[key]) return STATUS_LABELS[key];
  if (!key) return "Step";
  return key
    .replace(/[_-]+/g, " ")
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

function statusIcon(status: string): LucideIcon {
  const key = (status || "").trim().toLowerCase();
  return STATUS_ICONS[key] ?? Circle;
}

interface SummaryChip {
  key: string;
  tone: StatusTone;
  label: string;
  count: number;
}

function buildSummary(rows: ActOutcome[]): SummaryChip[] {
  const defs: Array<{
    key: string;
    tone: StatusTone;
    label: string;
    match: (status: string) => boolean;
  }> = [
    {
      key: "done",
      tone: "ok",
      label: "done",
      match: (s) => s === "done",
    },
    {
      key: "planned",
      tone: "info",
      label: "planned",
      match: (s) => s === "planned",
    },
    {
      key: "annotated",
      tone: "run",
      label: "annotated",
      match: (s) => s === "annotated",
    },
    {
      key: "awaiting",
      tone: "warn",
      label: "waiting",
      match: (s) => s === "awaiting_confirmation",
    },
    {
      key: "failed",
      tone: "err",
      label: "failed",
      match: (s) => s === "failed" || s === "blocked",
    },
    {
      key: "skipped",
      tone: "idle",
      label: "skipped",
      match: (s) => s === "skipped",
    },
  ];

  return defs
    .map((def) => ({
      key: def.key,
      tone: def.tone,
      label: def.label,
      count: rows.filter((row) =>
        def.match((row.status || "").trim().toLowerCase()),
      ).length,
    }))
    .filter((chip) => chip.count > 0);
}

/**
 * Timeline of the latest action-script outcomes plus the current task chips.
 * Long scripts collapse to the newest steps with a count summary and a
 * "Show all" toggle.
 */
export function TaskSteps({ maxItems, className = "" }: TaskStepsProps) {
  const outcomes = useActStore((state) => state.outcomes);
  const pending = useActStore((state) => state.pending);
  const tasks = useActStore((state) => state.tasks);
  const loading = useActStore((state) => state.loading);
  const lastResult = useActStore((state) => state.lastResult);
  const [expanded, setExpanded] = useState(false);

  const rows: ActOutcome[] = [...outcomes];
  const hasPendingOutcome = rows.some(
    (row) =>
      row.status === "awaiting_confirmation" ||
      (pending !== null && row.line === pending.command_line),
  );
  if (pending && !hasPendingOutcome) {
    rows.push({
      line: pending.command_line,
      raw: pending.command_raw,
      verb: "confirm",
      status: "awaiting_confirmation",
      message: pending.reason,
    });
  }

  if (rows.length === 0 && tasks.length === 0) {
    return (
      <div
        className={`rounded-xl border border-dashed border-surface-panel/70 bg-surface-deep/30 px-4 py-5 text-center ${className}`}
      >
        <ListChecks
          className="mx-auto mb-2 h-5 w-5 text-slate-500"
          aria-hidden="true"
        />
        <p className="text-sm font-medium text-slate-300">
          No action steps yet
        </p>
        <p className="mt-0.5 text-xs text-slate-500">
          Steps from a desktop script appear here as they are planned,
          annotated, or run.
        </p>
      </div>
    );
  }

  const limit = Math.max(
    1,
    Math.floor(
      Number.isFinite(maxItems) ? (maxItems as number) : DEFAULT_MAX_ITEMS,
    ),
  );
  const overflow = rows.length > limit;
  const visible = expanded || !overflow ? rows : rows.slice(-limit);
  const summary = buildSummary(rows);

  return (
    <div className={`space-y-2.5 ${className}`}>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-300">
          <ListChecks
            className="h-3.5 w-3.5 text-slate-400"
            aria-hidden="true"
          />
          {rows.length} step{rows.length === 1 ? "" : "s"}
        </span>
        {summary.map((chip) => (
          <span
            key={chip.key}
            className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold ${TONE_BADGE[chip.tone]}`}
          >
            {chip.label} {chip.count}
          </span>
        ))}
        {loading ? (
          <span className="inline-flex items-center gap-1 text-[11px] text-accent-cyan">
            <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
            Running…
          </span>
        ) : null}
      </div>

      <ol className="task-timeline" aria-label="Action steps">
        {visible.map((outcome, index) => {
          const status = (outcome.status || "").trim().toLowerCase();
          const tone = statusTone(status);
          const Icon = statusIcon(status);
          const awaiting =
            status === "awaiting_confirmation" ||
            (pending !== null && outcome.line === pending.command_line);
          const isActiveRow =
            awaiting ||
            (loading &&
              index === visible.length - 1 &&
              status !== "done" &&
              status !== "failed" &&
              status !== "blocked");
          return (
            <li
              key={`${outcome.line}-${index}-${outcome.verb}-${status}`}
              className={`task-step ${awaiting ? "task-step-pending" : ""}`}
              aria-current={awaiting ? "true" : undefined}
            >
              <span
                className={`task-step-connector ${
                  isActiveRow ? "task-step-connector-active" : ""
                }`}
                aria-hidden="true"
              />
              <span
                className={`task-step-dot task-tone-${tone} ${
                  isActiveRow && status === "running" ? "animate-pulse" : ""
                }`}
                aria-hidden="true"
              >
                <Icon
                  className={`h-3.5 w-3.5 ${loading && isActiveRow && status === "planned" ? "animate-pulse" : ""}`}
                />
              </span>
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  {outcome.line > 0 ? (
                    <span className="text-[10px] font-medium tabular-nums text-slate-500">
                      L{outcome.line}
                    </span>
                  ) : null}
                  <span className="break-all font-mono text-xs text-slate-100">
                    {outcome.raw || outcome.verb || "step"}
                  </span>
                  <span
                    className={`text-[10px] font-semibold uppercase tracking-wider ${TONE_TEXT[tone]}`}
                  >
                    {statusLabel(status)}
                  </span>
                </div>
                {outcome.message ? (
                  <p
                    className={`mt-0.5 break-words text-xs leading-snug ${
                      awaiting ? "text-amber-200/90" : "text-slate-400"
                    }`}
                  >
                    {outcome.message}
                  </p>
                ) : null}
              </div>
            </li>
          );
        })}
      </ol>

      {overflow ? (
        <div className="flex items-center justify-between gap-2 text-[11px] text-slate-400">
          <span>
            {expanded
              ? `Showing all ${rows.length} steps`
              : `Showing last ${limit} of ${rows.length} steps`}
          </span>
          <button
            type="button"
            onClick={() => setExpanded((value) => !value)}
            aria-expanded={expanded}
            className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 font-medium text-accent-cyan transition-colors hover:bg-accent-cyan/10"
          >
            {expanded ? (
              <>
                Show latest
                <ChevronUp className="h-3 w-3" aria-hidden="true" />
              </>
            ) : (
              <>
                Show all
                <ChevronDown className="h-3 w-3" aria-hidden="true" />
              </>
            )}
          </button>
        </div>
      ) : null}

      {lastResult?.done ? (
        <p className="flex items-start gap-1.5 rounded-lg border border-emerald-400/20 bg-emerald-400/5 px-2.5 py-2 text-xs text-emerald-200">
          <Check className="mt-0.5 h-3.5 w-3.5 flex-none" aria-hidden="true" />
          <span className="break-words">{lastResult.done}</span>
        </p>
      ) : null}

      {tasks.length > 0 ? (
        <div className="flex flex-wrap items-center gap-1.5 border-t border-surface-panel/60 pt-2.5">
          <span className="mr-1 inline-flex items-center gap-1 text-[11px] font-medium text-slate-400">
            <CircleDot className="h-3 w-3" aria-hidden="true" />
            Tasks
          </span>
          {tasks.map((task, index) => {
            const status = (task.status || "").toLowerCase();
            const done = status === "done" || status === "completed";
            const chipClass = done
              ? "task-chip task-chip-done"
              : task.active
                ? "task-chip task-chip-active"
                : "task-chip";
            return (
              <span
                key={`${task.title}-${index}`}
                className={chipClass}
                title={`${task.title} — ${task.status}`}
              >
                {done ? (
                  <Check className="h-3 w-3" aria-hidden="true" />
                ) : task.active ? (
                  <CircleDot className="h-3 w-3" aria-hidden="true" />
                ) : (
                  <Circle className="h-3 w-3" aria-hidden="true" />
                )}
                <span className="max-w-[14rem] truncate">{task.title}</span>
                <span className="sr-only">
                  {done ? " (done)" : task.active ? " (active)" : ""}
                </span>
              </span>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}
