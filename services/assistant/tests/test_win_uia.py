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
from jarvis.act.gate import SafetyGate
from jarvis.act.targets import find_element, normalize_elements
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


def _capture(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]) -> list[dict[str, Any]]:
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
            {
                "index": 1,
                "name": "Indian Cricket",
                "role": "link",
                "value": "",
                "bounds": None,
                "sensitive": False,
                "password": False,
                "focused": False,
                "automation_id": "",
            },
            {
                "index": 2,
                "name": "Search",
                "role": "button",
                "value": "",
                "bounds": None,
                "sensitive": False,
                "password": False,
                "focused": False,
                "automation_id": "",
            },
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


def test_element_rows_sets_stable_contiguous_indices_and_normalizes_bounds() -> None:
    rows = uia_mod._element_rows(
        [
            {
                "index": 9,
                "name": "Save",
                "role": "button",
                "bounds": "10,20,100,30",
                "automation_id": "btnSave",
            },
            {
                "index": 9,
                "name": "Search",
                "role": "text_field",
                "rect": {"left": 5, "top": 6, "width": 200, "height": 40},
                "value": "cats",
                "focused": True,
            },
            {
                "name": "Row",
                "role": "list_item",
                "x": 1,
                "y": 2,
                "width": 3,
                "height": 4,
            },
            "not-a-row",
        ]
    )

    assert [row["index"] for row in rows] == [1, 2, 3]
    assert rows[0]["bounds"] == {"x": 10, "y": 20, "width": 100, "height": 30}
    assert rows[0]["automation_id"] == "btnSave"
    assert rows[1]["bounds"] == {"x": 5, "y": 6, "width": 200, "height": 40}
    assert rows[1]["value"] == "cats"
    assert rows[1]["focused"] is True
    assert rows[2]["bounds"] == {"x": 1, "y": 2, "width": 3, "height": 4}
    assert rows[2]["value"] == ""
    assert all(row["sensitive"] is False and row["password"] is False for row in rows)


def test_element_rows_redacts_sensitive_values_and_flags_password_fields() -> None:
    rows = uia_mod._element_rows(
        [
            {
                "name": "Enter your PIN",
                "role": "text_field",
                "value": "1234",
                "bounds": {"x": 1, "y": 2, "width": 50, "height": 20},
            },
            {
                "name": "Show password",
                "role": "button",
                "value": "visible",
                "bounds": {"x": 60, "y": 2, "width": 50, "height": 20},
            },
            {
                "name": "",
                "role": "text_field",
                "is_password": True,
                "value": "hunter2",
                "bounds": {"x": 1, "y": 40, "width": 120, "height": 24},
            },
        ]
    )

    pin, button, secret = rows
    assert pin["sensitive"] is True
    assert pin["password"] is False
    assert pin["value"] == ""
    assert button["sensitive"] is False
    assert button["value"] == "visible"
    assert secret["sensitive"] is True
    assert secret["password"] is True
    assert secret["value"] == ""
    assert secret["autocomplete"] == "current-password"


def test_list_elements_returns_values_bounds_and_password_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(
        monkeypatch,
        {
            "ok": True,
            "elements": [
                {
                    "index": 7,
                    "name": "Search",
                    "role": "text_field",
                    "value": "cats",
                    "bounds": {"x": 5, "y": 6, "width": 200, "height": 30},
                    "sensitive": False,
                    "password": False,
                    "focused": True,
                    "automation_id": "searchBox",
                    "placeholder": "Search the web",
                },
                {
                    "index": 8,
                    "name": "",
                    "role": "text_field",
                    "value": "hunter2",
                    "bounds": "1,40,120,24",
                    "is_password": True,
                    "focused": False,
                },
            ],
            "count": 2,
            "window": "India news - Browser",
        },
    )

    result = _registry().execute("list_elements", {})

    assert result.ok is True
    search, secret = result.result["elements"]
    assert search["index"] == 1
    assert search["value"] == "cats"
    assert search["bounds"] == {"x": 5, "y": 6, "width": 200, "height": 30}
    assert search["focused"] is True
    assert search["automation_id"] == "searchBox"
    assert search["placeholder"] == "Search the web"
    assert secret["index"] == _SECOND
    assert secret["value"] == ""
    assert secret["password"] is True
    assert secret["sensitive"] is True
    assert secret["autocomplete"] == "current-password"
    assert secret["bounds"] == {"x": 1, "y": 40, "width": 120, "height": 24}
    assert _payload(calls[0]) == {"window": "", "role": "auto", "limit": 20}


def test_password_metadata_is_visible_to_safety_gate() -> None:
    rows = uia_mod._element_rows(
        [
            {
                "name": "",
                "role": "text_field",
                "is_password": True,
                "value": "hunter2",
                "focused": True,
                "bounds": {"x": 1, "y": 40, "width": 120, "height": 24},
            }
        ]
    )

    gate = SafetyGate()
    row = rows[0]
    assert gate.is_sensitive_element(row) is True
    assert gate.is_focused_element(row) is True


def test_element_rows_are_compatible_with_act_element_references_and_find() -> None:
    rows = uia_mod._element_rows(
        [
            {
                "index": 3,
                "name": "Save",
                "role": "button",
                "value": "",
                "bounds": {"x": 10, "y": 20, "width": 100, "height": 30},
                "automation_id": "btnSave",
            },
            {
                "index": 1,
                "name": "Search",
                "role": "text_field",
                "value": "cats",
                "bounds": {"x": 5, "y": 6, "width": 200, "height": 30},
                "automation_id": "searchBox",
            },
        ]
    )

    normalized = normalize_elements(rows)
    assert [item["index"] for item in normalized] == [1, 2]
    index, found = find_element("save", normalized)
    assert index == 1
    assert found is not None
    assert found["name"] == "Save"
    assert found["automation_id"] == "btnSave"
    assert found["bounds"] == {"x": 10, "y": 20, "width": 100, "height": 30}
    value_index, value_found = find_element("cats", normalized)
    assert value_index == _SECOND
    assert value_found is not None
    assert value_found["role"] == "text_field"


def test_click_element_reports_an_unactionable_element_as_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(
        monkeypatch,
        {"ok": False, "detail": "element_not_actionable", "count": 1, "candidates": []},
    )

    result = _registry().execute("click_element", {"name": "Save As"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "click_failed"
    assert result.message is not None
    assert "Save As" in result.message


def test_fixed_scripts_include_metadata_and_reliability_hooks() -> None:
    list_script = uia_mod._LIST_SCRIPT
    click_script = uia_mod._CLICK_SCRIPT
    helpers = uia_mod._PS_HELPERS

    for token in (
        "IsPassword",
        "ValuePattern",
        "BoundingRectangle",
        "AutomationId",
        "HasKeyboardFocus",
        "current-password",
        "sensitive",
        "password",
        "bounds",
    ):
        assert token in list_script
    for token in (
        "SetForegroundWindow",
        "GetForegroundWindow",
        "SetFocus",
        "element_not_actionable",
        "InvokePattern",
        "SelectionItemPattern",
    ):
        assert token in click_script
    for token in (
        "function Resolve-JarvisWindow",
        "function Get-JarvisRecords",
        "Test-JarvisSensitiveText",
        "Sort-Object -Property Top, Left, Order",
    ):
        assert token in helpers


def test_list_script_checks_sensitive_hints_before_reading_value_pattern() -> None:
    """Regression: never read ValuePattern.Value for hint-sensitive fields."""
    script = uia_mod._LIST_SCRIPT

    # Sensitivity is classified from metadata before ValuePattern is touched.
    sensitive_pos = script.index("$sensitive = $isPassword")
    hint_pos = script.index("Test-JarvisSensitiveText $hints")
    guarded_pos = script.index("if ($roleName -eq 'text_field' -and -not $sensitive) {", hint_pos)
    pattern_pos = script.index("[System.Windows.Automation.ValuePattern]::Pattern", guarded_pos)
    is_password_pos = script.index("if ([bool]$patternInfo.IsPassword)", pattern_pos)
    value_pos = script.index("[string]$patternInfo.Value", is_password_pos)

    assert sensitive_pos < hint_pos < guarded_pos < pattern_pos < is_password_pos < value_pos
    # The only .Value read is in the else branch after IsPassword returned false,
    # and an exception while checking IsPassword skips the read (fail closed).
    assert script.count("patternInfo.Value") == 1
    assert "} else {" in script[is_password_pos:value_pos]
    catch_pos = script.index("} catch {", value_pos)
    assert "do not read the value" in script[catch_pos:]
    # The Python normalizer independently blanks hint-sensitive values too.
    rows = uia_mod._element_rows(
        [
            {
                "name": "Enter your PIN",
                "role": "text_field",
                "value": "leaked-if-present",
                "bounds": {"x": 1, "y": 2, "width": 50, "height": 20},
            }
        ]
    )
    assert rows[0]["sensitive"] is True
    assert rows[0]["value"] == ""
    assert rows[0]["password"] is False
