"""DrawList annotation building, bounds, clear semantics, and text hygiene."""

from __future__ import annotations

from typing import Any

import pytest

from jarvis.act.draw import MAX_ANNOTATIONS, DrawList
from jarvis.act.models import ActCommand

# Literals used in comparisons live here so PLR2004 stays quiet.
_EXPECTED_MAX_ANNOTATIONS = 6
_CIRCLE_RADIUS = 7.0
_ALL_KINDS_COUNT = 8
_TWO_ITEMS = 2
_MAX_TEXT_LENGTH = 120
_POINT_X = 12.5
_POINT_Y = 7.0


def _cmd(verb: str, args: dict[str, Any]) -> ActCommand:
    return ActCommand(line=1, verb=verb, raw=f"{verb} ...", args=args)


def test_max_annotations_constant() -> None:
    assert MAX_ANNOTATIONS == _EXPECTED_MAX_ANNOTATIONS


def test_apply_builds_each_annotation_kind() -> None:
    draw = DrawList(max_items=_ALL_KINDS_COUNT)

    point = draw.apply(_cmd("point", {"kind": "point", "x": 10.0, "y": 20.0, "text": "here"}))
    assert point.kind == "point"
    assert (point.x, point.y) == (10.0, 20.0)
    assert point.text == "here"
    assert point.color == "accent"

    box = draw.apply(_cmd("box", {"kind": "box", "x": 1.0, "y": 2.0, "w": 30.0, "h": 40.0}))
    assert box.kind == "box"
    assert (box.x, box.y, box.w, box.h) == (1.0, 2.0, 30.0, 40.0)

    highlight = draw.apply(
        _cmd(
            "highlight", {"kind": "highlight", "x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0, "text": "hl"}
        )
    )
    assert highlight.kind == "highlight"
    assert highlight.text == "hl"

    circle = draw.apply(
        _cmd("circle", {"kind": "circle", "x": 5.0, "y": 6.0, "r": 7.0, "text": "ring"})
    )
    assert circle.kind == "circle"
    assert circle.r == _CIRCLE_RADIUS

    ellipse = draw.apply(
        _cmd("ellipse", {"kind": "ellipse", "x": 5.0, "y": 6.0, "w": 8.0, "h": 9.0})
    )
    assert ellipse.kind == "ellipse"
    assert (ellipse.w, ellipse.h) == (8.0, 9.0)

    arrow = draw.apply(
        _cmd("arrow", {"kind": "arrow", "x1": 1.0, "y1": 2.0, "x2": 3.0, "y2": 4.0, "text": "go"})
    )
    assert arrow.kind == "arrow"
    assert (arrow.x, arrow.y, arrow.x2, arrow.y2) == (1.0, 2.0, 3.0, 4.0)

    step = draw.apply(_cmd("step", {"kind": "step", "x": 11.0, "y": 22.0, "text": "Click save"}))
    assert step.kind == "step"
    assert (step.x, step.y) == (11.0, 22.0)
    assert step.text == "Click save"

    label = draw.apply(_cmd("label", {"kind": "label", "x": 3.0, "y": 4.0, "text": "Label"}))
    assert label.kind == "label"
    assert label.text == "Label"

    assert len(draw.items) == _ALL_KINDS_COUNT


def test_step_without_coordinates_has_none_position() -> None:
    draw = DrawList()
    annotation = draw.apply(_cmd("step", {"kind": "step", "text": "Open settings"}))
    assert annotation.kind == "step"
    assert annotation.x is None
    assert annotation.y is None
    assert annotation.text == "Open settings"


def test_verb_used_when_kind_key_missing() -> None:
    draw = DrawList()
    annotation = draw.apply(_cmd("point", {"x": 1.0, "y": 2.0, "text": "dot"}))
    assert annotation.kind == "point"


def test_clear_removes_all_items_and_returns_clear_annotation() -> None:
    draw = DrawList()
    draw.apply(_cmd("point", {"x": 1.0, "y": 2.0}))
    draw.apply(_cmd("box", {"x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0}))
    assert len(draw.items) == _TWO_ITEMS

    cleared = draw.apply(_cmd("clear", {}))
    assert cleared.kind == "clear"
    assert draw.items == []

    # Clearing an empty list is harmless and drawing can continue afterwards.
    assert draw.apply(_cmd("clear", {})).kind == "clear"
    again = draw.apply(_cmd("label", {"x": 1.0, "y": 2.0, "text": "fresh"}))
    assert again.kind == "label"
    assert len(draw.items) == 1


def test_limit_refuses_seventh_annotation() -> None:
    draw = DrawList()
    for index in range(MAX_ANNOTATIONS):
        draw.apply(_cmd("point", {"x": float(index), "y": 0.0}))
    assert len(draw.items) == MAX_ANNOTATIONS

    with pytest.raises(ValueError, match="limit"):
        draw.apply(_cmd("point", {"x": 99.0, "y": 0.0}))
    assert len(draw.items) == MAX_ANNOTATIONS

    # Clear frees capacity again.
    draw.apply(_cmd("clear", {}))
    draw.apply(_cmd("point", {"x": 1.0, "y": 1.0}))
    assert len(draw.items) == 1


def test_custom_max_items() -> None:
    draw = DrawList(max_items=2)
    draw.apply(_cmd("point", {"x": 1.0, "y": 1.0}))
    draw.apply(_cmd("point", {"x": 2.0, "y": 2.0}))
    with pytest.raises(ValueError, match="limit"):
        draw.apply(_cmd("point", {"x": 3.0, "y": 3.0}))


def test_unsupported_verb_raises_value_error() -> None:
    draw = DrawList()
    with pytest.raises(ValueError, match="Unsupported"):
        draw.apply(_cmd("move", {"x": 1.0, "y": 2.0}))
    with pytest.raises(ValueError, match="Unsupported"):
        draw.apply(_cmd("point", {"kind": "bogus", "x": 1.0, "y": 2.0}))


def test_text_control_chars_whitespace_and_truncation() -> None:
    draw = DrawList()
    annotation = draw.apply(
        _cmd("label", {"x": 1.0, "y": 2.0, "text": "  hello\n\tworld\x00\x1b  "})
    )
    assert annotation.text == "hello world"

    long_text = "z" * 300
    annotation = draw.apply(_cmd("label", {"x": 1.0, "y": 2.0, "text": long_text}))
    assert len(annotation.text) <= _MAX_TEXT_LENGTH
    assert annotation.text == "z" * _MAX_TEXT_LENGTH


def test_secret_like_labels_are_redacted() -> None:
    draw = DrawList()
    cases = [
        ("password=hunter2", "password: [redacted]"),
        ("Password: hunter2", "Password: [redacted]"),
        ("token=abc123", "token: [redacted]"),
        ("api key=sk-12345", "api key: [redacted]"),
        ("Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "Bearer [redacted]"),
        ("https://alice:hunter2@example.com/path", "https://alice:[redacted]@example.com/path"),
    ]
    for raw, expected in cases:
        annotation = draw.apply(_cmd("label", {"x": 1.0, "y": 2.0, "text": raw}))
        assert annotation.text == expected, raw
        assert "hunter2" not in annotation.text
        assert "abc123" not in annotation.text


def test_text_defaults_and_optional_color() -> None:
    draw = DrawList()
    annotation = draw.apply(_cmd("box", {"x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0}))
    assert annotation.text == ""
    assert annotation.color == "accent"

    colored = draw.apply(
        _cmd("box", {"x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0, "color": "warn", "text": "hi"})
    )
    assert colored.color == "warn"
    assert colored.text == "hi"


def test_numeric_strings_are_coerced_for_coordinates() -> None:
    draw = DrawList()
    annotation = draw.apply(_cmd("point", {"x": "12.5", "y": 7}))
    assert annotation.x == _POINT_X
    assert annotation.y == _POINT_Y
