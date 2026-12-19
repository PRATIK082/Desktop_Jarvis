"""Tests for capture-to-desktop coordinate mapping."""

from __future__ import annotations

import pytest

from jarvis.act.coords import CoordinateMapper


def test_identity_without_scaling_information() -> None:
    mapper = CoordinateMapper()
    assert mapper.map_point(10.4, 20.6) == (10, 21)
    assert mapper.map_rect(10, 20, 100, 50) == (10, 20, 100, 50)


def test_capture_dimensions_alone_stay_identity() -> None:
    mapper = CoordinateMapper(capture_width=1920, capture_height=1080)
    assert mapper.map_point(640, 360) == (640, 360)
    assert mapper.map_rect(1, 2, 3, 4) == (1, 2, 3, 4)


def test_scales_capture_pixels_into_virtual_screen_bounds() -> None:
    mapper = CoordinateMapper(
        capture_width=1920,
        capture_height=1080,
        screen_bounds={"left": -1920, "top": -100, "width": 3840, "height": 1080},
    )
    assert mapper.map_point(960, 540) == (0, 440)
    assert mapper.map_point(0, 0) == (-1920, -100)
    assert mapper.map_point(1920, 1080) == (1920, 980)
    assert mapper.map_rect(100, 100, 200, 100) == (-1720, 0, 400, 100)


def test_negative_origin_with_upscaled_capture() -> None:
    mapper = CoordinateMapper(
        capture_width=3840,
        capture_height=2160,
        screen_bounds={"left": -960, "top": -540, "width": 1920, "height": 1080},
    )
    assert mapper.map_point(1920, 1080) == (0, 0)
    assert mapper.map_point(0, 0) == (-960, -540)
    assert mapper.map_point(3840, 2160) == (960, 540)
    assert mapper.map_rect(1000, 500, 400, 200) == (-460, -290, 200, 100)


def test_rounding_and_fractional_scale() -> None:
    mapper = CoordinateMapper(
        capture_width=100,
        capture_height=100,
        screen_bounds={"left": 0, "top": 0, "width": 150, "height": 50},
    )
    assert mapper.map_point(1, 1) == (2, 0)
    assert mapper.map_point(33, 33) == (50, 16)
    assert mapper.map_rect(10, 10, 10, 10) == (15, 5, 15, 5)


@pytest.mark.parametrize(
    ("capture_width", "capture_height", "bounds"),
    [
        (0, 0, {"left": 0, "top": 0, "width": 100, "height": 100}),
        (-1, -1, {"left": 0, "top": 0, "width": 100, "height": 100}),
        (100, 100, {"left": 0, "top": 0, "width": 0, "height": 100}),
        (100, 100, {"left": 0, "top": 0, "width": 100}),
        (100, 100, None),
        (100, 100, {}),
    ],
)
def test_invalid_or_missing_scaling_falls_back_to_identity(
    capture_width: float,
    capture_height: float,
    bounds: dict[str, float] | None,
) -> None:
    mapper = CoordinateMapper(capture_width, capture_height, bounds)
    assert mapper.map_point(25, 75) == (25, 75)
    assert mapper.map_rect(1, 2, 10, 20) == (1, 2, 10, 20)


def test_map_rect_clamps_negative_extents_to_zero() -> None:
    mapper = CoordinateMapper(
        capture_width=100,
        capture_height=100,
        screen_bounds={"left": 10, "top": 20, "width": 100, "height": 100},
    )
    assert mapper.map_rect(50, 50, -10, -20) == (60, 70, 0, 0)


@pytest.mark.parametrize(
    "bad",
    [float("nan"), float("inf"), float("-inf")],
)
def test_non_finite_values_fall_back_to_identity(bad: float) -> None:
    capture_x = CoordinateMapper(
        bad, 100, {"left": 0, "top": 0, "width": 100, "height": 100}
    )
    assert capture_x.map_point(25, 75) == (25, 75)
    bad_left = CoordinateMapper(
        100, 100, {"left": bad, "top": 0, "width": 100, "height": 100}
    )
    assert bad_left.map_point(25, 75) == (25, 75)
    bad_width = CoordinateMapper(
        100, 100, {"left": 0, "top": 0, "width": bad, "height": 100}
    )
    assert bad_width.map_point(25, 75) == (25, 75)
