"""Tests for fuzzy element matching and normalization in jarvis.act.targets."""

from __future__ import annotations

from typing import Any, cast

from jarvis.act.targets import find_element, normalize_elements

_INDEX_TWO = 2
_ORIGINAL_INDEX = 9


def _elements(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    return list(rows)


def test_normalize_elements_renumbers_and_fills_defaults() -> None:
    raw: list[Any] = [
        {
            "index": 9,
            "name": "  Save  ",
            "role": "button",
            "value": None,
            "automation_id": "btnSave",
            "bounds": {"x": 1, "y": 2, "width": 10, "height": 20},
        },
        "not-a-dict",
        {"name": "Cancel"},
    ]
    elements = cast("list[dict[str, Any]]", raw)
    original = dict(elements[0])

    normalized = normalize_elements(elements)

    assert [item["index"] for item in normalized] == [1, 2]
    assert normalized[0]["name"] == "Save"
    assert normalized[0]["role"] == "button"
    assert normalized[0]["value"] == ""
    assert normalized[0]["automation_id"] == "btnSave"
    assert normalized[0]["bounds"] == {"x": 1, "y": 2, "width": 10, "height": 20}
    assert normalized[1] == {
        "index": 2,
        "name": "Cancel",
        "role": "element",
        "value": "",
        "automation_id": "",
    }
    # The input list and its dicts are not mutated.
    assert elements[0] == original
    assert elements[0]["index"] == _ORIGINAL_INDEX


def test_normalize_elements_accepts_camel_case_automation_id() -> None:
    normalized = normalize_elements([{"name": "Open", "automationId": "btnOpen"}])

    assert normalized[0]["automation_id"] == "btnOpen"


def test_find_element_exact_match_is_case_insensitive() -> None:
    elements = _elements(
        {"name": "Save", "role": "button"},
        {"name": "Settings", "role": "link"},
        {"name": "Cancel", "role": "button"},
    )

    index, element = find_element("SAVE", elements)

    assert index == 1
    assert element is not None
    assert element["name"] == "Save"
    assert element["index"] == 1


def test_find_element_handles_typo_with_fuzzy_scoring() -> None:
    elements = _elements(
        {"name": "Save", "role": "button"},
        {"name": "Settings", "role": "link"},
    )

    index, element = find_element("setings", elements)

    assert index == _INDEX_TWO
    assert element is not None
    assert element["name"] == "Settings"


def test_find_element_matches_tokens_in_any_order() -> None:
    elements = _elements(
        {"name": "Save As", "role": "button"},
        {"name": "Open File", "role": "button"},
    )

    index, _element = find_element("file open", elements)

    assert index == _INDEX_TWO


def test_find_element_uses_role_and_value_and_automation_id() -> None:
    role_elements = _elements(
        {"name": "Alpha", "role": "link"},
        {"name": "Beta", "role": "button"},
    )
    assert find_element("button", role_elements)[0] == _INDEX_TWO

    value_elements = _elements(
        {"name": "Search", "role": "text_field", "value": "hello world"},
        {"name": "Other", "role": "button"},
    )
    assert find_element("hello", value_elements)[0] == 1

    id_elements = _elements(
        {"name": "Alpha", "role": "button", "automation_id": "btnSubmit"},
        {"name": "Beta", "role": "button", "automation_id": "btnCancel"},
    )
    assert find_element("submit", id_elements)[0] == 1


def test_find_element_breaks_ties_toward_earliest_index() -> None:
    elements = _elements(
        {"name": "Open", "role": "button"},
        {"name": "Open", "role": "button"},
    )

    index, element = find_element("open", elements)

    assert index == 1
    assert element is not None
    assert element["index"] == 1


def test_find_element_returns_none_for_blank_or_unmatched_queries() -> None:
    elements = _elements({"name": "Save", "role": "button"})

    assert find_element("", elements) == (None, None)
    assert find_element("   ", elements) == (None, None)
    assert find_element("zzzz", elements) == (None, None)
    assert find_element("save", []) == (None, None)
