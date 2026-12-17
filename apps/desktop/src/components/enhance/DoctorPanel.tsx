import { useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  CircleHelp,
  Info,
  Lightbulb,
  Loader2,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Stethoscope,
  XCircle,
} from "lucide-react";
import { Button } from "../common/Button";
import { useActStore } from "../../stores/act";

type Tone = "ok" | "warn" | "fail" | "idle";

const TONE_STYLES: Record<
  Tone,
  { text: string; border: string; bg: string; dot: string }
> = {
  ok: {
    text: "text-status-ok",
    border: "border-status-ok/30",
    bg: "bg-status-ok/10",
    dot: "bg-status-ok",
  },
  warn: {
    text: "text-status-warn",
    border: "border-status-warn/30",
    bg: "bg-status-warn/10",
    dot: "bg-status-warn",
  },
  fail: {
    text: "text-status-error",
    border: "border-status-error/30",
    bg: "bg-status-error/10",
    dot: "bg-status-error",
  },
  idle: {
    text: "text-status-idle",
    border: "border-surface-panel",
    bg: "bg-surface-panel/30",
    dot: "bg-status-idle",
  },
};

function normalizeStatus(status: string): "ok" | "warn" | "fail" | "idle" {
  if (status === "ok" || status === "warn" || status === "fail") return status;
  return "idle";
}

function statusLabel(tone: Tone): string {
  switch (tone) {
    case "ok":
      return "Pass";
    case "warn":
      return "Warning";
    case "fail":
      return "Failed";
    default:
      return "Unknown";
  }
}

function StatusIcon({ tone, className }: { tone: Tone; className?: string }) {
  const shared = className ?? "h-4 w-4";
  switch (tone) {
    case "ok":
      return <CheckCircle2 className={shared} aria-hidden="true" />;
    case "warn":
      return <AlertTriangle className={shared} aria-hidden="true" />;
    case "fail":
      return <XCircle className={shared} aria-hidden="true" />;
    default:
      return <CircleHelp className={shared} aria-hidden="true" />;
  }
}

function formatTimestamp(iso: string | undefined): string {
  if (!iso) return "just now";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "medium",
  });
}

export function DoctorPanel({ className = "" }: { className?: string }) {
  const doctor = useActStore((s) => s.doctor);
  const baseUrl = useActStore((s) => s.baseUrl);
  const storeError = useActStore((s) => s.error);
  const refreshDoctor = useActStore((s) => s.refreshDoctor);

  const [running, setRunning] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [hasRunHere, setHasRunHere] = useState(false);

  useEffect(() => {
    // Wait for connection config so mounting before the sidecar is connected
    // does not show a premature error; retry when the base URL arrives.
    if (doctor || !baseUrl) return;
    let cancelled = false;
    setRunning(true);
    void (async () => {
      try {
        await refreshDoctor();
      } catch {
        // The store surfaces failures through `error`.
      } finally {
        if (!cancelled) {
          setRunning(false);
          setHasRunHere(true);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [baseUrl, doctor, refreshDoctor]);

  const runDiagnostics = async () => {
    setRunning(true);
    setLocalError(null);
    try {
      await refreshDoctor();
      const after = useActStore.getState();
      if (after.error) setLocalError(after.error);
      setHasRunHere(true);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : String(err));
      setHasRunHere(true);
    } finally {
      setRunning(false);
    }
  };

  const checks = doctor?.checks ?? [];
  const okCount = checks.filter(
    (c) => normalizeStatus(c.status) === "ok",
  ).length;
  const warnCount = checks.filter(
    (c) => normalizeStatus(c.status) === "warn",
  ).length;
  const failCount = checks.filter(
    (c) => normalizeStatus(c.status) === "fail",
  ).length;
  const healthy = doctor?.healthy ?? (failCount === 0 && checks.length > 0);
  const overallTone: Tone = healthy
    ? warnCount > 0
      ? "warn"
      : "ok"
    : checks.length === 0
      ? "idle"
      : "fail";

  const errorText = localError ?? storeError;
  const initialLoading = running && !doctor;

  return (
    <section
      className={`panel hud-panel overflow-hidden ${className}`}
      aria-labelledby="doctor-panel-title"
    >
      <header className="flex flex-wrap items-start justify-between gap-3 border-b border-surface-panel px-4 py-3.5">
        <div className="flex min-w-0 items-start gap-3">
          <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-accent-cyan/30 bg-accent-cyan/10 text-accent-cyan">
            <Stethoscope className="h-4 w-4" aria-hidden="true" />
          </div>
          <div className="min-w-0">
            <h2
              id="doctor-panel-title"
              className="text-sm font-semibold tracking-wide text-light"
            >
              System diagnostics
            </h2>
            <p className="mt-0.5 text-xs leading-relaxed text-status-idle">
              A quick self-check of the local sidecar, storage and optional
              features.
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {doctor ? (
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-semibold ${TONE_STYLES[overallTone].border} ${TONE_STYLES[overallTone].bg} ${TONE_STYLES[overallTone].text}`}
              role="status"
            >
              <StatusIcon tone={overallTone} className="h-3.5 w-3.5" />
              {healthy
                ? warnCount > 0
                  ? `Healthy · ${warnCount} warning${warnCount === 1 ? "" : "s"}`
                  : "Healthy"
                : "Needs attention"}
            </span>
          ) : null}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => void runDiagnostics()}
            disabled={running}
            aria-label={doctor ? "Re-run diagnostics" : "Run diagnostics"}
          >
            <RefreshCw
              className={`mr-1.5 h-3.5 w-3.5 ${running ? "animate-spin" : ""}`}
              aria-hidden="true"
            />
            {running ? "Checking…" : doctor ? "Re-run" : "Run diagnostics"}
          </Button>
        </div>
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
            className="space-y-2"
            role="status"
            aria-live="polite"
            aria-label="Running diagnostics"
          >
            <div className="flex items-center gap-2 px-1 pb-1 text-xs text-status-idle">
              <Loader2
                className="h-3.5 w-3.5 animate-spin text-accent-cyan"
                aria-hidden="true"
              />
              Running diagnostics…
            </div>
            {[0, 1, 2, 3].map((index) => (
              <div
                key={index}
                className="flex items-center gap-3 rounded-xl border border-surface-panel/60 bg-surface-deep/30 px-3 py-3"
              >
                <div className="h-5 w-5 animate-pulse rounded-full bg-surface-panel/60" />
                <div className="flex-1 space-y-1.5">
                  <div className="h-3 w-1/3 animate-pulse rounded bg-surface-panel/60" />
                  <div className="h-2.5 w-2/3 animate-pulse rounded bg-surface-panel/40" />
                </div>
              </div>
            ))}
          </div>
        ) : !doctor ? (
          <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-surface-panel/80 bg-surface-deep/40 px-4 py-10 text-center">
            <div className="mb-3 flex h-11 w-11 items-center justify-center rounded-full border border-accent-cyan/30 bg-accent-cyan/10 text-accent-cyan">
              <Stethoscope className="h-5 w-5" aria-hidden="true" />
            </div>
            <p className="text-sm font-medium text-light">
              {hasRunHere
                ? "No diagnostics report yet"
                : "Check how JARVIS is doing"}
            </p>
            <p className="mt-1 max-w-sm text-xs leading-relaxed text-status-idle">
              Runs in a moment and checks Python, PowerShell, local storage and
              configuration. Nothing is changed.
            </p>
            <Button
              type="button"
              variant="primary"
              size="sm"
              className="mt-4"
              onClick={() => void runDiagnostics()}
              disabled={running}
              isLoading={running}
            >
              {running ? "Checking…" : "Run diagnostics"}
            </Button>
          </div>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border border-surface-panel/80 bg-surface-deep/40 px-3.5 py-3 text-xs">
              <span
                className={`flex items-center gap-2 font-medium ${TONE_STYLES[overallTone].text}`}
              >
                {overallTone === "ok" ? (
                  <ShieldCheck className="h-4 w-4" aria-hidden="true" />
                ) : overallTone === "fail" ? (
                  <ShieldAlert className="h-4 w-4" aria-hidden="true" />
                ) : (
                  <AlertTriangle className="h-4 w-4" aria-hidden="true" />
                )}
                {overallTone === "ok"
                  ? "Everything looks good"
                  : overallTone === "warn"
                    ? "Working, with some optional items missing"
                    : "Some checks failed — see hints below"}
              </span>
              <span className="flex flex-wrap items-center gap-3 text-status-idle">
                <span className="inline-flex items-center gap-1.5">
                  <span className="h-1.5 w-1.5 rounded-full bg-status-ok" />
                  {okCount} passed
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span className="h-1.5 w-1.5 rounded-full bg-status-warn" />
                  {warnCount} warning{warnCount === 1 ? "" : "s"}
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span className="h-1.5 w-1.5 rounded-full bg-status-error" />
                  {failCount} failed
                </span>
              </span>
            </div>

            <ul className="space-y-2" aria-label="Diagnostic checks">
              {checks.map((check) => {
                const tone = normalizeStatus(check.status);
                const style = TONE_STYLES[tone];
                const fix =
                  typeof check.fix === "string" ? check.fix.trim() : "";
                const detail =
                  typeof check.detail === "string" ? check.detail.trim() : "";
                return (
                  <li
                    key={check.id}
                    className={`rounded-xl border bg-surface-graphite/60 px-3.5 py-3 ${style.border}`}
                  >
                    <div className="flex items-start gap-3">
                      <span
                        className={`mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full ${style.bg} ${style.text}`}
                      >
                        <StatusIcon tone={tone} />
                      </span>
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
                            <span className="text-sm font-medium text-light">
                              {check.label || check.id}
                            </span>
                            <code className="rounded bg-surface-deep/70 px-1.5 py-0.5 font-mono text-[10px] text-status-idle">
                              {check.id}
                            </code>
                          </div>
                          <span
                            className={`inline-flex shrink-0 items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${style.border} ${style.bg} ${style.text}`}
                          >
                            {statusLabel(tone)}
                          </span>
                        </div>
                        {detail ? (
                          <p className="break-words text-xs leading-relaxed text-light/75">
                            {detail}
                          </p>
                        ) : null}
                        {fix ? (
                          <div
                            className={`mt-1.5 flex items-start gap-2 rounded-lg border px-2.5 py-1.5 text-xs leading-relaxed ${
                              tone === "fail"
                                ? "border-status-error/25 bg-status-error/5 text-status-error/90"
                                : "border-status-warn/25 bg-status-warn/5 text-status-warn"
                            }`}
                          >
                            <Lightbulb
                              className="mt-0.5 h-3.5 w-3.5 shrink-0"
                              aria-hidden="true"
                            />
                            <span className="min-w-0 break-words">
                              <span className="font-semibold">Fix: </span>
                              {fix}
                            </span>
                          </div>
                        ) : null}
                      </div>
                    </div>
                  </li>
                );
              })}
            </ul>

            {checks.length === 0 ? (
              <div className="flex items-start gap-2 rounded-xl border border-surface-panel/80 bg-surface-deep/40 px-3.5 py-3 text-xs text-status-idle">
                <Info
                  className="mt-0.5 h-3.5 w-3.5 shrink-0"
                  aria-hidden="true"
                />
                <span>
                  The report came back without individual checks. Try re-running
                  diagnostics.
                </span>
              </div>
            ) : null}

            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-surface-panel/70 pt-3 text-[11px] text-status-idle">
              <span>
                Last run {formatTimestamp(doctor.generated_at)}
                {doctor.platform ? ` · ${doctor.platform}` : ""}
              </span>
              <span>Read-only check · results are not stored</span>
            </div>
          </>
        )}
      </div>
    </section>
  );
}
