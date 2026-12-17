"""SafetyGate rules: allow / confirm / deny verdicts and sensitive fields."""

from __future__ import annotations

from typing import Any

from jarvis.act.gate import SafetyGate
from jarvis.act.models import ActCommand


def _cmd(verb: str, args: dict[str, Any], line: int = 1) -> ActCommand:
    return ActCommand(line=line, verb=verb, raw=f"{verb} ...", args=args)


def test_routine_commands_are_allowed_with_low_risk() -> None:
    gate = SafetyGate()
    cases = [
        _cmd("move", {"x": 10.0, "y": 20.0}),
        _cmd("click", {"x": 10.0, "y": 20.0, "button": "left", "count": 1}),
        _cmd("click", {"element": 2, "button": "left", "count": 1}),
        _cmd("double", {"x": 10.0, "y": 20.0}),
        _cmd("wait", {"ms": 100}),
        _cmd("open", {"target": "https://example.com"}),
        _cmd("open", {"target": "mailto:someone@example.com"}),
        _cmd("open", {"target": "notepad"}),
        _cmd("type", {"text": "hello"}),
        _cmd("press", {"keys": ["ctrl", "s"]}),
        _cmd("press", {"keys": ["enter"]}),
    ]
    for command in cases:
        decision = gate.evaluate(command)
        assert decision.verdict == "allow", (command.verb, command.args, decision)
        assert decision.risk == "low"
        assert decision.reason


def test_open_javascript_and_data_schemes_are_denied() -> None:
    gate = SafetyGate()
    for target in (
        "javascript:alert(1)",
        "  JaVaScRiPt:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "DATA:text/html;base64,AAAA",
        "\x00javascript:void(0)",
        "\u200bjavascript:alert(1)",
        "java\u200bscript:alert(1)",
        "vbscript:msgbox(1)",
        "file:///C:/Windows/System32/cmd.exe",
        "shell:startup",
    ):
        decision = gate.evaluate(_cmd("open", {"target": target}))
        assert decision.verdict == "deny", target
        assert decision.risk == "high"


def test_ctrl_alt_delete_is_denied_in_any_representation() -> None:
    gate = SafetyGate()
    for keys in (
        ["ctrl", "alt", "delete"],
        ["control", "alt", "delete"],
        ["delete", "alt", "ctrl"],
        "ctrl+alt+delete",
        ["ctrl+alt+delete"],
    ):
        decision = gate.evaluate(_cmd("press", {"keys": keys}))
        assert decision.verdict == "deny", keys
        assert decision.risk == "high"


def test_sensitive_field_blocks_type_inspect_and_copy() -> None:
    gate = SafetyGate()
    ctx = {"sensitive_field": True}
    for verb, args in (
        ("type", {"text": "hunter2"}),
        ("type", {"element": 1, "text": "hunter2"}),
        ("inspect", {"x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0}),
        ("copy", {"x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0}),
    ):
        decision = gate.evaluate(_cmd(verb, args), ctx)
        assert decision.verdict == "deny", verb
        assert decision.risk == "high"

    # Non-sensitive context and unrelated verbs remain allowed.
    assert gate.evaluate(_cmd("type", {"text": "hello"}), {}).verdict == "allow"
    assert gate.evaluate(_cmd("say", {"text": "hello"}), ctx).verdict == "allow"
    assert gate.evaluate(_cmd("move", {"x": 1.0, "y": 2.0}), ctx).verdict == "allow"
    assert gate.evaluate(_cmd("type", {"text": "hello"}), {"sensitive_field": False}).verdict == (
        "allow"
    )


def test_enter_requires_confirmation_in_consequential_contexts() -> None:
    gate = SafetyGate()
    for key in (["enter"], ["return"], "enter"):
        for ctx in (
            {"compose_like": True},
            {"last_typed": "hello"},
            {"danger_target": True},
        ):
            decision = gate.evaluate(_cmd("press", {"keys": key}), ctx)
            assert decision.verdict == "confirm", (key, ctx)
            assert decision.risk in {"medium", "high"}

    # Without any risky context, or with explicit modifiers, Enter is allowed.
    assert gate.evaluate(_cmd("press", {"keys": ["enter"]}), {}).verdict == "allow"
    assert gate.evaluate(
        _cmd("press", {"keys": ["ctrl", "enter"]}), {"compose_like": True}
    ).verdict == ("allow")
    # A modifier held from an earlier command is not an explicit shortcut and
    # must not bypass the risky-Enter confirmation.
    for held in (["ctrl"], ["shift"], ["alt"]):
        decision = gate.evaluate(
            _cmd("press", {"keys": ["enter"]}),
            {"compose_like": True, "held_keys": held},
        )
        assert decision.verdict == "confirm", held
        assert decision.category == "risky_enter"
    # Without a risky context, holding a modifier and pressing Enter is fine.
    assert (
        gate.evaluate(
            _cmd("press", {"keys": ["enter"]}),
            {"compose_like": False, "held_keys": ["shift"]},
        ).verdict
        == "allow"
    )


def test_dangerous_shortcuts_require_confirmation_with_aliases() -> None:
    gate = SafetyGate()
    combos: list[list[str]] = [
        ["alt", "f4"],
        ["win", "l"],
        ["meta", "l"],
        ["win", "r"],
        ["ctrl", "shift", "esc"],
        ["control", "shift", "escape"],
        ["win", "x"],
        ["cmd", "x"],
    ]
    for keys in combos:
        decision = gate.evaluate(_cmd("press", {"keys": keys}))
        assert decision.verdict == "confirm", keys
        assert decision.risk in {"medium", "high"}
        assert decision.reason


def test_duplicate_modifiers_cannot_bypass_dangerous_combo_confirmation() -> None:
    gate = SafetyGate()
    for keys in (
        ["alt", "alt", "f4"],
        ["win", "meta", "l"],
        ["control", "ctrl", "shift", "escape"],
        ["cmd", "win", "x"],
        "alt+alt+f4",
    ):
        decision = gate.evaluate(_cmd("press", {"keys": keys}))
        assert decision.verdict == "confirm", keys
        assert decision.reason


def test_held_keys_cannot_bypass_denied_or_confirmed_combos() -> None:
    gate = SafetyGate()
    denied = gate.evaluate(
        _cmd("press", {"keys": ["delete"]}),
        {"held_keys": ["ctrl", "alt"]},
    )
    assert denied.verdict == "deny"
    assert denied.category == "denied_shortcut"

    for held, key in (
        (["alt"], ["f4"]),
        (["win"], ["l"]),
        (["meta"], ["l"]),
        (["ctrl", "shift"], ["esc"]),
    ):
        decision = gate.evaluate(_cmd("press", {"keys": key}), {"held_keys": held})
        assert decision.verdict == "deny", (held, key)
        assert decision.category == "held_shortcut"

    hold = gate.evaluate(
        _cmd("hold", {"key": "delete"}), {"held_keys": ["ctrl", "alt"]}
    )
    assert hold.verdict == "deny"

    # Harmless holds stay allowed and normal complete combos still confirm.
    assert gate.evaluate(_cmd("hold", {"key": "shift"})).verdict == "allow"
    assert (
        gate.evaluate(_cmd("press", {"keys": ["alt", "f4"]}), {"held_keys": ["shift"]})
        .verdict
        == "confirm"
    )


def test_click_and_double_confirm_when_danger_target() -> None:
    gate = SafetyGate()
    danger = {"danger_target": True}
    for command in (
        _cmd("click", {"x": 5.0, "y": 6.0, "button": "left", "count": 1}),
        _cmd("click", {"element": 3, "button": "left", "count": 1}),
        _cmd("double", {"x": 5.0, "y": 6.0}),
        _cmd("double", {"element": 3}),
    ):
        decision = gate.evaluate(command, danger)
        assert decision.verdict == "confirm", (command.verb, command.args)
        assert decision.risk in {"medium", "high"}

    assert gate.evaluate(
        _cmd("click", {"element": 3, "button": "left", "count": 1}), {}
    ).verdict == ("allow")
    assert gate.evaluate(
        _cmd("double", {"x": 5.0, "y": 6.0}), {"danger_target": False}
    ).verdict == ("allow")
    # Other verbs are not affected by danger_target alone.
    assert gate.evaluate(_cmd("move", {"x": 1.0, "y": 2.0}), danger).verdict == "allow"
    assert gate.evaluate(
        _cmd("drag", {"x1": 0.0, "y1": 0.0, "x2": 1.0, "y2": 1.0}), danger
    ).verdict == ("allow")


def test_confirm_disabled_turns_confirm_into_allow_but_never_deny() -> None:
    gate = SafetyGate(confirm_enabled=False)
    confirm_cases = [
        (_cmd("press", {"keys": ["enter"]}), {"compose_like": True}),
        (_cmd("press", {"keys": ["alt", "f4"]}), {}),
        (_cmd("click", {"x": 1.0, "y": 2.0}), {"danger_target": True}),
    ]
    for command, ctx in confirm_cases:
        decision = gate.evaluate(command, ctx)
        assert decision.verdict == "allow", (command.verb, command.args)
        assert decision.risk == "low"

    deny_cases = [
        (_cmd("open", {"target": "javascript:alert(1)"}), {}),
        (_cmd("press", {"keys": ["ctrl", "alt", "delete"]}), {}),
        (_cmd("type", {"text": "x"}), {"sensitive_field": True}),
    ]
    for command, ctx in deny_cases:
        decision = gate.evaluate(command, ctx)
        assert decision.verdict == "deny", (command.verb, command.args)
        assert decision.risk == "high"


def test_is_sensitive_field_matches_names_and_metadata() -> None:
    gate = SafetyGate()
    sensitive_names = [
        "password",
        "Password",
        "user_password_field",
        "passwd",
        "passcode",
        "clientSecret",
        "access_token",
        "pin",
        "user_pin",
        "PIN",
        "card_cvv",
        "cvv2",
        "otp",
        "otpCode",
        "secure_note",
        "mySecureInput",
        "passphrase",
        "apiKey",
        "api_key",
    ]
    for name in sensitive_names:
        assert gate.is_sensitive_field(name), name

    benign_names = [
        "",
        "username",
        "email",
        "search",
        "shipping_address",
        "spinner",
        "typing_area",
        "opinion",
        "destination",
    ]
    for name in benign_names:
        assert not gate.is_sensitive_field(name), name


def test_is_sensitive_field_reads_nested_metadata() -> None:
    gate = SafetyGate()
    assert gate.is_sensitive_field("field_1", {"label": "Password"})
    assert gate.is_sensitive_field("field_1", {"attrs": {"autocomplete": "current-password"}})
    assert gate.is_sensitive_field("field_1", {"placeholder": "Enter your PIN"})
    assert gate.is_sensitive_field("field_1", {"labels": ["Card CVV"]})
    assert gate.is_sensitive_field("field_1", {"password": True})
    assert not gate.is_sensitive_field("field_1", {"label": "Search", "role": "textbox"})
    assert not gate.is_sensitive_field("field_1", None)
    assert not gate.is_sensitive_field("field_1", {"count": 3, "ok": True})


def test_element_helpers_detect_password_fields_and_focus() -> None:
    gate = SafetyGate()
    password = {"name": "Password", "role": "password", "focused": True}
    assert gate.is_sensitive_element(password)
    assert gate.is_focused_element(password)
    assert not gate.is_focused_element({"name": "Password", "focused": False})
    assert not gate.is_sensitive_element({"name": "Search", "role": "textbox"})
    assert not gate.is_sensitive_element({"name": "Search", "value": "password"})


def test_is_sensitive_element_honors_explicit_flags() -> None:
    gate = SafetyGate()
    for flag in ("sensitive", "password", "is_password", "is_sensitive"):
        assert gate.is_sensitive_element(
            {"name": "Input", "role": "textbox", flag: True}
        ), flag
        assert gate.is_sensitive_element(
            {"name": "Input", "role": "textbox", flag: "yes"}
        ), flag
        assert not gate.is_sensitive_element(
            {"name": "Input", "role": "textbox", flag: False}
        ), flag
        assert not gate.is_sensitive_element(
            {"name": "Input", "role": "textbox", flag: None}
        ), flag
    assert gate.is_sensitive_element(
        {"name": "Password", "role": "textbox", "sensitive": False}
    )
    assert not gate.is_sensitive_element({"name": "Search", "role": "textbox"})
