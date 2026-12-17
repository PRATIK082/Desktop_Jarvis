// Pure presentation helpers for the enhanced desktop-action ("act") UI.
// Kept free of React/store imports so they can be unit-tested directly.

import type {
  ActMode,
  Annotation,
} from "../../../../../packages/contracts/src/index.ts";

export interface ModeMeta {
  label: string;
  short: string;
  description: string;
  /** CSS color used for mode dots and accents inside SVG/canvas. */
  color: string;
}

/** Display order for the mode switcher and onboarding cards. */
export const MODE_ORDER: readonly ActMode[] = [
  "dry_run",
  "background",
  "drive",
  "guide",
];

export const MODE_META: Record<ActMode, ModeMeta> = {
  dry_run: {
    label: "Dry run",
    short: "Dry",
    description:
      "Plans every step and reports what would happen without touching the desktop.",
    color: "#38bdf8",
  },
  background: {
    label: "Background",
    short: "Back",
    description:
      "Runs keyboard and element actions while blocking pointer movement.",
    color: "#a78bfa",
  },
  drive: {
    label: "Drive",
    short: "Drive",
    description:
      "Executes pointer, keyboard and element actions on the desktop for real.",
    color: "#fbbf24",
  },
  guide: {
    label: "Guide",
    short: "Guide",
    description: "Draws annotations on screen only — it never clicks or types.",
    color: "#34d399",
  },
};

export function isActMode(value: unknown): value is ActMode {
  return (
    typeof value === "string" &&
    (MODE_ORDER as readonly string[]).includes(value)
  );
}

/**
 * Compact remaining-time label for countdowns.
 * Sub-second values keep one decimal ("0.4s"); values under ten seconds keep
 * one decimal only when needed ("1.2s", "4s"); longer values round up to whole
 * seconds ("12s") so a countdown never displays a misleading "0s" while live.
 */
export function formatRemaining(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0s";
  if (ms < 1000) {
    const tenths = Math.min(9, Math.max(1, Math.ceil(ms / 100)));
    return `${(tenths / 10).toFixed(1)}s`;
  }
  if (ms < 10_000) {
    const seconds = Math.round(ms / 100) / 10;
    return Number.isInteger(seconds) ? `${seconds}s` : `${seconds.toFixed(1)}s`;
  }
  return `${Math.ceil(ms / 1000)}s`;
}

/**
 * Human-readable duration for telemetry values (milliseconds).
 * Picks a unit that keeps small values precise and long values readable.
 */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0 ms";
  if (ms < 10) {
    const rounded = Math.round(ms * 10) / 10;
    return `${Number.isInteger(rounded) ? rounded.toFixed(0) : rounded.toFixed(1)} ms`;
  }
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) {
    const seconds = ms / 1000;
    const text =
      seconds >= 100
        ? seconds.toFixed(0)
        : seconds.toFixed(2).replace(/\.?0+$/, "");
    return `${text} s`;
  }
  const minutes = Math.floor(ms / 60_000);
  const seconds = Math.round((ms % 60_000) / 1000);
  if (seconds === 60) return `${minutes + 1}m 0s`;
  return `${minutes}m ${seconds}s`;
}

export const LIMIT_MIN = 1;
export const LIMIT_MAX = 500;
export const LIMIT_DEFAULT = 50;

/**
 * Clamp a "recent entries" limit to the range the sidecar accepts (1..500).
 * Non-finite input falls back to the default page size.
 */
export function clampLimit(limit: number): number {
  if (!Number.isFinite(limit)) return LIMIT_DEFAULT;
  return Math.min(LIMIT_MAX, Math.max(LIMIT_MIN, Math.round(limit)));
}

export type StatusTone = "ok" | "run" | "warn" | "err" | "idle" | "info";

const STATUS_TONES: Record<string, StatusTone> = {
  done: "ok",
  success: "ok",
  ok: "ok",
  completed: "ok",
  planned: "info",
  pending: "info",
  queued: "info",
  annotated: "run",
  running: "run",
  in_progress: "run",
  awaiting_confirmation: "warn",
  confirmation: "warn",
  skipped: "idle",
  blocked: "err",
  denied: "err",
  failed: "err",
  error: "err",
};

/** Map an outcome status string onto one of the shared visual tones. */
export function statusTone(status: string): StatusTone {
  const key = typeof status === "string" ? status.trim().toLowerCase() : "";
  return STATUS_TONES[key] ?? "idle";
}

export interface AnnotationBounds {
  width: number;
  height: number;
}

export interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

/**
 * Resolved, clamped geometry for one annotation in view coordinates.
 * `x/y/w/h` is always the bounding box (useful for view boxes and hit areas);
 * `cx/cy`, `x1/y1/x2/y2` and `r` expose the shape primitives.
 */
export interface AnnotationGeometry {
  kind: string;
  text: string;
  bounds: AnnotationBounds;
  x: number;
  y: number;
  w: number;
  h: number;
  cx: number;
  cy: number;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  r: number;
}

function finiteNumber(value: unknown, fallback = 0): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function normalizeBounds(
  bounds?: Partial<AnnotationBounds> | null,
): AnnotationBounds {
  const width = Math.max(1, finiteNumber(bounds?.width, 1000));
  const height = Math.max(1, finiteNumber(bounds?.height, 1000));
  return { width, height };
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

/** Estimated rendered width of a short label; capped so backdrops stay sane. */
export function estimateTextWidth(text: string, fontSize = 13): number {
  const length = typeof text === "string" ? text.length : 0;
  return clamp(Math.ceil(length * fontSize * 0.56), 10, 380);
}

export function annotationGeometry(
  annotation: Annotation,
  bounds?: Partial<AnnotationBounds> | null,
): AnnotationGeometry {
  const b = normalizeBounds(bounds);
  const rawX = finiteNumber(annotation?.x, 0);
  const rawY = finiteNumber(annotation?.y, 0);
  const rawW = Math.max(0, finiteNumber(annotation?.w, 0));
  const rawH = Math.max(0, finiteNumber(annotation?.h, 0));
  const clampX = (value: number) => clamp(value, 0, b.width);
  const clampY = (value: number) => clamp(value, 0, b.height);
  const kind =
    typeof annotation?.kind === "string"
      ? annotation.kind.trim().toLowerCase()
      : "";
  const text = typeof annotation?.text === "string" ? annotation.text : "";

  const cx0 = clampX(rawX);
  const cy0 = clampY(rawY);

  let x = cx0;
  let y = cy0;
  let w = rawW;
  let h = rawH;
  let cx = cx0;
  let cy = cy0;
  let r = 0;
  let x1 = cx0;
  let y1 = cy0;
  let x2 = cx0;
  let y2 = cy0;

  switch (kind) {
    case "point": {
      r = Math.max(0, finiteNumber(annotation?.r, 14));
      x = clampX(cx - r);
      y = clampY(cy - r);
      w = clampX(cx + r) - x;
      h = clampY(cy + r) - y;
      break;
    }
    case "circle": {
      r = Math.max(0, finiteNumber(annotation?.r, 24));
      x = clampX(cx - r);
      y = clampY(cy - r);
      w = clampX(cx + r) - x;
      h = clampY(cy + r) - y;
      break;
    }
    case "arrow": {
      x1 = clampX(rawX);
      y1 = clampY(rawY);
      x2 = clampX(finiteNumber(annotation?.x2, x1));
      y2 = clampY(finiteNumber(annotation?.y2, y1));
      x = Math.min(x1, x2);
      y = Math.min(y1, y2);
      w = Math.abs(x2 - x1);
      h = Math.abs(y2 - y1);
      cx = (x1 + x2) / 2;
      cy = (y1 + y2) / 2;
      break;
    }
    case "step": {
      const hasPoint =
        annotation?.x !== null &&
        annotation?.x !== undefined &&
        annotation?.y !== null &&
        annotation?.y !== undefined;
      cx = hasPoint ? cx0 : b.width * 0.5;
      cy = hasPoint ? cy0 : b.height * 0.84;
      r = 15;
      x = clampX(cx - r);
      y = clampY(cy - r);
      w = clampX(cx + r) - x;
      h = clampY(cy + r) - y;
      x1 = cx;
      y1 = cy;
      x2 = cx;
      y2 = cy;
      break;
    }
    case "label": {
      cx = cx0;
      cy = cy0;
      x = clampX(cx);
      y = clampY(cy - 18);
      w = 0;
      h = clampY(cy) - y;
      x1 = cx;
      y1 = cy;
      x2 = cx;
      y2 = cy;
      break;
    }
    case "box":
    case "highlight":
    case "ellipse":
    default: {
      x = clampX(rawX);
      y = clampY(rawY);
      w = Math.min(rawW, b.width - x);
      h = Math.min(rawH, b.height - y);
      cx = x + w / 2;
      cy = y + h / 2;
      x1 = x;
      y1 = y;
      x2 = x + w;
      y2 = y + h;
      break;
    }
  }

  return { kind, text, bounds: b, x, y, w, h, cx, cy, x1, y1, x2, y2, r };
}

/** Tight bounding box for one annotation, clamped to the canvas bounds. */
export function annotationViewBox(
  annotation: Annotation,
  bounds?: Partial<AnnotationBounds> | null,
): Rect {
  const g = annotationGeometry(annotation, bounds);
  const b = g.bounds;
  let x = g.x;
  let y = g.y;
  let w = g.w;
  let h = g.h;

  if (g.kind === "label") {
    w = estimateTextWidth(g.text) + 20;
    h = 26;
    x = clamp(g.cx - 8, 0, Math.max(0, b.width - 1));
    y = clamp(g.cy - 20, 0, Math.max(0, b.height - 1));
  } else if (g.kind === "step") {
    w = 34 + estimateTextWidth(g.text) + 12;
    h = 34;
    x = clamp(g.cx - 18, 0, Math.max(0, b.width - 1));
    y = clamp(g.cy - 17, 0, Math.max(0, b.height - 1));
  }

  w = Math.min(w, Math.max(0, b.width - x));
  h = Math.min(h, Math.max(0, b.height - y));
  return { x, y, w, h };
}

const NAMED_COLORS: Record<string, string> = {
  accent: "rgb(var(--accent))",
  default: "rgb(var(--accent))",
  cyan: "rgb(var(--accent))",
  accent2: "rgb(var(--accent-2))",
  "accent-2": "rgb(var(--accent-2))",
  blue: "rgb(var(--accent-2))",
  info: "rgb(var(--accent-2))",
  warn: "#fbbf24",
  warning: "#fbbf24",
  amber: "#fbbf24",
  yellow: "#fbbf24",
  error: "#f87171",
  danger: "#f87171",
  red: "#f87171",
  ok: "#4ade80",
  success: "#4ade80",
  green: "#4ade80",
  violet: "#a78bfa",
  purple: "#a78bfa",
  white: "#f8fafc",
};

/**
 * Resolve an annotation color token ("accent", "warn", …) or pass through a
 * safe CSS color literal. Unknown names fall back to the accent color.
 */
export function resolveAnnotationColor(color?: string | null): string {
  if (typeof color !== "string") return "rgb(var(--accent))";
  const raw = color.trim();
  if (!raw) return "rgb(var(--accent))";
  const named = NAMED_COLORS[raw.toLowerCase()];
  if (named) return named;
  const lower = raw.toLowerCase();
  if (
    lower.startsWith("#") ||
    lower.startsWith("rgb(") ||
    lower.startsWith("rgba(") ||
    lower.startsWith("hsl(") ||
    lower.startsWith("hsla(") ||
    lower.startsWith("var(")
  ) {
    return raw;
  }
  return "rgb(var(--accent))";
}
