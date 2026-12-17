import { useState } from "react";
import {
  AppWindow,
  FlaskConical,
  Loader2,
  MousePointerClick,
  PenTool,
  type LucideIcon,
} from "lucide-react";
import type { ActMode } from "../../../../../packages/contracts/src/index.ts";
import { useActStore } from "../../stores/act";
import { MODE_META, MODE_ORDER } from "./format";

const MODE_ICONS: Record<ActMode, LucideIcon> = {
  dry_run: FlaskConical,
  background: AppWindow,
  drive: MousePointerClick,
  guide: PenTool,
};

export interface ModeSwitcherProps {
  compact?: boolean;
  className?: string;
}

/**
 * Four-way segmented control for the desktop-action mode. The active segment
 * announces its state through `aria-pressed` and a tooltip carries the full
 * description; non-compact layouts repeat the active description underneath.
 */
export function ModeSwitcher({
  compact = false,
  className = "",
}: ModeSwitcherProps) {
  const mode = useActStore((state) => state.mode);
  const setMode = useActStore((state) => state.setMode);
  const [switching, setSwitching] = useState<ActMode | null>(null);

  const activeMeta = MODE_META[mode] ?? MODE_META.dry_run;

  const handleSelect = async (next: ActMode) => {
    if (next === mode && switching === null) return;
    setSwitching(next);
    try {
      await setMode(next);
    } finally {
      setSwitching(null);
    }
  };

  return (
    <div className={`flex flex-col gap-1.5 ${className}`}>
      <div
        role="group"
        aria-label="Desktop action mode"
        className={`mode-switcher ${compact ? "mode-switcher-compact" : ""}`}
      >
        {MODE_ORDER.map((key) => {
          const meta = MODE_META[key];
          const Icon = MODE_ICONS[key];
          const active = key === mode;
          const busy = switching === key;
          return (
            <button
              key={key}
              type="button"
              aria-pressed={active}
              aria-busy={busy || undefined}
              aria-label={`${meta.label}: ${meta.description}`}
              title={`${meta.label} — ${meta.description}`}
              onClick={() => void handleSelect(key)}
              className={`mode-segment inline-flex items-center gap-1.5 ${
                compact ? "px-2 py-1" : "px-3 py-1.5"
              } ${active ? "mode-segment-active" : ""}`}
            >
              {busy ? (
                <Loader2
                  className="h-3.5 w-3.5 animate-spin"
                  aria-hidden="true"
                />
              ) : (
                <Icon
                  className="h-3.5 w-3.5"
                  style={{ color: active ? meta.color : undefined }}
                  aria-hidden="true"
                />
              )}
              <span>{compact ? meta.short : meta.label}</span>
            </button>
          );
        })}
      </div>
      {!compact ? (
        <p className="flex items-center gap-1.5 text-xs text-status-idle">
          <span
            className="inline-block h-1.5 w-1.5 rounded-full"
            style={{ backgroundColor: activeMeta.color }}
            aria-hidden="true"
          />
          <span>{activeMeta.description}</span>
        </p>
      ) : null}
    </div>
  );
}
