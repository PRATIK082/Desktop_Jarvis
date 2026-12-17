"""Coordinate mapping between capture pixels and the virtual desktop."""

from __future__ import annotations

import math
from typing import Any


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _positive(value: Any) -> float | None:
    result = _number(value)
    if result is None or result <= 0.0:
        return None
    return result


def _bounds(raw: dict[str, float] | None) -> tuple[float, float, float, float] | None:
    if not isinstance(raw, dict):
        return None
    left = _number(raw.get("left", 0.0))
    top = _number(raw.get("top", 0.0))
    width = _positive(raw.get("width"))
    height = _positive(raw.get("height"))
    if left is None or top is None or width is None or height is None:
        return None
    return (left, top, width, height)


class CoordinateMapper:
    """Map capture-space coordinates onto the desktop's virtual screen bounds.

    With no capture size or no usable screen bounds the mapper is the
    identity. When both are available, capture pixels are scaled into the
    virtual screen rectangle (which may start at negative left/top values).
    """

    def __init__(
        self,
        capture_width: float | None = None,
        capture_height: float | None = None,
        screen_bounds: dict[str, float] | None = None,
    ) -> None:
        self.capture_width = _positive(capture_width)
        self.capture_height = _positive(capture_height)
        bounds = _bounds(screen_bounds)
        self._left = bounds[0] if bounds is not None else 0.0
        self._top = bounds[1] if bounds is not None else 0.0
        self._scale_x = (
            bounds[2] / self.capture_width
            if bounds is not None and self.capture_width is not None
            else None
        )
        self._scale_y = (
            bounds[3] / self.capture_height
            if bounds is not None and self.capture_height is not None
            else None
        )

    def map_point(self, x: float, y: float) -> tuple[int, int]:
        xf = float(x)
        yf = float(y)
        if self._scale_x is not None:
            xf = self._left + xf * self._scale_x
        if self._scale_y is not None:
            yf = self._top + yf * self._scale_y
        return (int(round(xf)), int(round(yf)))

    def map_rect(self, x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
        x1, y1 = self.map_point(x, y)
        x2, y2 = self.map_point(x + w, y + h)
        return (x1, y1, max(0, x2 - x1), max(0, y2 - y1))
