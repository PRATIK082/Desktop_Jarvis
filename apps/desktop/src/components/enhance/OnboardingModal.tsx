import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  AppWindow,
  Ban,
  Bookmark,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  CircleDot,
  Clock,
  Eye,
  FlaskConical,
  HardDrive,
  Info,
  Keyboard,
  Layers,
  Lock,
  MinusCircle,
  MousePointer2,
  Play,
  Presentation,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  StickyNote,
  TriangleAlert,
  X,
  XCircle,
  type LucideIcon,
} from "lucide-react";
import type {
  ActMode,
  ActOutcome,
} from "../../../../../packages/contracts/src/index.ts";
import { Button } from "../common/Button";
import { useActStore } from "../../stores/act";
import { MODE_META, MODE_ORDER } from "./format";

interface OnboardingModalProps {
  open: boolean;
  onClose: () => void;
}

const DEMO_SCRIPT = 'point 50 50 "Demo"\nwait 100\nsay "Ready"';

const MODE_ICONS: Record<ActMode, LucideIcon> = {
  dry_run: FlaskConical,
  background: Layers,
  drive: MousePointer2,
  guide: Presentation,
};

const MODE_STYLES: Record<
  ActMode,
  { card: string; icon: string; tag: string }
> = {
  dry_run: {
    card: "border-sky-400/25 bg-sky-400/[0.06] hover:border-sky-400/45",
    icon: "border-sky-400/30 bg-sky-400/10 text-sky-300",
    tag: "border-sky-400/30 bg-sky-400/10 text-sky-300",
  },
  background: {
    card: "border-violet-400/25 bg-violet-400/[0.06] hover:border-violet-400/45",
    icon: "border-violet-400/30 bg-violet-400/10 text-violet-300",
    tag: "border-violet-400/30 bg-violet-400/10 text-violet-300",
  },
  drive: {
    card: "border-amber-400/25 bg-amber-400/[0.06] hover:border-amber-400/45",
    icon: "border-amber-400/30 bg-amber-400/10 text-amber-300",
    tag: "border-amber-400/30 bg-amber-400/10 text-amber-300",
  },
  guide: {
    card: "border-emerald-400/25 bg-emerald-400/[0.06] hover:border-emerald-400/45",
    icon: "border-emerald-400/30 bg-emerald-400/10 text-emerald-300",
    tag: "border-emerald-400/30 bg-emerald-400/10 text-emerald-300",
  },
};

interface StepDef {
  id: string;
  title: string;
  headerIcon: LucideIcon;
}

const STEPS: StepDef[] = [
  { id: "welcome", title: "Welcome to JARVIS", headerIcon: Sparkles },
  { id: "modes", title: "Four ways to act", headerIcon: Layers },
  { id: "safety", title: "Safety comes first", headerIcon: ShieldCheck },
  { id: "data", title: "Teach JARVIS your world", headerIcon: Bookmark },
  { id: "demo", title: "See it in action", headerIcon: Play },
];

function FeatureCard({
  icon: Icon,
  title,
  children,
}: {
  icon: LucideIcon;
  title: string;
  children: ReactNode;
}) {
  return (
    <div className="rounded-xl border border-surface-panel/80 bg-surface-deep/40 p-3.5">
      <div className="flex items-center gap-2">
        <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-accent-cyan/25 bg-accent-cyan/10 text-accent-cyan">
          <Icon className="h-3.5 w-3.5" aria-hidden="true" />
        </span>
        <h3 className="text-sm font-medium text-light">{title}</h3>
      </div>
      <p className="mt-2 text-xs leading-relaxed text-status-idle">
        {children}
      </p>
    </div>
  );
}

function SafetyRow({
  icon: Icon,
  title,
  children,
}: {
  icon: LucideIcon;
  title: string;
  children: ReactNode;
}) {
  return (
    <li className="flex items-start gap-3 rounded-xl border border-surface-panel/70 bg-surface-deep/35 px-3.5 py-3">
      <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-accent-cyan/25 bg-accent-cyan/10 text-accent-cyan">
        <Icon className="h-4 w-4" aria-hidden="true" />
      </span>
      <div className="min-w-0">
        <p className="text-sm font-medium text-light">{title}</p>
        <p className="mt-1 text-xs leading-relaxed text-status-idle">
          {children}
        </p>
      </div>
    </li>
  );
}

function DataChip({
  icon: Icon,
  title,
  hint,
}: {
  icon: LucideIcon;
  title: string;
  hint: string;
}) {
  return (
    <div className="flex items-start gap-2.5 rounded-xl border border-surface-panel/70 bg-surface-deep/35 px-3 py-2.5">
      <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-accent-cyan/25 bg-accent-cyan/10 text-accent-cyan">
        <Icon className="h-3.5 w-3.5" aria-hidden="true" />
      </span>
      <div className="min-w-0">
        <p className="text-xs font-semibold text-light">{title}</p>
        <p className="mt-0.5 text-[11px] leading-relaxed text-status-idle">
          {hint}
        </p>
      </div>
    </div>
  );
}

function OutcomeIcon({ status }: { status: string }) {
  const shared = "h-4 w-4 shrink-0";
  if (status === "planned") {
    return (
      <CircleDot className={`${shared} text-sky-300`} aria-hidden="true" />
    );
  }
  if (status === "done" || status === "annotated") {
    return (
      <CheckCircle2 className={`${shared} text-status-ok`} aria-hidden="true" />
    );
  }
  if (status === "skipped") {
    return (
      <MinusCircle
        className={`${shared} text-status-idle`}
        aria-hidden="true"
      />
    );
  }
  if (status === "awaiting_confirmation") {
    return (
      <Clock className={`${shared} text-status-warn`} aria-hidden="true" />
    );
  }
  if (status === "blocked" || status === "failed") {
    return (
      <XCircle className={`${shared} text-status-error`} aria-hidden="true" />
    );
  }
  return <Info className={`${shared} text-status-idle`} aria-hidden="true" />;
}

function outcomeLabel(status: string): string {
  switch (status) {
    case "planned":
      return "Planned";
    case "done":
      return "Done";
    case "annotated":
      return "Annotated";
    case "skipped":
      return "Skipped";
    case "awaiting_confirmation":
      return "Awaiting confirmation";
    case "blocked":
      return "Blocked";
    case "failed":
      return "Failed";
    default:
      return status || "Unknown";
  }
}

export function OnboardingModal({ open, onClose }: OnboardingModalProps) {
  const runScript = useActStore((s) => s.runScript);
  const mode = useActStore((s) => s.mode);

  const [step, setStep] = useState(0);
  const [demoRunning, setDemoRunning] = useState(false);
  const [demoOutcomes, setDemoOutcomes] = useState<ActOutcome[] | null>(null);
  const [demoSpoken, setDemoSpoken] = useState<string[]>([]);
  const [demoError, setDemoError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  // Reset the tour each time it opens, manage focus and keyboard handling.
  useEffect(() => {
    if (!open) return;
    setStep(0);
    setDemoRunning(false);
    setDemoOutcomes(null);
    setDemoSpoken([]);
    setDemoError(null);

    const previousFocus =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    const focusTimer = window.setTimeout(() => closeRef.current?.focus(), 0);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";

    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const root = dialogRef.current;
      if (!root) return;
      const focusable = Array.from(
        root.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      );
      if (focusable.length === 0) {
        event.preventDefault();
        root.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement;
      if (event.shiftKey) {
        if (active === first || active === root || !root.contains(active)) {
          event.preventDefault();
          last.focus();
        }
      } else if (active === last || !root.contains(active)) {
        event.preventDefault();
        first.focus();
      }
    };

    document.addEventListener("keydown", onKeyDown);
    return () => {
      window.clearTimeout(focusTimer);
      document.removeEventListener("keydown", onKeyDown);
      document.body.style.overflow = previousOverflow;
      previousFocus?.focus?.();
    };
  }, [open]);

  // Start each step from the top of the scroll area.
  useEffect(() => {
    if (!open) return;
    const node = contentRef.current;
    if (!node) return;
    if (typeof node.scrollTo === "function") {
      node.scrollTo({ top: 0 });
    } else {
      node.scrollTop = 0;
    }
  }, [open, step]);

  if (!open) return null;

  const currentStep = STEPS[step] ?? STEPS[0];
  const HeaderIcon = currentStep.headerIcon;
  const isLastStep = step === STEPS.length - 1;

  const goTo = (index: number) => {
    const clamped = Math.max(0, Math.min(STEPS.length - 1, index));
    setStep(clamped);
  };

  const handleDemo = async () => {
    setDemoRunning(true);
    setDemoError(null);
    setDemoSpoken([]);
    try {
      await runScript(DEMO_SCRIPT);
      const after = useActStore.getState();
      if (after.error) {
        setDemoError(after.error);
        setDemoOutcomes(null);
      } else {
        const result = after.lastResult;
        setDemoOutcomes(result?.outcomes ?? after.outcomes);
        setDemoSpoken(result?.spoken ?? []);
      }
    } catch (err) {
      setDemoError(err instanceof Error ? err.message : String(err));
      setDemoOutcomes(null);
    } finally {
      setDemoRunning(false);
    }
  };

  const modeMeta = MODE_META[mode] ?? MODE_META.dry_run;
  const modeTag = (MODE_STYLES[mode] ?? MODE_STYLES.dry_run).tag;

  return (
    <div
      className="fixed inset-0 z-[90] flex items-center justify-center overflow-y-auto bg-slate-950/75 p-3 backdrop-blur-sm sm:p-6"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onCloseRef.current();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="onboarding-title"
        aria-describedby="onboarding-step-label"
        tabIndex={-1}
        className="hud-panel relative z-10 flex max-h-[90vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-accent-cyan/25 bg-surface-graphite/95 text-light shadow-[0_0_70px_-15px_rgba(34,211,238,0.4)] backdrop-blur-xl focus:outline-none"
      >
        <div
          className="hud-grid pointer-events-none absolute inset-0 opacity-40"
          aria-hidden="true"
        />
        <div
          className="pointer-events-none absolute inset-x-0 top-0 h-px bg-gradient-to-r from-transparent via-accent-cyan/70 to-transparent"
          aria-hidden="true"
        />

        <header className="relative z-10 flex items-start justify-between gap-4 border-b border-surface-panel/80 px-5 py-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-3">
            <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-accent-cyan/30 bg-accent-cyan/10 text-accent-cyan">
              <HeaderIcon className="h-5 w-5" aria-hidden="true" />
            </div>
            <div className="min-w-0">
              <p
                id="onboarding-step-label"
                aria-live="polite"
                className="text-[10px] font-semibold uppercase tracking-[0.22em] text-accent-cyan/85"
              >
                JARVIS guide · Step {step + 1} of {STEPS.length}
              </p>
              <h2
                id="onboarding-title"
                className="mt-0.5 truncate text-base font-semibold text-light sm:text-lg"
              >
                {currentStep.title}
              </h2>
            </div>
          </div>
          <button
            ref={closeRef}
            type="button"
            onClick={() => onCloseRef.current()}
            aria-label="Close tour"
            title="Close"
            className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-transparent text-status-idle transition-colors hover:border-surface-panel hover:bg-surface-panel/50 hover:text-light focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        <div
          ref={contentRef}
          className="scrollbar-thin relative z-10 max-h-[58vh] overflow-y-auto px-5 py-5 sm:px-6"
        >
          {step === 0 ? (
            <div className="space-y-4">
              <div className="flex flex-col items-center text-center">
                <div className="relative mb-3 flex h-16 w-16 items-center justify-center rounded-2xl border border-accent-cyan/30 bg-gradient-to-br from-accent-cyan/20 via-accent-blue/10 to-transparent text-accent-cyan shadow-[0_0_35px_-8px_rgba(34,211,238,0.55)]">
                  <Sparkles className="h-7 w-7" aria-hidden="true" />
                </div>
                <p className="max-w-lg text-sm leading-relaxed text-light/85">
                  JARVIS can now run desktop command scripts, show on-screen
                  guides, remember the things you teach it, and pause whenever a
                  step deserves a second look.
                </p>
              </div>
              <div className="grid gap-2.5 sm:grid-cols-3">
                <FeatureCard icon={HardDrive} title="Stays on this PC">
                  Bookmarks, notes, preferences and timing logs are stored
                  locally in your JARVIS data folder — not in the cloud.
                </FeatureCard>
                <FeatureCard icon={ShieldCheck} title="You stay in control">
                  Risky steps pause for confirmation, and every run is easy to
                  cancel before anything happens.
                </FeatureCard>
                <FeatureCard icon={Eye} title="Transparent by design">
                  Each command line reports whether it was planned, annotated,
                  skipped, blocked, or actually executed.
                </FeatureCard>
              </div>
            </div>
          ) : null}

          {step === 1 ? (
            <div className="space-y-4">
              <p className="text-sm leading-relaxed text-light/85">
                Pick how much freedom JARVIS has right now. The current mode is
                shown in the header — you can switch at any time.
              </p>
              <div className="grid gap-2.5 sm:grid-cols-2">
                {MODE_ORDER.map((key) => {
                  const meta = MODE_META[key];
                  const styles = MODE_STYLES[key];
                  const Icon = MODE_ICONS[key];
                  return (
                    <div
                      key={key}
                      className={`rounded-xl border p-3.5 transition-colors ${styles.card}`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2.5">
                          <span
                            className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border ${styles.icon}`}
                          >
                            <Icon className="h-4 w-4" aria-hidden="true" />
                          </span>
                          <h3 className="text-sm font-semibold text-light">
                            {meta.label}
                          </h3>
                        </div>
                        <div className="flex shrink-0 items-center gap-1.5">
                          {mode === key ? (
                            <span
                              className="inline-flex items-center gap-1 rounded-full border border-accent-cyan/40 bg-accent-cyan/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-accent-cyan"
                              title="Currently active mode"
                            >
                              Active
                            </span>
                          ) : null}
                          {key === "dry_run" ? (
                            <span
                              className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${styles.tag}`}
                            >
                              Default
                            </span>
                          ) : null}
                        </div>
                      </div>
                      <p className="mt-2.5 text-xs leading-relaxed text-status-idle">
                        {meta.description}
                      </p>
                    </div>
                  );
                })}
              </div>
              <p className="flex items-start gap-2 rounded-lg border border-surface-panel/70 bg-surface-deep/35 px-3 py-2 text-xs leading-relaxed text-status-idle">
                <Info
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 text-accent-cyan"
                  aria-hidden="true"
                />
                Not sure yet? Keep the default dry-run — JARVIS plans each line
                and tells you what it would do without touching anything.
              </p>
            </div>
          ) : null}

          {step === 2 ? (
            <div className="space-y-3">
              <p className="text-sm leading-relaxed text-light/85">
                Every action is checked by a safety gate before it can run. The
                gate is part of the backend — not just a UI hint.
              </p>
              <ul className="space-y-2">
                <SafetyRow icon={ShieldCheck} title="Risky steps ask first">
                  Window-level shortcuts, closing apps, and clicks near
                  sensitive targets pause the script and show a confirmation
                  pill with a countdown. Approve to continue or cancel to stop
                  with nothing else run.
                </SafetyRow>
                <SafetyRow icon={Lock} title="Sensitive fields stay off-limits">
                  Typing into, inspecting, or copying from password, token, PIN,
                  or other secure fields is blocked outright — never queued for
                  confirmation.
                </SafetyRow>
                <SafetyRow icon={Ban} title="Dangerous commands are denied">
                  Script-style links and system interrupt shortcuts are refused
                  by the gate before any backend is called.
                </SafetyRow>
                <SafetyRow icon={Clock} title="Approvals expire automatically">
                  A pending confirmation times out after a short window, so a
                  forgotten prompt can never execute later.
                </SafetyRow>
              </ul>
              <div className="flex items-start gap-2 rounded-lg border border-status-warn/25 bg-status-warn/5 px-3 py-2 text-xs leading-relaxed text-status-warn">
                <TriangleAlert
                  className="mt-0.5 h-3.5 w-3.5 shrink-0"
                  aria-hidden="true"
                />
                Press Escape or choose Cancel on the confirmation pill whenever
                you change your mind.
              </div>
            </div>
          ) : null}

          {step === 3 ? (
            <div className="space-y-4">
              <p className="text-sm leading-relaxed text-light/85">
                Teach JARVIS the names and phrases you actually use. Add them
                here or just ask in conversation — JARVIS will remember them in
                your local user data.
              </p>
              <div className="grid gap-2.5 sm:grid-cols-2">
                <DataChip
                  icon={Bookmark}
                  title="Bookmarks"
                  hint="Favourite sites with the aliases you say out loud."
                />
                <DataChip
                  icon={Keyboard}
                  title="Shortcuts"
                  hint="Your own phrases mapped to a key combination or action."
                />
                <DataChip
                  icon={AppWindow}
                  title="Apps"
                  hint="Launch targets for the programs you use most."
                />
                <DataChip
                  icon={StickyNote}
                  title="App notes"
                  hint="Short context notes per app, like where files live."
                />
                <DataChip
                  icon={SlidersHorizontal}
                  title="Preferences"
                  hint="Simple key/value settings JARVIS should keep in mind."
                />
                <div className="flex items-start gap-2.5 rounded-xl border border-accent-cyan/25 bg-accent-cyan/[0.06] px-3 py-2.5">
                  <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-accent-cyan/25 bg-accent-cyan/10 text-accent-cyan">
                    <Bookmark className="h-3.5 w-3.5" aria-hidden="true" />
                  </span>
                  <div className="min-w-0">
                    <p className="text-xs font-semibold text-light">
                      Where to manage it
                    </p>
                    <p className="mt-0.5 text-[11px] leading-relaxed text-status-idle">
                      Open Settings → User data to add, edit or remove anything
                      at any time.
                    </p>
                  </div>
                </div>
              </div>
              <p className="text-xs leading-relaxed text-status-idle">
                Nothing is pre-filled with built-in app or site lists — what you
                add here is what JARVIS knows.
              </p>
            </div>
          ) : null}

          {step === 4 ? (
            <div className="space-y-4">
              <p className="text-sm leading-relaxed text-light/85">
                Try a tiny script. It only draws a point label and records a
                spoken line — it never moves your mouse, types, or opens
                anything, in any mode.
              </p>
              <div className="overflow-hidden rounded-xl border border-surface-panel/80 bg-surface-deep/70">
                <div className="flex items-center justify-between gap-2 border-b border-surface-panel/70 px-3.5 py-2">
                  <span className="flex items-center gap-2 text-[11px] font-medium uppercase tracking-wider text-status-idle">
                    <span className="h-1.5 w-1.5 rounded-full bg-accent-cyan" />
                    Safe demo script
                  </span>
                  <span
                    className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${modeTag}`}
                    title="Current act mode"
                  >
                    Mode: {modeMeta.label}
                  </span>
                </div>
                <ol className="space-y-1 px-3.5 py-3 font-mono text-xs text-light/90">
                  {DEMO_SCRIPT.split("\n").map((line, index) => (
                    <li key={line} className="flex gap-3">
                      <span className="w-3 shrink-0 select-none text-right text-status-idle/70">
                        {index + 1}
                      </span>
                      <code className="whitespace-pre-wrap break-all">
                        {line}
                      </code>
                    </li>
                  ))}
                </ol>
              </div>

              <div className="flex flex-wrap items-center gap-3">
                <Button
                  type="button"
                  variant="primary"
                  size="sm"
                  onClick={() => void handleDemo()}
                  disabled={demoRunning}
                  isLoading={demoRunning}
                >
                  {!demoRunning ? (
                    <Play className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                  ) : null}
                  {demoRunning
                    ? "Running demo…"
                    : demoOutcomes
                      ? "Run demo again"
                      : "Run safe demo"}
                </Button>
                <span className="text-[11px] leading-relaxed text-status-idle">
                  Uses the same script runner as JARVIS — nothing leaves this
                  window.
                </span>
              </div>

              {demoError ? (
                <div
                  role="alert"
                  className="flex items-start gap-2 rounded-lg border border-status-error/30 bg-status-error/10 px-3 py-2 text-xs text-status-error"
                >
                  <TriangleAlert
                    className="mt-0.5 h-3.5 w-3.5 shrink-0"
                    aria-hidden="true"
                  />
                  <span className="leading-relaxed">{demoError}</span>
                </div>
              ) : null}

              {demoOutcomes ? (
                <div
                  role="status"
                  aria-live="polite"
                  className="rounded-xl border border-status-ok/25 bg-status-ok/[0.04] px-3.5 py-3"
                >
                  <div className="flex items-center gap-2 text-xs font-semibold text-light">
                    <CheckCircle2
                      className="h-4 w-4 text-status-ok"
                      aria-hidden="true"
                    />
                    Demo result
                    <span className="font-normal text-status-idle">
                      {demoOutcomes.length}{" "}
                      {demoOutcomes.length === 1 ? "line" : "lines"}
                    </span>
                  </div>
                  {demoOutcomes.length === 0 ? (
                    <p className="mt-2 text-xs leading-relaxed text-status-idle">
                      The script returned no lines. Make sure the sidecar is
                      connected, then try again.
                    </p>
                  ) : (
                    <ul className="mt-2 space-y-1.5">
                      {demoOutcomes.map((outcome, index) => (
                        <li
                          key={`${outcome.line}-${index}`}
                          className="flex items-start gap-2.5 rounded-lg border border-surface-panel/60 bg-surface-deep/45 px-2.5 py-2"
                        >
                          <span className="mt-0.5">
                            <OutcomeIcon status={outcome.status} />
                          </span>
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <code className="rounded bg-surface-deep px-1.5 py-0.5 font-mono text-[11px] text-light/90">
                                {outcome.raw || outcome.verb}
                              </code>
                              <span className="text-[10px] font-semibold uppercase tracking-wide text-status-idle">
                                {outcomeLabel(outcome.status)}
                              </span>
                            </div>
                            {outcome.message ? (
                              <p className="mt-1 break-words text-[11px] leading-relaxed text-status-idle">
                                {outcome.message}
                              </p>
                            ) : null}
                          </div>
                        </li>
                      ))}
                    </ul>
                  )}
                  {demoSpoken.length > 0 ? (
                    <p className="mt-2 text-[11px] leading-relaxed text-status-idle">
                      Spoken line:{" "}
                      <span className="text-light/85">
                        “{demoSpoken.join(" · ")}”
                      </span>
                    </p>
                  ) : null}
                </div>
              ) : null}

              <p className="flex items-start gap-2 text-xs leading-relaxed text-status-idle">
                <Sparkles
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 text-accent-cyan"
                  aria-hidden="true"
                />
                That's it — you can replay this tour from the guide button or
                the Settings screen whenever you like.
              </p>
            </div>
          ) : null}
        </div>

        <footer className="relative z-10 flex flex-wrap items-center justify-between gap-3 border-t border-surface-panel/80 bg-surface-deep/55 px-5 py-3.5 sm:px-6">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => goTo(step - 1)}
            disabled={step === 0}
            aria-label="Previous step"
          >
            <ChevronLeft className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
            Back
          </Button>

          <div
            className="flex items-center gap-0.5"
            role="group"
            aria-label="Tour progress"
          >
            {STEPS.map((item, index) => {
              const active = index === step;
              const done = index < step;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => goTo(index)}
                  aria-label={`Go to step ${index + 1}: ${item.title}`}
                  aria-current={active ? "step" : undefined}
                  title={item.title}
                  className="group flex h-7 w-7 items-center justify-center rounded-full focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan"
                >
                  <span
                    className={`block h-2 rounded-full transition-all duration-200 ${
                      active
                        ? "w-5 bg-accent-cyan shadow-[0_0_8px_rgba(34,211,238,0.65)]"
                        : done
                          ? "w-2 bg-accent-cyan/55 group-hover:bg-accent-cyan/80"
                          : "w-2 bg-surface-panel group-hover:bg-status-idle/70"
                    }`}
                  />
                </button>
              );
            })}
          </div>

          {isLastStep ? (
            <Button
              type="button"
              variant="primary"
              size="sm"
              onClick={() => onCloseRef.current()}
            >
              <Check className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
              Finish
            </Button>
          ) : (
            <Button
              type="button"
              variant="primary"
              size="sm"
              onClick={() => goTo(step + 1)}
            >
              Next
              <ChevronRight className="ml-1 h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          )}
        </footer>
      </div>
    </div>
  );
}
