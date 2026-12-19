"""Tests for deterministic desktop-control intent parsing."""

from __future__ import annotations

import dataclasses

import pytest

from jarvis.orchestration.control import ControlIntent, parse_control_intent

_PENDING = {
    "id": "confirm-1",
    "command_line": 2,
    "command_raw": 'delete "notes.txt"',
    "reason": "destructive action",
    "expires_at": 1234567890.0,
    "ttl_s": 30.0,
}


@pytest.mark.parametrize(
    "phrase",
    [
        "drive",
        "drive mode",
        "full",
        "full control",
        "full control mode",
        "control",
        "control mode",
        "take control",
        "take over",
        "take over control",
        "pull control mode",
        "give me control",
        "let me drive",
        "exit guide mode",
    ],
)
def test_drive_mode_phrases(phrase: str) -> None:
    intent = parse_control_intent(phrase, current_mode="guide")
    assert intent is not None
    assert intent.kind == "mode"
    assert intent.mode == "drive"
    assert intent.response


@pytest.mark.parametrize(
    "phrase",
    [
        "background",
        "background mode",
        "quiet",
        "quiet mode",
        "go quiet",
        "be quiet",
        "run in background",
        "run in the background",
        "silent mode",
    ],
)
def test_background_mode_phrases(phrase: str) -> None:
    intent = parse_control_intent(phrase)
    assert intent is not None
    assert intent.kind == "mode"
    assert intent.mode == "background"
    assert "background" in intent.response


@pytest.mark.parametrize(
    "phrase",
    [
        "guide",
        "guide mode",
        "guide me",
        "show me",
        "point me",
        "walk me through it",
    ],
)
def test_guide_mode_phrases(phrase: str) -> None:
    intent = parse_control_intent(phrase)
    assert intent is not None
    assert intent.kind == "mode"
    assert intent.mode == "guide"
    assert "guide" in intent.response


@pytest.mark.parametrize(
    "phrase",
    [
        "dry run",
        "dry-run",
        "dry run mode",
        "plan only",
        "plan only mode",
        "safe mode",
        "don't touch",
        "dont touch",
        "do not touch",
        "don't touch anything",
        "simulate",
    ],
)
def test_dry_run_mode_phrases(phrase: str) -> None:
    intent = parse_control_intent(phrase)
    assert intent is not None
    assert intent.kind == "mode"
    assert intent.mode == "dry_run"
    assert "dry-run" in intent.response


@pytest.mark.parametrize(
    ("phrase", "expected_mode"),
    [
        ("switch to background mode", "background"),
        ("switch to guide mode", "guide"),
        ("go into dry run mode", "dry_run"),
        ("enable safe mode", "dry_run"),
        ("turn on quiet mode", "background"),
        ("change mode to full control", "drive"),
        ("go back to drive mode", "drive"),
        ("set mode to guide", "guide"),
        ("Please take control.", "drive"),
        ("Jarvis, switch to guide mode please.", "guide"),
        ("Hey Jarvis, go quiet.", "background"),
        ("can you take over?", "drive"),
        ("could you switch to dry-run mode", "dry_run"),
        ("i want to use guide mode", "guide"),
        ("let's go into background mode", "background"),
        ("SWITCH TO SAFE MODE", "dry_run"),
        ("  take   control  ", "drive"),
    ],
)
def test_mode_phrases_with_wrappers_and_variants(phrase: str, expected_mode: str) -> None:
    intent = parse_control_intent(phrase)
    assert intent is not None
    assert intent.kind == "mode"
    assert intent.mode == expected_mode


def test_mode_response_switches_or_acknowledges_same_mode() -> None:
    switched = parse_control_intent("take control", current_mode="guide")
    assert switched is not None
    assert switched.response == "Switched to drive mode."

    same = parse_control_intent("take control", current_mode="drive")
    assert same is not None
    assert same.response == "Already in drive mode."


@pytest.mark.parametrize(
    "phrase",
    [
        "yes",
        "Yes please.",
        "approve",
        "confirm",
        "go ahead",
        "do it",
        "proceed",
        "allow",
        "ok",
        "okay",
        "sure",
        "yes do it",
        "yeah go ahead",
    ],
)
def test_confirm_phrases_require_pending(phrase: str) -> None:
    with_pending = parse_control_intent(phrase, pending=_PENDING)
    assert with_pending is not None
    assert with_pending.kind == "confirm"
    assert with_pending.mode is None
    assert with_pending.response

    assert parse_control_intent(phrase, pending=None) is None


@pytest.mark.parametrize(
    "phrase",
    [
        "no",
        "No thanks.",
        "cancel",
        "stop",
        "don't",
        "don’t",
        "do not",
        "deny",
        "don't do it",
        "never mind",
        "abort",
    ],
)
def test_cancel_phrases_require_pending(phrase: str) -> None:
    with_pending = parse_control_intent(phrase, pending=_PENDING)
    assert with_pending is not None
    assert with_pending.kind == "cancel"
    assert with_pending.mode is None
    assert with_pending.response

    assert parse_control_intent(phrase, pending=None) is None


def test_dont_touch_is_dry_run_without_pending_but_cancels_pending() -> None:
    dry = parse_control_intent("don't touch", pending=None)
    assert dry is not None
    assert dry.kind == "mode"
    assert dry.mode == "dry_run"

    cancel = parse_control_intent("don't touch", pending=_PENDING)
    assert cancel is not None
    assert cancel.kind == "cancel"


def test_mode_switch_still_works_while_pending() -> None:
    intent = parse_control_intent("switch to guide mode", pending=_PENDING)
    assert intent is not None
    assert intent.kind == "mode"
    assert intent.mode == "guide"


def test_status_phrases_without_pending() -> None:
    for phrase in (
        "what mode",
        "which mode",
        "current mode",
        "control status",
        "what mode are we in?",
        "what's the current mode",
        "Jarvis, control status please",
    ):
        intent = parse_control_intent(phrase, current_mode="guide")
        assert intent is not None, phrase
        assert intent.kind == "status"
        assert intent.mode is None
        assert "guide" in intent.response
        assert "No pending confirmation" in intent.response


def test_status_phrase_includes_pending_detail() -> None:
    intent = parse_control_intent("control status", pending=_PENDING, current_mode="drive")
    assert intent is not None
    assert intent.kind == "status"
    assert "drive" in intent.response
    assert 'delete "notes.txt"' in intent.response
    assert "yes" in intent.response.lower()


def test_status_truncates_long_pending_detail_and_tolerates_sparse_dict() -> None:
    long_pending = {"command_raw": "x" * 200}
    long_intent = parse_control_intent("current mode", pending=long_pending)
    assert long_intent is not None
    assert "..." in long_intent.response
    assert len(long_intent.response) < len(long_pending["command_raw"])

    sparse_intent = parse_control_intent("current mode", pending={})
    assert sparse_intent is not None
    assert "awaiting confirmation" in sparse_intent.response


@pytest.mark.parametrize(
    "phrase",
    [
        "open C drive",
        "open c drive now",
        "open drive",
        "open Google Drive",
        "guide me to Gmail",
        "guide me to https://mail.google.com",
        "show me the weather",
        "show me my files",
        "point me to the settings page",
        "play background music",
        "set background image",
        "open control panel",
        "control panel",
        "take control of the music",
        "full screen",
        "switch to Gmail tab",
        "what mode is my file in",
        "status of the server",
        "cancel my meeting",
        "stop the music",
        "no way",
        "yes please open chrome",
        "ok open chrome",
        "don't touch that file",
        "dry run the test suite",
        "plan only the first part",
        "safe mode settings",
        "open guide",
    ],
)
def test_ordinary_commands_are_not_stolen(phrase: str) -> None:
    assert parse_control_intent(phrase) is None
    assert parse_control_intent(phrase, pending=_PENDING) is None


@pytest.mark.parametrize(
    "phrase",
    ["", "   ", "...", "?!", "please", "Jarvis,", "thank you"],
)
def test_empty_or_filler_only_returns_none(phrase: str) -> None:
    assert parse_control_intent(phrase) is None


def test_control_intent_is_frozen_and_has_defaults() -> None:
    intent = ControlIntent(kind="status")
    assert intent.mode is None
    assert intent.response == ""
    with pytest.raises(dataclasses.FrozenInstanceError):
        intent.kind = "mode"  # type: ignore[misc]
    assert dataclasses.is_dataclass(intent)
