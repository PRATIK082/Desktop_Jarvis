import { useEffect, useState, type ReactNode } from "react";
import type { Annotation } from "../../../../../packages/contracts/src/index.ts";
import { useActStore } from "../../stores/act";
import {
  annotationGeometry,
  estimateTextWidth,
  resolveAnnotationColor,
  type AnnotationBounds,
  type AnnotationGeometry,
} from "./format";

export interface AnnotationCanvasProps {
  /** Overrides the store annotations (useful for previews/tests). */
  annotations?: Annotation[];
  /** Coordinate space of the annotation values; defaults to the viewport. */
  bounds?: Partial<AnnotationBounds> | null;
  className?: string;
}

const LABEL_HEIGHT = 24;
const LABEL_PAD_X = 8;
const MAX_LABEL_CHARS = 70;
const BACKDROP_FILL = "rgba(15, 23, 42, 0.82)";

function clamp(value: number, min: number, max: number): number {
  if (max < min) return min;
  return Math.min(max, Math.max(min, value));
}

function truncate(text: string, max = MAX_LABEL_CHARS): string {
  if (text.length <= max) return text;
  return `${text.slice(0, Math.max(0, max - 1))}…`;
}

function useViewportBounds(): AnnotationBounds {
  const read = () => ({
    width:
      typeof window !== "undefined" && window.innerWidth > 0
        ? window.innerWidth
        : 1280,
    height:
      typeof window !== "undefined" && window.innerHeight > 0
        ? window.innerHeight
        : 720,
  });
  const [size, setSize] = useState<AnnotationBounds>(read);
  useEffect(() => {
    const onResize = () => setSize(read());
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  return size;
}

interface LabelChipProps {
  x: number;
  y: number;
  text: string;
  color: string;
  bounds: AnnotationBounds;
}

/** Rounded backdrop + text, used for annotation captions and step text. */
function LabelChip({ x, y, text, color, bounds }: LabelChipProps) {
  const shown = truncate(text);
  const width = Math.min(
    estimateTextWidth(shown) + LABEL_PAD_X * 2,
    Math.max(60, bounds.width - 8),
  );
  const left = clamp(x, 4, Math.max(4, bounds.width - width - 4));
  const top = clamp(y, 4, Math.max(4, bounds.height - LABEL_HEIGHT - 4));
  return (
    <g className="annotation-label">
      <rect
        x={left}
        y={top}
        width={width}
        height={LABEL_HEIGHT}
        rx={8}
        style={{ fill: BACKDROP_FILL, stroke: color }}
        strokeOpacity={0.45}
        strokeWidth={1}
        vectorEffect="non-scaling-stroke"
      />
      <text
        x={left + LABEL_PAD_X}
        y={top + 16}
        style={{ fill: color }}
        fontSize={13}
        fontWeight={600}
        fontFamily="Inter, ui-sans-serif, system-ui, sans-serif"
      >
        {shown}
        <title>{text}</title>
      </text>
    </g>
  );
}

function textChipPosition(
  g: AnnotationGeometry,
  text: string,
): { x: number; y: number } {
  const width = estimateTextWidth(truncate(text)) + LABEL_PAD_X * 2;
  const { width: bw, height: bh } = g.bounds;
  if (g.kind === "point") {
    const preferRight = g.cx + g.r + 10 + width <= bw - 4;
    const x = preferRight ? g.cx + g.r + 10 : g.cx - g.r - 10 - width;
    const y = clamp(g.cy - g.r - 10, 4, bh - LABEL_HEIGHT - 4);
    return { x, y };
  }
  if (g.kind === "label") {
    return { x: g.cx, y: g.cy - 20 };
  }
  const centeredX = g.x + g.w / 2 - width / 2;
  const above = g.y - LABEL_HEIGHT - 8;
  if (above >= 4) return { x: centeredX, y: above };
  return { x: centeredX, y: g.y + g.h + 8 };
}

function arrowHead(g: AnnotationGeometry): string | null {
  const dx = g.x2 - g.x1;
  const dy = g.y2 - g.y1;
  const length = Math.hypot(dx, dy);
  if (length < 2) return null;
  const angle = Math.atan2(dy, dx);
  const head = clamp(length * 0.28, 10, 20);
  const spread = 0.48;
  const leftX = g.x2 - head * Math.cos(angle - spread);
  const leftY = g.y2 - head * Math.sin(angle - spread);
  const rightX = g.x2 - head * Math.cos(angle + spread);
  const rightY = g.y2 - head * Math.sin(angle + spread);
  return `${g.x2},${g.y2} ${leftX},${leftY} ${rightX},${rightY}`;
}

function renderAnnotation(
  annotation: Annotation,
  index: number,
  stepNumber: number,
  bounds: AnnotationBounds,
): ReactNode {
  const g = annotationGeometry(annotation, bounds);
  const color = resolveAnnotationColor(annotation.color);
  const key = `${index}-${g.kind}-${g.cx.toFixed(1)}-${g.cy.toFixed(1)}`;
  const text = g.text.trim();

  switch (g.kind) {
    case "point": {
      const labelPos = text ? textChipPosition(g, text) : null;
      return (
        <g key={key} className="annotation-shape annotation-glow">
          <circle
            cx={g.cx}
            cy={g.cy}
            r={g.r}
            style={{ fill: "none", stroke: color }}
            strokeOpacity={0.35}
            strokeWidth={1.5}
            vectorEffect="non-scaling-stroke"
          />
          <circle
            cx={g.cx}
            cy={g.cy}
            r={g.r}
            className="annotation-point-pulse"
            style={{ fill: "none", stroke: color }}
            strokeWidth={1.5}
            vectorEffect="non-scaling-stroke"
          />
          <circle
            cx={g.cx}
            cy={g.cy}
            r={Math.max(3.5, Math.min(8, g.r * 0.34))}
            style={{ fill: color }}
          />
          {labelPos ? (
            <LabelChip
              x={labelPos.x}
              y={labelPos.y}
              text={text}
              color={color}
              bounds={g.bounds}
            />
          ) : null}
        </g>
      );
    }

    case "box": {
      const labelPos = text ? textChipPosition(g, text) : null;
      return (
        <g key={key} className="annotation-glow">
          <rect
            x={g.x}
            y={g.y}
            width={Math.max(1, g.w)}
            height={Math.max(1, g.h)}
            rx={6}
            pathLength={1}
            className="annotation-shape annotation-draw"
            style={{ fill: color, stroke: color }}
            fillOpacity={0.08}
            strokeWidth={2}
            vectorEffect="non-scaling-stroke"
          />
          {labelPos ? (
            <LabelChip
              x={labelPos.x}
              y={labelPos.y}
              text={text}
              color={color}
              bounds={g.bounds}
            />
          ) : null}
        </g>
      );
    }

    case "highlight": {
      const labelPos = text ? textChipPosition(g, text) : null;
      return (
        <g key={key}>
          <rect
            x={g.x}
            y={g.y}
            width={Math.max(1, g.w)}
            height={Math.max(1, g.h)}
            rx={5}
            className="annotation-shape"
            style={{ fill: color, stroke: color }}
            fillOpacity={0.24}
            strokeOpacity={0.35}
            strokeWidth={1}
            vectorEffect="non-scaling-stroke"
          />
          {labelPos ? (
            <LabelChip
              x={labelPos.x}
              y={labelPos.y}
              text={text}
              color={color}
              bounds={g.bounds}
            />
          ) : null}
        </g>
      );
    }

    case "circle": {
      if (g.r <= 0) return null;
      const labelPos = text ? textChipPosition(g, text) : null;
      return (
        <g key={key} className="annotation-glow">
          <circle
            cx={g.cx}
            cy={g.cy}
            r={g.r}
            pathLength={1}
            className="annotation-shape annotation-draw"
            style={{ fill: color, stroke: color }}
            fillOpacity={0.08}
            strokeWidth={2}
            vectorEffect="non-scaling-stroke"
          />
          {labelPos ? (
            <LabelChip
              x={labelPos.x}
              y={labelPos.y}
              text={text}
              color={color}
              bounds={g.bounds}
            />
          ) : null}
        </g>
      );
    }

    case "ellipse": {
      const rx = g.w / 2;
      const ry = g.h / 2;
      if (rx <= 0 || ry <= 0) return null;
      const labelPos = text ? textChipPosition(g, text) : null;
      return (
        <g key={key} className="annotation-glow">
          <ellipse
            cx={g.cx}
            cy={g.cy}
            rx={rx}
            ry={ry}
            pathLength={1}
            className="annotation-shape annotation-draw"
            style={{ fill: color, stroke: color }}
            fillOpacity={0.08}
            strokeWidth={2}
            vectorEffect="non-scaling-stroke"
          />
          {labelPos ? (
            <LabelChip
              x={labelPos.x}
              y={labelPos.y}
              text={text}
              color={color}
              bounds={g.bounds}
            />
          ) : null}
        </g>
      );
    }

    case "arrow": {
      const head = arrowHead(g);
      const length = Math.hypot(g.x2 - g.x1, g.y2 - g.y1);
      if (length < 1) return null;
      const labelPos = text ? textChipPosition(g, text) : null;
      return (
        <g key={key} className="annotation-glow">
          <line
            x1={g.x1}
            y1={g.y1}
            x2={g.x2}
            y2={g.y2}
            pathLength={1}
            className="annotation-draw"
            style={{ stroke: color }}
            strokeWidth={2.4}
            strokeLinecap="round"
            vectorEffect="non-scaling-stroke"
          />
          {head ? (
            <polygon
              points={head}
              className="annotation-enter"
              style={{ fill: color }}
            />
          ) : null}
          {labelPos ? (
            <LabelChip
              x={labelPos.x}
              y={labelPos.y}
              text={text}
              color={color}
              bounds={g.bounds}
            />
          ) : null}
        </g>
      );
    }

    case "step": {
      const shown = truncate(text);
      const chipWidth = text
        ? Math.min(
            estimateTextWidth(shown) + LABEL_PAD_X * 2,
            Math.max(60, g.bounds.width - 8),
          )
        : 0;
      let chipX = g.cx + 20;
      if (text && chipX + chipWidth > g.bounds.width - 4) {
        const leftSide = g.cx - 20 - chipWidth;
        chipX =
          leftSide >= 4
            ? leftSide
            : clamp(chipX, 4, g.bounds.width - chipWidth - 4);
      }
      return (
        <g key={key} className="annotation-step annotation-glow">
          <circle
            cx={g.cx}
            cy={g.cy}
            r={15}
            style={{ fill: "rgba(15, 23, 42, 0.9)", stroke: color }}
            strokeWidth={2}
            vectorEffect="non-scaling-stroke"
          />
          <text
            x={g.cx}
            y={g.cy}
            textAnchor="middle"
            dominantBaseline="central"
            style={{ fill: color }}
            fontSize={13}
            fontWeight={700}
            fontFamily="Inter, ui-sans-serif, system-ui, sans-serif"
          >
            {stepNumber}
          </text>
          {text ? (
            <g className="annotation-label">
              <rect
                x={clamp(chipX, 4, Math.max(4, g.bounds.width - chipWidth - 4))}
                y={g.cy - 13}
                width={chipWidth}
                height={26}
                rx={8}
                style={{ fill: BACKDROP_FILL, stroke: color }}
                strokeOpacity={0.45}
                strokeWidth={1}
                vectorEffect="non-scaling-stroke"
              />
              <text
                x={
                  clamp(chipX, 4, Math.max(4, g.bounds.width - chipWidth - 4)) +
                  LABEL_PAD_X
                }
                y={g.cy + 4}
                style={{ fill: color }}
                fontSize={13}
                fontWeight={600}
                fontFamily="Inter, ui-sans-serif, system-ui, sans-serif"
              >
                {shown}
                <title>{text}</title>
              </text>
            </g>
          ) : null}
          <title>{`Step ${stepNumber}${text ? `: ${text}` : ""}`}</title>
        </g>
      );
    }

    case "label": {
      if (!text) return null;
      return (
        <g key={key}>
          <LabelChip
            x={g.cx - 2}
            y={g.cy - 22}
            text={text}
            color={color}
            bounds={g.bounds}
          />
        </g>
      );
    }

    case "clear":
      return null;

    default: {
      if (g.w <= 0 || g.h <= 0) return null;
      const labelPos = text ? textChipPosition(g, text) : null;
      return (
        <g key={key}>
          <rect
            x={g.x}
            y={g.y}
            width={g.w}
            height={g.h}
            rx={6}
            className="annotation-shape"
            style={{ fill: color, stroke: color }}
            fillOpacity={0.12}
            strokeWidth={1.5}
            strokeDasharray="5 4"
            vectorEffect="non-scaling-stroke"
          />
          {labelPos ? (
            <LabelChip
              x={labelPos.x}
              y={labelPos.y}
              text={text}
              color={color}
              bounds={g.bounds}
            />
          ) : null}
        </g>
      );
    }
  }
}

/**
 * Transparent full-screen SVG overlay that paints the latest act annotations.
 * Pointer events stay disabled so the overlay never blocks the desktop UI.
 */
export function AnnotationCanvas({
  annotations,
  bounds,
  className = "",
}: AnnotationCanvasProps) {
  const storeAnnotations = useActStore((state) => state.annotations);
  const viewport = useViewportBounds();
  const source = annotations ?? storeAnnotations;
  const items = (Array.isArray(source) ? source : []).filter(
    (item): item is Annotation =>
      Boolean(item) &&
      typeof item === "object" &&
      typeof item.kind === "string" &&
      item.kind.toLowerCase() !== "clear",
  );

  if (items.length === 0) return null;

  const space: AnnotationBounds = {
    width:
      bounds && Number.isFinite(bounds.width) && (bounds.width ?? 0) > 0
        ? (bounds.width as number)
        : viewport.width,
    height:
      bounds && Number.isFinite(bounds.height) && (bounds.height ?? 0) > 0
        ? (bounds.height as number)
        : viewport.height,
  };

  let stepNumber = 0;
  return (
    <svg
      className={`annotation-canvas ${className}`}
      viewBox={`0 0 ${space.width} ${space.height}`}
      preserveAspectRatio="none"
      aria-hidden="true"
      focusable="false"
    >
      {items.map((item, index) => {
        if (item.kind.toLowerCase() === "step") stepNumber += 1;
        return renderAnnotation(item, index, stepNumber, space);
      })}
    </svg>
  );
}
