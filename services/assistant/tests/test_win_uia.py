"""Hermetic tests for the UI Automation tools.

No real window is touched: every PowerShell call is replaced by a fake that
returns the JSON the fixed script would have printed, and ``_is_windows`` is
flipped per test. The tests pin the honesty rules — a name that matches nothing
is a question, a missing window is a failure, and a blank name without a
position never guesses.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import jarvis.tools.win.uia as uia_mod
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolRegistry
from jarvis.tools.win.common import PowerShellError

_TIMEOUT_S = 25.0

# Named so the intent reads as a position, not a magic number.
_SECOND = 2
_THIRD = 3


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    uia_mod.register(registry)
    return registry


def _capture(
    monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        calls.append({"script": script, "timeout": timeout, "stdin": stdin_text})
        return reply

    monkeypatch.setattr(uia_mod, "run_powershell_json", fake)
    monkeypatch.setattr(uia_mod, "_is_windows", lambda: True)
    return calls


def _payload(call: dict[str, Any]) -> dict[str, Any]:
    decoded = json.loads(call["stdin"] or "{}")
    assert isinstance(decoded, dict)
    return decoded


def _success(how: str = "invoke") -> dict[str, Any]:
    return {
        "ok": True,
        "clicked": "Indian Cricket",
        "role": "link",
        "window": "India news - Browser",
        "count": 2,
        "bounds": "10,20,300,40",
        "how": how,
    }


def test_click_element_invokes_and_reports_done(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(monkeypatch, _success("invoke"))

    result = _registry().execute("click_element", {"name": "Indian Cricket"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "Clicked Indian Cricket."
    assert result.result == {
        "clicked": "Indian Cricket",
        "role": "link",
        "window": "India news - Browser",
        "how": "invoke",
        "count": 2,
    }
    assert len(calls) == 1
    assert calls[0]["timeout"] == _TIMEOUT_S
    # The name travels as data on stdin, never inside the fixed script text.
    assert "indian cricket" not in calls[0]["script"].lower()
    assert _payload(calls[0]) == {
        "name": "Indian Cricket",
        "role": "auto",
        "index": 1,
        "window": "",
    }


def test_click_element_reports_a_real_mouse_click(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch, _success("click"))

    result = _registry().execute("click_element", {"name": "Indian Cricket"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["how"] == "click"
    assert result.result["clicked"] == "Indian Cricket"


def test_index_only_selection_sends_an_empty_name(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = _success("invoke")
    reply["clicked"] = "Second result"
    calls = _capture(monkeypatch, reply)

    result = _registry().execute("click_element", {"index": 3})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["clicked"] == "Second result"
    payload = _payload(calls[0])
    assert payload["name"] == ""
    assert payload["index"] == _THIRD
    assert payload["role"] == "auto"


def test_name_and_index_filter_by_name_then_take_that_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch, _success("select"))

    result = _registry().execute("click_element", {"name": "result", "index": 2})

    assert result.ok is True
    assert result.verdict == "done"
    payload = _payload(calls[0])
    assert payload["name"] == "result"
    assert payload["index"] == _SECOND


@pytest.mark.parametrize("args", [{}, {"name": "   "}])
def test_blank_name_without_index_asks_and_never_runs_the_script(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        message = "PowerShell may not run when the request is a guess"
        raise AssertionError(message)

    monkeypatch.setattr(uia_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(uia_mod, "run_powershell_json", forbidden)

    result = _registry().execute("click_element", args)

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert result.message == "Which item should I click?"


def test_element_not_found_asks_with_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(
        monkeypatch,
        {
            "ok": False,
            "detail": "element_not_found",
            "count": 3,
            "candidates": ["Indian Cricket", "World Cricket", "Sports"],
        },
    )

    result = _registry().execute("click_element", {"name": "Cricket scores"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "element_not_found"
    assert result.result == {"candidates": ["Indian Cricket", "World Cricket", "Sports"]}
    assert result.message is not None
    assert "Cricket scores" in result.message


def test_window_not_found_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(
        monkeypatch,
        {"ok": False, "detail": "window_not_found", "count": 0, "candidates": []},
    )

    result = _registry().execute("click_element", {"name": "Save As", "window": "Photoshop"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "window_not_found"
    assert result.message is not None
    assert "Photoshop" in result.message


def test_no_uia_is_reported_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch, {"ok": False, "detail": "no_uia"})

    result = _registry().execute("click_element", {"name": "Save As"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "uia_unavailable"
    assert result.message == "This program does not expose its controls to Windows automation."


def test_invalid_role_asks_without_running_the_script(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        message = "PowerShell may not run for an invalid role"
        raise AssertionError(message)

    monkeypatch.setattr(uia_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(uia_mod, "run_powershell_json", forbidden)

    result = _registry().execute("click_element", {"name": "File", "role": "checkbox"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert result.message is not None
    assert "checkbox" not in result.message


@pytest.mark.parametrize(
    "tool_id, args",
    [
        ("click_element", {"name": "Save As"}),
        ("list_elements", {}),
    ],
)
def test_every_tool_refuses_non_windows_hosts(
    monkeypatch: pytest.MonkeyPatch, tool_id: str, args: dict[str, Any]
) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        message = "no PowerShell may run on a non-Windows host"
        raise AssertionError(message)

    monkeypatch.setattr(uia_mod, "_is_windows", lambda: False)
    monkeypatch.setattr(uia_mod, "run_powershell_json", forbidden)

    result = _registry().execute(tool_id, args)

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "unsupported_platform"


def test_bridge_error_is_click_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        message = "no powershell here"
        raise PowerShellError(message)

    monkeypatch.setattr(uia_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(uia_mod, "run_powershell_json", boom)

    result = _registry().execute("click_element", {"name": "Save As"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "click_failed"


def test_unexpected_exception_never_escapes(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        message = "something odd happened"
        raise RuntimeError(message)

    monkeypatch.setattr(uia_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(uia_mod, "run_powershell_json", boom)

    result = _registry().execute("click_element", {"name": "Save As"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "tool_error"
    assert result.message is not None
    assert "something odd happened" in result.message


def test_tool_metadata_is_scoped() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}

    assert set(definitions) == {"click_element", "list_elements"}
    assert definitions["click_element"].risk_level == RiskLevel.LEVEL_2
    assert definitions["click_element"].permission_category == "input:control"
    assert definitions["click_element"].timeout_s == _TIMEOUT_S
    assert definitions["list_elements"].risk_level == RiskLevel.LEVEL_1
    assert definitions["list_elements"].permission_category == "screen:read"
    assert definitions["list_elements"].timeout_s == _TIMEOUT_S


def test_click_element_schema_accepts_a_position_without_a_name() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}
    schema = definitions["click_element"].input_schema

    assert schema["required"] == []
    assert schema["additionalProperties"] is False
    assert "name" in schema["properties"]
    assert schema["properties"]["index"]["default"] == 1
    assert schema["properties"]["index"]["minimum"] == 1
    assert schema["properties"]["role"]["enum"] == list(uia_mod._ROLES)
    assert schema["properties"]["role"]["default"] == "auto"


def test_list_elements_parses_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {
            "ok": True,
            "elements": [
                {"index": 1, "name": "Indian Cricket", "role": "link"},
                {"index": 2, "name": "Search", "role": "button"},
            ],
            "count": 2,
            "window": "India news - Browser",
        },
    )

    result = _registry().execute("list_elements", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "I can see 2 clickable items."
    assert result.result == {
        "elements": [
            {"index": 1, "name": "Indian Cricket", "role": "link"},
            {"index": 2, "name": "Search", "role": "button"},
        ],
        "count": 2,
        "window": "India news - Browser",
    }
    # An empty window means "the one in front"; the script resolves it.
    assert _payload(calls[0]) == {"window": "", "role": "auto", "limit": 20}


@pytest.mark.parametrize(
    "limit, expected",
    [(999, 50), (0, 1), (-4, 1), (7, 7), ("abc", 20)],
)
def test_list_elements_clamps_the_limit(
    monkeypatch: pytest.MonkeyPatch, limit: Any, expected: int
) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "elements": [], "count": 0, "window": "Finder"},
    )

    result = _registry().execute("list_elements", {"window": "Finder", "limit": limit})

    assert result.ok is True
    assert _payload(calls[0])["limit"] == expected
    assert _payload(calls[0])["window"] == "Finder"


def test_list_elements_window_not_found_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(
        monkeypatch,
        {"ok": False, "detail": "window_not_found", "count": 0, "candidates": []},
    )

    result = _registry().execute("list_elements", {"window": "Photoshop"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "window_not_found"
