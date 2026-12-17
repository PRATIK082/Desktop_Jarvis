import { useEffect, useMemo, useRef, useState } from "react";
import { Check, Loader2, ShieldAlert, X } from "lucide-react";
import { useActStore } from "../../stores/act";
import { formatRemaining } from "./format";

const TICK_MS = 100;
const URGENT_REMAINING_MS = 5_000;

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    target.isContentEditable
  );
}

/**
 * Top-center alert dialog shown while a script step is waiting for the user
 * to approve a guarded action. Counts down against `expires_at`, expires the
 * pending confirmation automatically, and supports Enter (approve) / Escape
 * (cancel) shortcuts.
 */
export function ConfirmationPill() {
  const pending = useActStore((state) => state.pending);
  const confirm = useActStore((state) => state.confirm);
  const expireIfNeeded = useActStore((state) => state.expireIfNeeded);
  const loading = useActStore((state) => state.loading);
  const [now, setNow] = useState(() => Date.now());
  const pillRef = useRef<HTMLDivElement | null>(null);
  const pendingId = pending?.id ?? null;

  useEffect(() => {
    if (!pendingId) return;
    const tick = () => {
      const current = Date.now();
      setNow(current);
      expireIfNeeded(current);
    };
    tick();
    const id = window.setInterval(tick, TICK_MS);
    return () => window.clearInterval(id);
  }, [pendingId, expireIfNeeded]);

  // Move keyboard focus to the dialog when a new confirmation arrives so
  // Enter/Escape work immediately without stealing focus from the page.
  useEffect(() => {
    if (!pendingId) return;
    const node = pillRef.current;
    if (!node) return;
    if (!node.contains(document.activeElement)) {
      node.focus({ preventScroll: true });
    }
  }, [pendingId]);

  useEffect(() => {
    if (!pendingId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.isComposing) return;
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        if (!loading) void confirm(false);
        return;
      }
      if (event.key === "Enter") {
        // Never approve a guarded action while the user is typing in the
        // chat composer or another form field: Enter there is unrelated.
        if (
          isEditableTarget(event.target) ||
          isEditableTarget(document.activeElement)
        ) {
          return;
        }
        const active = document.activeElement;
        const insideDialog =
          active instanceof HTMLElement && pillRef.current?.contains(active);
        // Let a focused button inside the dialog handle its own Enter press.
        if (insideDialog && active.tagName === "BUTTON") return;
        event.preventDefault();
        if (!loading) void confirm(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [pendingId, confirm, loading]);

  const ttlMs = useMemo(() => {
    if (!pending) return 0;
    if (Number.isFinite(pending.ttl_s) && pending.ttl_s > 0) {
      return pending.ttl_s * 1000;
    }
    return 30_000;
  }, [pending]);

  if (!pending) return null;

  const expiresAtMs = Number.isFinite(pending.expires_at)
    ? pending.expires_at * 1000
    : 0;
  const totalMs = Math.max(1, ttlMs);
  // Clamp to the TTL so the stale initial `now` state cannot briefly show a
  // remaining time longer than the confirmation window.
  const remainingMs = Math.max(0, Math.min(totalMs, expiresAtMs - now));
  const fraction = Math.min(1, Math.max(0, remainingMs / totalMs));
  const urgent = remainingMs <= URGENT_REMAINING_MS || fraction <= 0.25;
  const percent = Math.round(fraction * 100);

  const runAction = (approve: boolean) => {
    if (loading) return;
    void confirm(approve);
  };

  return (
    <div className="pointer-events-none fixed inset-x-0 top-4 z-[70] flex justify-center px-3">
      <div
        ref={pillRef}
        role="alertdialog"
        aria-modal="false"
        aria-labelledby="confirmation-pill-title"
        aria-describedby="confirmation-pill-detail"
        aria-live="assertive"
        tabIndex={-1}
        data-urgent={urgent ? "true" : "false"}
        className={`confirmation-pill pointer-events-auto w-full max-w-2xl px-4 py-3 outline-none sm:px-5 ${
          urgent ? "confirmation-urgent" : ""
        }`}
      >
        <div className="flex items-start gap-3">
          <span
            className="mt-0.5 grid h-8 w-8 flex-none place-items-center rounded-full border border-amber-300/40 bg-amber-400/10 text-amber-300"
            aria-hidden="true"
          >
            <ShieldAlert className="h-4 w-4" />
          </span>

          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span
                id="confirmation-pill-title"
                className="text-[11px] font-semibold uppercase tracking-[0.14em] text-amber-200/90"
              >
                Confirmation needed
              </span>
              <span
                className="confirmation-countdown text-xs font-semibold"
                aria-label={`${formatRemaining(remainingMs)} remaining`}
              >
                {formatRemaining(remainingMs)}
              </span>
            </div>

            <div id="confirmation-pill-detail" className="mt-0.5">
              <p className="confirmation-command">
                {pending.command_raw || "Guarded step"}
              </p>
              {pending.reason ? (
                <p className="confirmation-reason mt-0.5">{pending.reason}</p>
              ) : null}
            </div>

            <div
              className="confirmation-progress mt-2"
              role="progressbar"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={percent}
              aria-label="Time remaining to confirm"
            >
              <div
                className="confirmation-progress-fill"
                style={{ width: `${percent}%` }}
              />
            </div>
          </div>

          <div className="flex flex-none items-center gap-2 self-center">
            <button
              type="button"
              className="confirmation-action confirmation-action-cancel"
              onClick={() => runAction(false)}
              disabled={loading}
              title="Cancel (Esc)"
              aria-label="Cancel action"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Cancel</span>
            </button>
            <button
              type="button"
              className="confirmation-action confirmation-action-confirm disabled:opacity-60"
              onClick={() => runAction(true)}
              disabled={loading}
              title="Run now (Enter)"
              aria-label="Run action now"
            >
              {loading ? (
                <Loader2
                  className="h-3.5 w-3.5 animate-spin"
                  aria-hidden="true"
                />
              ) : (
                <Check className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              <span>Now</span>
            </button>
          </div>
        </div>
        <p className="sr-only">Press Enter to run now, or Escape to cancel.</p>
      </div>
    </div>
  );
}
