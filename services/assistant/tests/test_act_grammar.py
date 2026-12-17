"""Tests for the action script models and grammar parser."""

from __future__ import annotations

import time
from typing import Any

import pytest

from jarvis.act.grammar import (
    ANNOTATION_VERBS,
    MAX_ANNOTATIONS_PER_SCRIPT,
    MAX_DONE_CHARS,
    MAX_NOTE_CHARS,
    MAX_SAY_CHARS,
    MAX_SCRIPT_LINES,
    MAX_TYPE_TEXT_CHARS,
    MAX_WAIT_MS,
    parse_command,
    parse_script,
)
from jarvis.act.models import (
    ACT_MODES,
    ActCommand,
    ActRunResult,
    Annotation,
    CommandOutcome,
    GateDecision,
    ParsedScript,
    ParseIssue,
    PendingConfirmation,
)


def _command(line: str, line_no: int = 1) -> ActCommand:
    parsed = parse_command(line, line_no)
    assert isinstance(parsed, ActCommand), parsed
    return parsed


def _issue(line: str, line_no: int = 1) -> ParseIssue:
    parsed = parse_command(line, line_no)
    assert isinstance(parsed, ParseIssue), parsed
    return parsed


def test_script_skips_blank_lines_and_full_line_comments() -> None:
    script = """
    # leading comment
       
    move 10 20
      # indented comment
    say "hello"
    """
    parsed = parse_script(script)
    assert parsed.issues == []
    assert [cmd.verb for cmd in parsed.commands] == ["move", "say"]
    assert [cmd.line for cmd in parsed.commands] == [4, 6]
    assert parsed.commands[1].args == {"text": "hello"}


def test_empty_script_produces_no_commands_or_issues() -> None:
    parsed = parse_script("")
    assert parsed.commands == []
    assert parsed.issues == []
    parsed = parse_script("\n\n# only comment\n")
    assert parsed.commands == []
    assert parsed.issues == []


def test_move_accepts_floats_and_negative_numbers() -> None:
    line_no = 7
    cmd = _command("move -12.5 3.25", line_no=line_no)
    assert cmd.line == line_no
    assert cmd.verb == "move"
    assert cmd.raw == "move -12.5 3.25"
    assert cmd.args == {"x": -12.5, "y": 3.25}


@pytest.mark.parametrize("bad", ["move 1", "move 1 2 3", "move nan 2", "move inf 0"])
def test_move_rejects_bad_arity_and_non_finite_numbers(bad: str) -> None:
    _issue(bad)


def test_move_rejects_garbage_and_underscore_numbers() -> None:
    _issue("move abc 2")
    _issue("move 1_0 2")


def test_verb_is_case_insensitive_and_canonical_lowercase() -> None:
    cmd = _command("MOVE 1 2")
    assert cmd.verb == "move"


def test_click_coordinate_forms() -> None:
    cmd = _command("click 100 200")
    assert cmd.args == {"x": 100.0, "y": 200.0, "button": "left", "count": 1}
    cmd = _command("click -5 6.5 right x2")
    assert cmd.args == {"x": -5.0, "y": 6.5, "button": "right", "count": 2}
    cmd = _command("click 1 2 x3 middle")
    assert cmd.args == {"x": 1.0, "y": 2.0, "button": "middle", "count": 3}


def test_click_element_reference_forms() -> None:
    assert _command("click #4").args == {"element": 4, "button": "left", "count": 1}
    assert _command("click #12 right").args == {
        "element": 12,
        "button": "right",
        "count": 1,
    }
    assert _command("click #3 left x2").args == {
        "element": 3,
        "button": "left",
        "count": 2,
    }


def test_click_rejects_invalid_options_and_references() -> None:
    _issue("click 1")
    _issue("click 1 2 bogus")
    _issue("click 1 2 left right")
    _issue("click 1 2 x0")
    _issue("click 1 2 x2 x3")
    _issue("click #0")
    _issue("click #abc")
    _issue("click #2.5")
    _issue('click "#3"')


def test_double_forms() -> None:
    assert _command("double 10 20").args == {"x": 10.0, "y": 20.0}
    assert _command("double #7").args == {"element": 7}
    _issue("double 10")
    _issue("double 10 20 30")
    _issue("double #0")


def test_drag_and_scroll() -> None:
    assert _command("drag 1 2 -3 -4.5").args == {
        "x1": 1.0,
        "y1": 2.0,
        "x2": -3.0,
        "y2": -4.5,
    }
    assert _command("scroll 50 60 -5 12").args == {
        "x": 50.0,
        "y": 60.0,
        "dx": -5.0,
        "dy": 12.0,
    }
    _issue("drag 1 2 3")
    _issue("scroll 1 2 3")
    _issue("scroll 1 2 3 x")


def test_type_plain_element_and_escapes() -> None:
    assert _command('type "hello world"').args == {"text": "hello world"}
    assert _command('type #9 "into field"').args == {"element": 9, "text": "into field"}
    assert _command('type ""').args == {"text": ""}
    cmd = _command(r'type "He said \"hi\" \\ ok"')
    assert cmd.args == {"text": 'He said "hi" \\ ok'}
    cmd = _command(r'type "C:\Users\Ada\file.txt"')
    assert cmd.args == {"text": r"C:\Users\Ada\file.txt"}
    # A quoted token that looks like a reference is ordinary text.
    assert _command('type "#3"').args == {"text": "#3"}
    assert _command('type #4 "#tag"').args == {"element": 4, "text": "#tag"}


def test_type_unquoted_single_token_is_accepted_and_empty_quote_verb_rejected() -> None:
    assert _command("type hello").args == {"text": "hello"}
    _issue("type")
    _issue("type one two")
    _issue("type #4")
    _issue("type #4 one two")


def test_type_length_limit() -> None:
    ok_text = "a" * MAX_TYPE_TEXT_CHARS
    assert _command(f'type "{ok_text}"').args == {"text": ok_text}
    too_long = "a" * (MAX_TYPE_TEXT_CHARS + 1)
    issue = _issue(f'type "{too_long}"')
    assert str(MAX_TYPE_TEXT_CHARS) in issue.error


def test_press_combos_and_normalization() -> None:
    assert _command("press ctrl+shift+s").args == {"keys": ["ctrl", "shift", "s"]}
    assert _command("press Ctrl+Shift+S").args == {"keys": ["ctrl", "shift", "s"]}
    assert _command("press control+alt+delete").args == {
        "keys": ["ctrl", "alt", "delete"]
    }
    assert _command("press meta+t").args == {"keys": ["win", "t"]}
    assert _command("press cmd+t").args == {"keys": ["win", "t"]}
    assert _command("press win+r").args == {"keys": ["win", "r"]}
    assert _command("press alt+tab").args == {"keys": ["alt", "tab"]}
    assert _command("press enter").args == {"keys": ["enter"]}
    assert _command("press return").args == {"keys": ["enter"]}
    assert _command("press escape").args == {"keys": ["esc"]}
    assert _command("press ctrl+shift+esc").args == {"keys": ["ctrl", "shift", "esc"]}
    assert _command("press alt+f4").args == {"keys": ["alt", "f4"]}
    assert _command("press f24").args == {"keys": ["f24"]}
    assert _command("press F1").args == {"keys": ["f1"]}
    assert _command("press #5").args == {"element": 5}
    # Order is preserved.
    assert _command("press shift+alt+ctrl+a").args == {
        "keys": ["shift", "alt", "ctrl", "a"]
    }


def test_press_rejects_malformed_combos_and_unknown_keys() -> None:
    _issue("press")
    _issue("press ctrl++s")
    _issue("press +s")
    _issue("press ctrl+")
    _issue("press ctrl+s+t+extra_key")
    _issue("press f25")
    _issue("press f0")
    _issue("press #0")
    _issue("press #x")
    _issue('press "ctrl+shift" extra')
    _issue('press "ctrl + s"')


def test_hold_and_release() -> None:
    assert _command("hold shift").args == {"key": "shift"}
    assert _command("hold control").args == {"key": "ctrl"}
    assert _command("release alt").args == {"key": "alt"}
    assert _command("release F5").args == {"key": "f5"}
    _issue("hold")
    _issue("hold ctrl+a")
    _issue("release a b")
    _issue("hold unknownkey")


def test_wait_validation() -> None:
    assert _command("wait 0").args == {"ms": 0}
    assert _command(f"wait {MAX_WAIT_MS}").args == {"ms": MAX_WAIT_MS}
    assert _command("wait 250").args == {"ms": 250}
    _issue("wait")
    _issue("wait 1 2")
    _issue("wait -1")
    _issue(f"wait {MAX_WAIT_MS + 1}")
    _issue("wait 1.5")
    _issue("wait abc")


def test_inspect_and_copy() -> None:
    for verb in ("inspect", "copy"):
        assert _command(f"{verb} 1 2 300 400.5").args == {
            "x": 1.0,
            "y": 2.0,
            "w": 300.0,
            "h": 400.5,
        }
        _issue(f"{verb} 1 2 3")
        _issue(f"{verb} 1 2 3 4 5")
        _issue(f"{verb} 1 2 3 nope")


def test_find_open_focus() -> None:
    assert _command('find "Save changes"').args == {"query": "Save changes"}
    assert _command('open "https://example.com"').args == {
        "target": "https://example.com"
    }
    assert _command('open "C:\\Program Files\\App"').args == {
        "target": r"C:\Program Files\App"
    }
    assert _command('open "mailto:me@example.com"').args == {
        "target": "mailto:me@example.com"
    }
    assert _command("focus #3").args == {"element": 3}
    _issue("find")
    _issue('find "a" "b"')
    _issue("open")
    _issue("focus 3")
    _issue("focus #0")


def test_say_done_note_and_limits() -> None:
    assert _command('say "hello there"').args == {"text": "hello there"}
    assert _command('done "paid the bill"').args == {"text": "paid the bill"}
    assert _command('note "user prefers dark mode"').args == {
        "text": "user prefers dark mode"
    }
    assert _command(f'say "{"x" * MAX_SAY_CHARS}"').args == {"text": "x" * MAX_SAY_CHARS}
    _issue(f'say "{"x" * (MAX_SAY_CHARS + 1)}"')
    assert _command(f'done "{"x" * MAX_DONE_CHARS}"').args == {
        "text": "x" * MAX_DONE_CHARS
    }
    _issue(f'done "{"x" * (MAX_DONE_CHARS + 1)}"')
    assert _command(f'note "{"x" * MAX_NOTE_CHARS}"').args == {
        "text": "x" * MAX_NOTE_CHARS
    }
    _issue(f'note "{"x" * (MAX_NOTE_CHARS + 1)}"')
    _issue("say")
    _issue("done")
    _issue("note")


def test_annotation_verbs_all_forms() -> None:
    assert _command('point 1.5 2.5 "here"').args == {
        "kind": "point",
        "x": 1.5,
        "y": 2.5,
        "text": "here",
    }
    assert _command("point 1 2").args == {"kind": "point", "x": 1.0, "y": 2.0, "text": ""}
    assert _command('point #4 "button"').args == {
        "kind": "point",
        "element": 4,
        "text": "button",
    }
    assert _command("point #4").args == {"kind": "point", "element": 4, "text": ""}
    assert _command('box 1 2 3 4 "rect"').args == {
        "kind": "box",
        "x": 1.0,
        "y": 2.0,
        "w": 3.0,
        "h": 4.0,
        "text": "rect",
    }
    assert _command("highlight 5 6 7 8").args == {
        "kind": "highlight",
        "x": 5.0,
        "y": 6.0,
        "w": 7.0,
        "h": 8.0,
        "text": "",
    }
    assert _command('circle 10 20 30 "round"').args == {
        "kind": "circle",
        "x": 10.0,
        "y": 20.0,
        "r": 30.0,
        "text": "round",
    }
    assert _command('ellipse -1 -2 3.5 4.5 "oval"').args == {
        "kind": "ellipse",
        "x": -1.0,
        "y": -2.0,
        "w": 3.5,
        "h": 4.5,
        "text": "oval",
    }
    assert _command('arrow 1 2 3 4 "go"').args == {
        "kind": "arrow",
        "x1": 1.0,
        "y1": 2.0,
        "x2": 3.0,
        "y2": 4.0,
        "text": "go",
    }
    assert _command('step 10 20 "Click here"').args == {
        "kind": "step",
        "x": 10.0,
        "y": 20.0,
        "text": "Click here",
    }
    assert _command('step "Click here"').args == {"kind": "step", "text": "Click here"}
    assert _command('label 7 8 "Menu"').args == {
        "kind": "label",
        "x": 7.0,
        "y": 8.0,
        "text": "Menu",
    }
    assert _command("clear").args == {"kind": "clear"}


def test_annotation_argument_validation_and_label_limits() -> None:
    _issue("point 1")
    _issue("point 1 2 a b")
    _issue("point #0")
    _issue("box 1 2 3")
    _issue('box 1 2 3 4 "a" "b"')
    _issue("highlight 1 2 3")
    _issue("circle 1 2")
    _issue("ellipse 1 2 3")
    _issue("arrow 1 2 3")
    _issue("step")
    _issue("step 1 2")
    _issue('step 1 2 "a" "b"')
    _issue("label 1 2")
    _issue('label 1 2 "a" "b"')
    _issue("clear extra")

    ok_label = "y" * 120
    assert _command(f'point 1 2 "{ok_label}"').args["text"] == ok_label
    too_long = "y" * 121
    _issue(f'point 1 2 "{too_long}"')
    _issue(f'step "{too_long}"')
    _issue(f'label 1 2 "{too_long}"')


def test_annotation_limit_counts_non_clear_commands() -> None:
    lines = [f"point {i} {i}" for i in range(1, MAX_ANNOTATIONS_PER_SCRIPT + 1)]
    parsed = parse_script("\n".join(lines))
    assert parsed.issues == []
    assert len(parsed.commands) == MAX_ANNOTATIONS_PER_SCRIPT

    parsed = parse_script("\n".join([*lines, "box 1 2 3 4"]))
    assert len(parsed.commands) == MAX_ANNOTATIONS_PER_SCRIPT
    assert len(parsed.issues) == 1
    assert parsed.issues[0].line == MAX_ANNOTATIONS_PER_SCRIPT + 1
    assert "annotation" in parsed.issues[0].error.lower()

    # clear is not counted as a drawn annotation.
    with_clear = parse_script("\n".join([*lines[:5], "clear", "point 9 9"]))
    assert with_clear.issues == []
    assert [cmd.verb for cmd in with_clear.commands] == ["point"] * 5 + [
        "clear",
        "point",
    ]
    assert "point" in ANNOTATION_VERBS and "clear" not in ANNOTATION_VERBS


def test_task_verbs() -> None:
    assert _command('task add "Buy milk"').args == {"action": "add", "title": "Buy milk"}
    assert _command("task done 2").args == {"action": "done", "index": 2}
    assert _command("task activate 1").args == {"action": "activate", "index": 1}
    assert _command("task list").args == {"action": "list"}
    _issue("task")
    _issue("task bogus")
    _issue("task add")
    _issue('task add ""')
    _issue('task add "a" "b"')
    _issue("task done")
    _issue("task done 0")
    _issue("task done -1")
    _issue("task done 1.5")
    _issue("task done abc")
    _issue("task activate")
    _issue("task activate 0")
    _issue("task list extra")


def test_unknown_verbs_and_malformed_lines() -> None:
    line_no = 4
    issue = _issue("bogus 1 2", line_no=line_no)
    assert issue.line == line_no
    assert issue.raw == "bogus 1 2"
    assert "unknown verb" in issue.error.lower()
    _issue('"move" 1 2')
    unterminated = _issue('open "https://example.com')
    assert "unterminated" in unterminated.error.lower()
    unterminated = _issue(r'type "trailing \\')
    assert "unterminated" in unterminated.error.lower()


def test_parse_command_blank_and_comment_lines_report_issue() -> None:
    issue = _issue("   # just a comment")
    assert "empty" in issue.error.lower()
    issue = _issue("   ")
    assert "empty" in issue.error.lower()


def test_valid_lines_around_bad_lines_are_still_parsed() -> None:
    script = (
        "# header\n"
        "move 1 2\n"
        "wait nope\n"
        "click 5 6 right x2\n"
        "bogus\n"
        "\n"
        'say "still here"'
    )
    parsed = parse_script(script)
    assert [cmd.verb for cmd in parsed.commands] == ["move", "click", "say"]
    assert [cmd.line for cmd in parsed.commands] == [2, 4, 7]
    assert [issue.line for issue in parsed.issues] == [3, 5]
    assert all(isinstance(issue, ParseIssue) for issue in parsed.issues)


def test_script_line_limit_reports_issue_for_each_extra_line() -> None:
    lines = ["wait 1"] * MAX_SCRIPT_LINES
    parsed = parse_script("\n".join(lines))
    assert len(parsed.commands) == MAX_SCRIPT_LINES
    assert parsed.issues == []

    extras = ["wait 2", "wait 3"]
    parsed = parse_script("\n".join([*lines, *extras]))
    assert len(parsed.commands) == MAX_SCRIPT_LINES
    assert [issue.line for issue in parsed.issues] == [
        MAX_SCRIPT_LINES + 1,
        MAX_SCRIPT_LINES + 2,
    ]
    assert all("maximum" in issue.error.lower() for issue in parsed.issues)


def test_parse_issue_to_dict_and_command_to_dict() -> None:
    issue = ParseIssue(line=3, raw="bogus", error="Unknown verb: 'bogus'.")
    assert issue.to_dict() == {
        "line": 3,
        "raw": "bogus",
        "error": "Unknown verb: 'bogus'.",
    }
    cmd = ActCommand(line=1, verb="move", raw="move 1 2", args={"x": 1.0, "y": 2.0})
    assert cmd.to_dict() == {
        "line": 1,
        "verb": "move",
        "raw": "move 1 2",
        "args": {"x": 1.0, "y": 2.0},
    }
    script = ParsedScript(commands=[cmd], issues=[issue])
    assert script.to_dict() == {
        "commands": [cmd.to_dict()],
        "issues": [issue.to_dict()],
    }


def test_models_to_dict_and_pending_confirmation() -> None:
    assert ACT_MODES == ("dry_run", "background", "drive", "guide")

    decision = GateDecision(verdict="confirm", risk="high", reason="Needs approval.")
    assert decision.category == "action"
    assert decision.to_dict() == {
        "verdict": "confirm",
        "risk": "high",
        "reason": "Needs approval.",
        "category": "action",
    }

    annotation = Annotation(kind="point", x=1.0, y=2.0, text="here")
    assert annotation.color == "accent"
    annotation_dict = annotation.to_dict()
    assert annotation_dict["kind"] == "point"
    assert annotation_dict["x"] == 1.0
    assert annotation_dict["w"] is None
    assert annotation_dict["text"] == "here"
    assert annotation_dict["color"] == "accent"

    outcome = CommandOutcome(line=1, raw="point 1 2", verb="point", status="annotated")
    assert outcome.data == {}
    outcome.annotation = annotation
    outcome_dict = outcome.to_dict()
    assert outcome_dict["annotation"] == annotation.to_dict()
    assert outcome_dict["status"] == "annotated"
    assert outcome_dict["data"] == {}

    plain_outcome = CommandOutcome(line=2, raw="wait 5", verb="wait", status="planned")
    assert plain_outcome.to_dict()["annotation"] is None

    first = PendingConfirmation(
        id="abc",
        command_line=2,
        command_raw="press enter",
        reason="Dangerous",
        expires_at=100.0,
        ttl_s=30.0,
    )
    second = PendingConfirmation(
        id="def",
        command_line=3,
        command_raw="click 1 2",
        reason="Other",
        expires_at=200.0,
        ttl_s=10.0,
    )
    assert first.to_dict() == {
        "id": "abc",
        "command_line": 2,
        "command_raw": "press enter",
        "reason": "Dangerous",
        "expires_at": 100.0,
        "ttl_s": 30.0,
    }
    expected_ms = 30000
    assert first.remaining_ms(now=70.0) == expected_ms
    assert first.remaining_ms(now=100.0) == 0
    assert first.remaining_ms(now=500.0) == 0
    assert second.id == "def"
    future = PendingConfirmation(
        id="future",
        command_line=1,
        command_raw="wait 1",
        reason="Test",
        expires_at=time.time() + 10.0,
        ttl_s=10.0,
    )
    assert future.remaining_ms() > 0


def test_run_result_to_dict_and_defaults() -> None:
    annotation = Annotation(kind="point", x=1.0, y=2.0, text="here")
    outcome = CommandOutcome(
        line=1,
        raw="point 1 2",
        verb="point",
        status="annotated",
        annotation=annotation,
    )
    pending = PendingConfirmation(
        id="abc",
        command_line=2,
        command_raw="press enter",
        reason="Dangerous",
        expires_at=100.0,
        ttl_s=30.0,
    )
    result = ActRunResult(
        ok=True,
        mode="dry_run",
        outcomes=[outcome],
        annotations=[annotation],
    )
    assert result.pending is None
    first_result = ActRunResult(ok=True, mode="drive", outcomes=[], annotations=[])
    second_result = ActRunResult(ok=True, mode="guide", outcomes=[], annotations=[])
    first_result.spoken.append("hi")
    first_result.notes.append("n")
    first_result.telemetry["dispatch_ms"] = 1.0
    assert second_result.spoken == []
    assert second_result.notes == []
    assert second_result.telemetry == {}
    result_dict: dict[str, Any] = result.to_dict()
    assert result_dict["ok"] is True
    assert result_dict["mode"] == "dry_run"
    assert result_dict["outcomes"] == [outcome.to_dict()]
    assert result_dict["annotations"] == [annotation.to_dict()]
    assert result_dict["pending"] is None
    assert result_dict["done"] is None

    pending_result = ActRunResult(
        ok=True,
        mode="drive",
        outcomes=[],
        annotations=[],
        pending=pending,
        spoken=["ok"],
        notes=["n1"],
        done="finished",
        telemetry={"commands": 1},
    )
    pending_dict = pending_result.to_dict()
    assert pending_dict["pending"] == pending.to_dict()
    assert pending_dict["spoken"] == ["ok"]
    assert pending_dict["notes"] == ["n1"]
    assert pending_dict["done"] == "finished"
    assert pending_dict["telemetry"] == {"commands": 1}
