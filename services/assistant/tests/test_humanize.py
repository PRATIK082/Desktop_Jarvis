"""Hermetic tests for jarvis.orchestration.humanize."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone

import pytest

from jarvis.orchestration.humanize import (
    CONFIRMATION_QUESTION_PATTERN,
    format_spoken_datetime,
    humanize_reply,
    is_confirmation_question,
    is_confirmation_utterance,
    strip_model_artifacts,
)

_EXPECTED_HUMAN_DT = "It's Thursday, 17 December 2026, 9:34 PM."
_IST = timezone(timedelta(hours=5, minutes=30))
_SPOKEN_SHAPE = re.compile(
    r"^It's [A-Z][a-z]+, \d{1,2} [A-Z][a-z]+ \d{4}, \d{1,2}:\d{2} (?:AM|PM)\.$"
)


def _naive(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute)  # noqa: DTZ001 - naive wall-clock input


# ---------------------------------------------------------------------------
# format_spoken_datetime
# ---------------------------------------------------------------------------


def test_format_naive_datetime_matches_human_example() -> None:
    assert format_spoken_datetime(_naive(2026, 12, 17, 21, 34)) == _EXPECTED_HUMAN_DT


@pytest.mark.parametrize(
    ("hour", "minute", "expected_suffix"),
    [
        (0, 5, "12:05 AM."),
        (9, 5, "9:05 AM."),
        (12, 0, "12:00 PM."),
        (13, 5, "1:05 PM."),
        (23, 59, "11:59 PM."),
    ],
)
def test_format_12_hour_clock(hour: int, minute: int, expected_suffix: str) -> None:
    rendered = format_spoken_datetime(_naive(2026, 12, 17, hour, minute))
    assert rendered.endswith(f", {expected_suffix}")


def test_format_single_digit_day_has_no_leading_zero() -> None:
    rendered = format_spoken_datetime(_naive(2026, 12, 5, 7, 5))
    assert rendered == "It's Saturday, 5 December 2026, 7:05 AM."


def test_format_aware_datetime_converts_to_requested_offset() -> None:
    utc_value = datetime(2026, 12, 17, 16, 4, tzinfo=UTC)
    assert format_spoken_datetime(utc_value, tz_name="+05:30") == _EXPECTED_HUMAN_DT


def test_format_aware_datetime_converts_to_utc() -> None:
    ist_value = datetime(2026, 12, 17, 21, 34, tzinfo=_IST)
    rendered = format_spoken_datetime(ist_value, tz_name="UTC")
    assert rendered == "It's Thursday, 17 December 2026, 4:04 PM."


def test_format_iso_string_with_z_and_offset() -> None:
    assert format_spoken_datetime("2026-12-17T16:04:00Z", tz_name="+05:30") == _EXPECTED_HUMAN_DT
    rendered = format_spoken_datetime("2026-12-17T21:34:00+05:30", tz_name="UTC")
    assert rendered == "It's Thursday, 17 December 2026, 4:04 PM."


def test_format_naive_iso_string_is_wall_clock() -> None:
    assert format_spoken_datetime("2026-12-17T21:34:00") == _EXPECTED_HUMAN_DT
    assert format_spoken_datetime("2026-12-17 21:34:00") == _EXPECTED_HUMAN_DT


def test_format_none_uses_now_without_iso_syntax() -> None:
    rendered = format_spoken_datetime()
    assert _SPOKEN_SHAPE.match(rendered)
    assert not re.search(r"\d{4}-\d{2}-\d{2}T", rendered)
    assert "+" not in rendered


def test_format_unparseable_string_falls_back_to_original() -> None:
    assert format_spoken_datetime("tomorrow at nine") == "tomorrow at nine"
    assert format_spoken_datetime("not-a-date") == "not-a-date"
    assert format_spoken_datetime("") == ""


def test_format_invalid_timezone_falls_back_to_wall_clock() -> None:
    naive = _naive(2026, 12, 17, 21, 34)
    assert format_spoken_datetime(naive, tz_name="Not/AZone") == _EXPECTED_HUMAN_DT
    assert format_spoken_datetime(naive, tz_name="+99:00") == _EXPECTED_HUMAN_DT
    aware = datetime(2026, 12, 17, 21, 34, tzinfo=UTC)
    assert _SPOKEN_SHAPE.match(format_spoken_datetime(aware, tz_name="Not/AZone"))


# ---------------------------------------------------------------------------
# strip_model_artifacts
# ---------------------------------------------------------------------------


def test_strip_literal_tool_calls_wrapper_extracts_text() -> None:
    raw = '(tool_calls=[],"text":"I\'ve opened Excel.")'
    assert strip_model_artifacts(raw) == "I've opened Excel."


def test_strip_literal_wrapper_with_actual_tool_calls() -> None:
    raw = (
        '(tool_calls=[{"tool_id": "office_document", '
        '"arguments": {"action": "list_sheets"}}],"text":"Here are the sheets.")'
    )
    assert strip_model_artifacts(raw) == "Here are the sheets."


def test_strip_literal_wrapper_decodes_escaped_quotes() -> None:
    raw = r'(tool_calls=[],"text":"He said \"hello\" to me.")'
    assert strip_model_artifacts(raw) == 'He said "hello" to me.'


def test_strip_python_dict_repr_extracts_text() -> None:
    assert strip_model_artifacts("{'tool_calls': [], 'text': 'Workbook saved.'}") == (
        "Workbook saved."
    )
    escaped = r"{'tool_calls': [], 'text': 'It\'s done.'}"
    assert strip_model_artifacts(escaped) == "It's done."


def test_strip_parenthesized_dict_and_single_quoted_literal() -> None:
    assert strip_model_artifacts("({'tool_calls': [], 'text': 'All set.'})") == "All set."
    assert strip_model_artifacts("(tool_calls=[], text='Python style single.')") == (
        "Python style single."
    )


def test_strip_nested_wrapper_extracts_inner_text() -> None:
    raw = '{"tool_calls": [], "text": "(tool_calls=[],\\"text\\":\\"Nested done.\\")"}'
    assert strip_model_artifacts(raw) == "Nested done."


def test_strip_fenced_json_wrapper_extracts_text() -> None:
    raw = '```json\n{"tool_calls": [], "text": "Fenced answer."}\n```'
    assert strip_model_artifacts(raw) == "Fenced answer."


def test_strip_fenced_tool_call_with_empty_text_returns_empty() -> None:
    raw = (
        '```json\n{"tool_calls": [{"tool_id": "open_url", '
        '"arguments": {"url": "https://example.com"}}], "text": ""}\n```'
    )
    assert strip_model_artifacts(raw) == ""


def test_strip_unfenced_json_wrapper_preserves_surrounding_prose() -> None:
    raw = 'Sure. {"tool_calls": [], "text": "Opening Excel now."}'
    assert strip_model_artifacts(raw) == "Sure. Opening Excel now."


def test_strip_raw_tool_shaped_json_and_lists() -> None:
    raw = 'I will open it. {"tool_calls": [{"id": "open_url"}]}'
    assert strip_model_artifacts(raw) == "I will open it."
    assert strip_model_artifacts('{"action": "get_top_news", "args": {"query": "India"}}') == ""
    assert strip_model_artifacts('[{"tool_id": "open_url", "arguments": {}}]') == ""


def test_strip_fenced_tool_shaped_action_json() -> None:
    raw = '```json\n{"action": "get_top_news", "args": {}}\n```'
    assert strip_model_artifacts(raw) == ""


def test_strip_bare_tool_calls_assignment() -> None:
    assert strip_model_artifacts("tool_calls=[]") == ""
    assert strip_model_artifacts("tool_calls=[] Opened Excel.") == "Opened Excel."


def test_strip_preserves_ordinary_prose_json_and_code_fence() -> None:
    prose = "It's Thursday, 17 December 2026, 9:34 PM."
    assert strip_model_artifacts(prose) == prose
    ordinary_json = '{"name": "Alice", "age": 30}'
    assert strip_model_artifacts(ordinary_json) == ordinary_json
    assert strip_model_artifacts("[1, 2, 3]") == "[1, 2, 3]"
    code = "Here is code:\n```python\nprint('hello')\n```\nDone."
    assert strip_model_artifacts(code) == code


def test_strip_empty_and_whitespace_only() -> None:
    assert strip_model_artifacts("") == ""
    assert strip_model_artifacts("   ") == ""


def test_strip_malformed_wrapper_never_leaks_wrapper_syntax() -> None:
    raw = '{"tool_calls": [], "text": "He said "hi""}'
    cleaned = strip_model_artifacts(raw)
    assert "tool_calls" not in cleaned
    assert '"text"' not in cleaned
    assert cleaned.startswith("He said")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('(tool_calls=[], "extra": 1, "text": "Hello")', "Hello"),
        ('(tool_calls=[],"text":"Hi","extra":1)', "Hi"),
        (
            '(tool_calls=[{"tool_id": "office_document", "arguments": {}}], '
            '"extra": true, "text": "Done.")',
            "Done.",
        ),
        ('(tool_calls=[], "text": "Hello", "extra": [1, 2])', "Hello"),
        (r'(tool_calls=[], "text": "He said \"hi\"", "extra": 1)', 'He said "hi"'),
        ('tool_calls=[], "extra": 1, "text": "Bare wrapper."', "Bare wrapper."),
    ],
)
def test_strip_assignment_wrapper_with_extra_fields(raw: str, expected: str) -> None:
    cleaned = strip_model_artifacts(raw)
    assert cleaned == expected
    assert "tool_calls" not in cleaned
    assert '"extra"' not in cleaned
    assert '"text"' not in cleaned


# ---------------------------------------------------------------------------
# Confirmation detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "utterance",
    [
        "yes",
        "Yes!",
        "YES.",
        "yeah",
        "yep",
        "go ahead",
        "Go ahead please.",
        "do it",
        "ok do it",
        "Okay, do it.",
        "correct",
        "confirmed",
        "confirm",
        "please proceed",
        "proceed",
        "sure",
        "Sure!",
        "please go ahead and do it",
        "yes please",
        "of course",
        "absolutely",
        "approved",
        "let's do it",
        "sure thing",
        "sounds good",
        "works for me",
        "yes it is",
        "that's correct",
        "great",
        "perfect",
        "haan",
        "Haan ji",
        "haan ji, kar do.",
        "ji",
        "Ji haan",
        "theek hai",
        "thik hai",
        "bilkul",
        "zaroor",
        "chalo",
        "sahi hai",
        "aage badho",
        "karo",
        "kar do",
        "\u0939\u093e\u0902",
        "\u091c\u0940 \u0939\u093e\u0902",
        "\u0920\u0940\u0915 \u0939\u0948",
        "\u0915\u0930 \u0926\u094b",
    ],
)
def test_is_confirmation_utterance_true_cases(utterance: str) -> None:
    assert is_confirmation_utterance(utterance)


@pytest.mark.parametrize(
    "utterance",
    [
        "",
        "   ",
        "no",
        "No thanks.",
        "nope",
        "nahi",
        "nahi karo",
        "mat karo",
        "cancel",
        "stop",
        "wait",
        "not now",
        "don't do it",
        "yes, but close the other workbook first",
        "open excel",
        "what time is it?",
        "yes or no",
        "maybe",
        "could you open Excel?",
        "I think so",
        "thank you",
        "\u0928\u0939\u0940\u0902",
    ],
)
def test_is_confirmation_utterance_false_cases(utterance: str) -> None:
    assert not is_confirmation_utterance(utterance)


@pytest.mark.parametrize(
    "message",
    [
        "Please confirm if this is correct.",
        "Please confirm.",
        "Would you like me to open Excel?",
        "Would you like me to go ahead?",
        "I have prepared it, shall I save it?",
        "I have prepared the workbook, should I save it?",
        "Ready, should we continue?",
        "I finished the summary, so should I send it?",
        "Prepared, should we go ahead?",
        "Shall I close the workbook?",
        "Shall we proceed?",
        "Should we continue?",
        "Do you want me to save it?",
        "Should I proceed?",
        "Okay, should I proceed?",
        "So, should we go ahead?",
        "Is this correct?",
        "Confirm?",
        "Do you want me to delete that sheet?",
        "Please confirm that you want to proceed.",
        "Want me to add a sheet?",
        "Let me know if you want me to continue.",
        "I need your confirmation before continuing. Say confirm or cancel.",
        "Thik hai?",
        "Kya main aage badhu?",
    ],
)
def test_is_confirmation_question_true_cases(message: str) -> None:
    assert is_confirmation_question(message)


@pytest.mark.parametrize(
    "message",
    [
        "",
        "   ",
        "Excel is open.",
        "I confirmed the workbook is saved.",
        "Done. The sheet was added.",
        "There is nothing waiting for confirmation.",
        "What time is it?",
        "What should I do?",
        "Which workbook should I use?",
        "For which workbook should I use this format?",
        "Do you know which workbook should I use?",
        "Which workbook shall I use?",
        "How should I format the header?",
        "When should I save the file?",
        "Where should I put the new sheet?",
        "Who should I send it to?",
        "I will proceed.",
        "The file was saved successfully.",
        "You should open the workbook.",
        "Would you like some tea?",
        "Would you like to know more?",
        "Would you like to see the list of sheets?",
        "Would you like to learn more about Excel?",
        "Do you want to know more?",
    ],
)
def test_is_confirmation_question_false_cases(message: str) -> None:
    assert not is_confirmation_question(message)


def test_confirmation_question_pattern_is_exported_regex_string() -> None:
    assert isinstance(CONFIRMATION_QUESTION_PATTERN, str)
    assert re.search(CONFIRMATION_QUESTION_PATTERN, "Please confirm.", re.IGNORECASE)
    assert re.search(CONFIRMATION_QUESTION_PATTERN, "Shall I continue?", re.IGNORECASE)
    assert re.search(
        CONFIRMATION_QUESTION_PATTERN,
        "I have prepared it, shall I save it?",
        re.IGNORECASE,
    )
    assert not re.search(CONFIRMATION_QUESTION_PATTERN, "Excel is open.", re.IGNORECASE)
    assert not re.search(
        CONFIRMATION_QUESTION_PATTERN, "Which workbook should I use?", re.IGNORECASE
    )
    assert not re.search(
        CONFIRMATION_QUESTION_PATTERN, "Would you like to know more?", re.IGNORECASE
    )


# ---------------------------------------------------------------------------
# humanize_reply
# ---------------------------------------------------------------------------


def test_humanize_reply_strips_artifact_and_collapses_whitespace() -> None:
    raw = '(tool_calls=[],"text":"  All   done.  ")'
    assert humanize_reply(raw) == "All done."


def test_humanize_reply_turns_embedded_newlines_into_spaces() -> None:
    raw = r'(tool_calls=[],"text":"Line one.\nLine two.")'
    assert humanize_reply(raw) == "Line one. Line two."


def test_humanize_reply_collapses_paragraphs_in_prose() -> None:
    assert humanize_reply("Hello\n\n   world.") == "Hello world."


def test_humanize_reply_preserves_code_fence() -> None:
    raw = "Fixed it:\n```python\nx = 1\nprint(x)\n```"
    result = humanize_reply(raw)
    assert "```python\nx = 1\nprint(x)\n```" in result
    assert result.startswith("Fixed it:")


def test_humanize_reply_returns_empty_for_tool_only_wrapper() -> None:
    assert humanize_reply('{"tool_calls": [], "text": ""}') == ""
    assert humanize_reply('```json\n{"tool_calls": [{"tool_id": "x", "arguments": {}}]}\n```') == ""


def test_humanize_reply_never_leaks_wrapper_syntax() -> None:
    raw = 'Opening it now. (tool_calls=[{"tool_id": "open_application"}],"text":"Done.")'
    result = humanize_reply(raw)
    assert "tool_calls" not in result
    assert '"text"' not in result
    assert "Opening it now." in result
    assert "Done." in result
