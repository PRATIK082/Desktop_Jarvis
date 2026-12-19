import { describe, expect, it } from "vitest";
import {
  annotationGeometry,
  annotationViewBox,
  clampLimit,
  estimateTextWidth,
  formatDuration,
  formatRemaining,
  isActMode,
  MODE_META,
  MODE_ORDER,
  resolveAnnotationColor,
  statusTone,
} from "../components/enhance/format";

describe("MODE_META", () => {
  it("describes every act mode in display order", () => {
    expect(MODE_ORDER).toEqual(["dry_run", "background", "drive", "guide"]);
    for (const mode of MODE_ORDER) {
      const meta = MODE_META[mode];
      expect(meta.label.length).toBeGreaterThan(0);
      expect(meta.short.length).toBeGreaterThan(0);
      expect(meta.description.length).toBeGreaterThan(0);
      expect(meta.color).toMatch(/^#[0-9a-f]{6}$/i);
    }
  });

  it("guards mode strings", () => {
    expect(isActMode("drive")).toBe(true);
    expect(isActMode("guide")).toBe(true);
    expect(isActMode("teleport")).toBe(false);
    expect(isActMode(null)).toBe(false);
    expect(isActMode(3)).toBe(false);
  });
});

describe("formatRemaining", () => {
  it("handles zero, negatives and non-finite values", () => {
    expect(formatRemaining(0)).toBe("0s");
    expect(formatRemaining(-500)).toBe("0s");
    expect(formatRemaining(Number.NaN)).toBe("0s");
    expect(formatRemaining(Number.POSITIVE_INFINITY)).toBe("0s");
  });

  it("keeps one decimal for sub-second time", () => {
    expect(formatRemaining(400)).toBe("0.4s");
    expect(formatRemaining(1)).toBe("0.1s");
    expect(formatRemaining(240)).toBe("0.3s");
    expect(formatRemaining(999)).toBe("0.9s");
  });

  it("formats single digit seconds with one decimal only when useful", () => {
    expect(formatRemaining(1000)).toBe("1s");
    expect(formatRemaining(1200)).toBe("1.2s");
    expect(formatRemaining(4000)).toBe("4s");
    expect(formatRemaining(9999)).toBe("10s");
  });

  it("rounds longer spans up to whole seconds", () => {
    expect(formatRemaining(12000)).toBe("12s");
    expect(formatRemaining(12500)).toBe("13s");
    expect(formatRemaining(30000)).toBe("30s");
  });
});

describe("formatDuration", () => {
  it("handles zero, negatives and non-finite values", () => {
    expect(formatDuration(0)).toBe("0 ms");
    expect(formatDuration(-20)).toBe("0 ms");
    expect(formatDuration(Number.NaN)).toBe("0 ms");
  });

  it("uses milliseconds below one second", () => {
    expect(formatDuration(0.2)).toBe("0.2 ms");
    expect(formatDuration(5)).toBe("5 ms");
    expect(formatDuration(5.5)).toBe("5.5 ms");
    expect(formatDuration(123.4)).toBe("123 ms");
    expect(formatDuration(999)).toBe("999 ms");
  });

  it("uses seconds with trimmed decimals", () => {
    expect(formatDuration(1000)).toBe("1 s");
    expect(formatDuration(1500)).toBe("1.5 s");
    expect(formatDuration(1234)).toBe("1.23 s");
    expect(formatDuration(59_400)).toBe("59.4 s");
  });

  it("uses minutes for long durations", () => {
    expect(formatDuration(60_000)).toBe("1m 0s");
    expect(formatDuration(65_000)).toBe("1m 5s");
    expect(formatDuration(119_600)).toBe("2m 0s");
  });
});

describe("clampLimit", () => {
  it("clamps to the sidecar range 1..500", () => {
    expect(clampLimit(-10)).toBe(1);
    expect(clampLimit(0)).toBe(1);
    expect(clampLimit(1)).toBe(1);
    expect(clampLimit(42)).toBe(42);
    expect(clampLimit(500)).toBe(500);
    expect(clampLimit(9999)).toBe(500);
    expect(clampLimit(12.6)).toBe(13);
  });

  it("falls back to the default page size for non-finite input", () => {
    expect(clampLimit(Number.NaN)).toBe(50);
    expect(clampLimit(Number.POSITIVE_INFINITY)).toBe(50);
  });
});

describe("statusTone", () => {
  it("maps outcome statuses to visual tones", () => {
    expect(statusTone("done")).toBe("ok");
    expect(statusTone("planned")).toBe("info");
    expect(statusTone("annotated")).toBe("run");
    expect(statusTone("awaiting_confirmation")).toBe("warn");
    expect(statusTone("skipped")).toBe("idle");
    expect(statusTone("blocked")).toBe("err");
    expect(statusTone("failed")).toBe("err");
  });

  it("is tolerant of case, whitespace and unknown statuses", () => {
    expect(statusTone("  DONE ")).toBe("ok");
    expect(statusTone("something-new")).toBe("idle");
    expect(statusTone("")).toBe("idle");
  });
});

describe("annotationGeometry", () => {
  const bounds = { width: 1000, height: 800 };

  it("computes point rings and bounds", () => {
    const g = annotationGeometry(
      { kind: "point", x: 100, y: 200, r: 10, text: "Here" },
      bounds,
    );
    expect(g).toMatchObject({
      kind: "point",
      text: "Here",
      cx: 100,
      cy: 200,
      r: 10,
      x: 90,
      y: 190,
      w: 20,
      h: 20,
    });
  });

  it("uses a default radius for point and circle shapes", () => {
    expect(annotationGeometry({ kind: "point", x: 50, y: 60 }, bounds).r).toBe(
      14,
    );
    expect(annotationGeometry({ kind: "circle", x: 50, y: 60 }, bounds).r).toBe(
      24,
    );
    const circle = annotationGeometry(
      { kind: "circle", x: 50, y: 60, r: 30 },
      bounds,
    );
    expect(circle.x).toBe(20);
    expect(circle.y).toBe(30);
    expect(circle.w).toBe(60);
    expect(circle.h).toBe(60);
  });

  it("clamps boxes to the canvas", () => {
    const g = annotationGeometry(
      { kind: "box", x: 900, y: 700, w: 400, h: 300 },
      bounds,
    );
    expect(g.x).toBe(900);
    expect(g.y).toBe(700);
    expect(g.w).toBe(100);
    expect(g.h).toBe(100);
    expect(g.cx).toBe(950);
    expect(g.cy).toBe(750);
  });

  it("handles highlight and ellipse like rectangles", () => {
    const g = annotationGeometry(
      { kind: "ellipse", x: 100, y: 100, w: 200, h: 100 },
      bounds,
    );
    expect(g).toMatchObject({
      x: 100,
      y: 100,
      w: 200,
      h: 100,
      cx: 200,
      cy: 150,
    });
    expect(
      annotationGeometry(
        { kind: "highlight", x: 10, y: 20, w: 30, h: 40 },
        bounds,
      ),
    ).toMatchObject({ x: 10, y: 20, w: 30, h: 40 });
  });

  it("normalizes arrow endpoints in any direction", () => {
    const g = annotationGeometry(
      { kind: "arrow", x: 400, y: 300, x2: 100, y2: 50 },
      bounds,
    );
    expect(g).toMatchObject({
      x1: 400,
      y1: 300,
      x2: 100,
      y2: 50,
      x: 100,
      y: 50,
      w: 300,
      h: 250,
      cx: 250,
      cy: 175,
    });
  });

  it("anchors steps without coordinates near the bottom center", () => {
    const g = annotationGeometry(
      { kind: "step", text: "Open the menu" },
      bounds,
    );
    expect(g.cx).toBe(500);
    expect(g.cy).toBeCloseTo(800 * 0.84);
    expect(g.r).toBe(15);
    const placed = annotationGeometry(
      { kind: "step", x: 120, y: 220, text: "Click here" },
      bounds,
    );
    expect(placed.cx).toBe(120);
    expect(placed.cy).toBe(220);
  });

  it("keeps labels anchored at their coordinates", () => {
    const g = annotationGeometry(
      { kind: "label", x: 150, y: 250, text: "Title" },
      bounds,
    );
    expect(g.cx).toBe(150);
    expect(g.cy).toBe(250);
    expect(g.text).toBe("Title");
  });

  it("survives missing or invalid coordinates", () => {
    const g = annotationGeometry(
      { kind: "box", x: null, y: undefined, w: Number.NaN },
      bounds,
    );
    expect(g).toMatchObject({ x: 0, y: 0, w: 0, h: 0 });
    expect(
      annotationGeometry({ kind: "mystery", x: 5, y: 6 }, bounds).kind,
    ).toBe("mystery");
  });

  it("falls back to a 1000x1000 coordinate space", () => {
    expect(
      annotationGeometry({ kind: "box", x: 1, y: 2, w: 3, h: 4 }).bounds,
    ).toEqual({ width: 1000, height: 1000 });
  });
});

describe("annotationViewBox", () => {
  it("returns the shape bounds for boxes", () => {
    expect(
      annotationViewBox(
        { kind: "box", x: 10, y: 20, w: 100, h: 50 },
        { width: 1000, height: 800 },
      ),
    ).toEqual({ x: 10, y: 20, w: 100, h: 50 });
  });

  it("expands label and step boxes to fit their text", () => {
    const bounds = { width: 1000, height: 800 };
    const label = annotationViewBox(
      { kind: "label", x: 100, y: 100, text: "Hello" },
      bounds,
    );
    expect(label.w).toBeGreaterThan(estimateTextWidth("Hello"));
    expect(label.h).toBe(26);
    expect(label.x).toBe(92);

    const step = annotationViewBox(
      { kind: "step", x: 500, y: 400, text: "Click the save button" },
      bounds,
    );
    expect(step.w).toBeGreaterThan(
      34 + estimateTextWidth("Click the save button"),
    );
    expect(step.h).toBe(34);
  });

  it("clamps the box to the canvas", () => {
    const box = annotationViewBox(
      { kind: "box", x: 900, y: 700, w: 400, h: 300 },
      { width: 1000, height: 800 },
    );
    expect(box).toEqual({ x: 900, y: 700, w: 100, h: 100 });
  });
});

describe("resolveAnnotationColor", () => {
  it("maps named tokens", () => {
    expect(resolveAnnotationColor("accent")).toBe("rgb(var(--accent))");
    expect(resolveAnnotationColor("blue")).toBe("rgb(var(--accent-2))");
    expect(resolveAnnotationColor("warn")).toBe("#fbbf24");
    expect(resolveAnnotationColor("danger")).toBe("#f87171");
    expect(resolveAnnotationColor("green")).toBe("#4ade80");
    expect(resolveAnnotationColor("violet")).toBe("#a78bfa");
  });

  it("passes through safe CSS literals and falls back otherwise", () => {
    expect(resolveAnnotationColor("#ff00aa")).toBe("#ff00aa");
    expect(resolveAnnotationColor("rgb(1, 2, 3)")).toBe("rgb(1, 2, 3)");
    expect(resolveAnnotationColor(undefined)).toBe("rgb(var(--accent))");
    expect(resolveAnnotationColor("")).toBe("rgb(var(--accent))");
    expect(resolveAnnotationColor("javascript:alert(1)")).toBe(
      "rgb(var(--accent))",
    );
  });
});
