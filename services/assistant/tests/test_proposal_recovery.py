"""Tests for tolerant JSON extraction and pseudo-text proposal recovery."""

from __future__ import annotations

import json
from typing import Any, cast

from jarvis.orchestration.proposal_recovery import extract_json_object, recover_proposal

TOOL_IDS = {
    "act",
    "web_search",
    "open_url",
    "open_application",
    "type_text",
    "get_current_datetime",
    "multi",
}

REQUIRED = {
    "act": ["script"],
    "web_search": ["query"],
    "open_url": ["url"],
    "open_application": ["name"],
    "type_text": ["text"],
    "multi": ["a", "b"],
}


# ── extract_json_object ──────────────────────────────────────────────────────


def test_extract_raw_json_object() -> None:
    assert extract_json_object('{"tool_calls": [], "text": "hi"}') == {
        "tool_calls": [],
        "text": "hi",
    }


def test_extract_fenced_json_object() -> None:
    text = 'Here you go:\n```json\n{"name": "web_search", "arguments": {"query": "x"}}\n```'
    assert extract_json_object(text) == {
        "name": "web_search",
        "arguments": {"query": "x"},
    }


def test_extract_embedded_json_object_after_prose_and_invalid_braces() -> None:
    text = 'thinking {broken } then {"a": 1} and {"b": 2}'
    assert extract_json_object(text) == {"a": 1}


def test_extract_ignores_array_and_returns_next_object() -> None:
    assert extract_json_object('[1, 2, 3] {"ok": true}') == {"ok": True}
    assert extract_json_object("[1, 2, 3]") is None


def test_extract_respects_braces_and_escaped_quotes_in_strings() -> None:
    payload = '{"text": "a } { \\"quoted\\" and }", "nested": {"k": "v"}}'
    assert extract_json_object(payload) == {
        "text": 'a } { "quoted" and }',
        "nested": {"k": "v"},
    }


def test_extract_handles_escaped_backslashes_before_quotes() -> None:
    payload = '{"path": "C:\\\\temp\\\\", "x": "a\\\\\\"b"}'
    parsed = extract_json_object(payload)
    assert parsed == {"path": "C:\\temp\\", "x": 'a\\"b'}


def test_extract_returns_none_for_malformed_or_incomplete_text() -> None:
    assert extract_json_object("") is None
    assert extract_json_object("no json here") is None
    assert extract_json_object('{"unclosed": true') is None
    assert extract_json_object("{not valid json}") is None
    assert extract_json_object("```json\n{'single': 'quotes'}\n```") is None


def test_extract_never_raises_for_non_string_input() -> None:
    assert extract_json_object(cast(Any, None)) is None
    assert extract_json_object(cast(Any, 123)) is None


# ── recover_proposal: structured JSON forms ──────────────────────────────────


def test_recover_canonical_proposal_drops_text() -> None:
    text = (
        '{"tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}], "text": "sure"}'
    )
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }


def test_recover_embedded_and_fenced_proposals() -> None:
    fenced = (
        "I will do that now:\n"
        "```json\n"
        '{"tool_calls": [{"tool_id": "web_search", "arguments": {"query": "news"}}], "text": ""}\n'
        "```\n"
        "Done."
    )
    expected = {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "news"}}],
        "text": "",
    }
    assert recover_proposal(fenced, tool_ids=TOOL_IDS, required_args=REQUIRED) == expected


def test_recover_proposal_with_multiple_calls() -> None:
    text = (
        '{"tool_calls": ['
        '{"tool_id": "act", "arguments": {"script": "click #1"}},'
        '{"tool_id": "web_search", "arguments": {"query": "docs"}}'
        "]}"
    )
    recovered = recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED)
    assert recovered == {
        "tool_calls": [
            {"tool_id": "act", "arguments": {"script": "click #1"}},
            {"tool_id": "web_search", "arguments": {"query": "docs"}},
        ],
        "text": "",
    }


def test_recover_openai_style_name_arguments_string() -> None:
    text = '{"name": "web_search", "arguments": "{\\"query\\": \\"python docs\\"}"}'
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }


def test_recover_openai_nested_function_tool_calls() -> None:
    payload = {
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "act",
                    "arguments": json.dumps({"script": "open gmail\nclick #1"}),
                },
            }
        ]
    }
    assert recover_proposal(json.dumps(payload), tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "open gmail\nclick #1"}}],
        "text": "",
    }


def test_recover_openai_style_arguments_plain_script_or_query() -> None:
    act_text = '{"name": "act", "arguments": "open gmail"}'
    assert recover_proposal(act_text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "open gmail"}}],
        "text": "",
    }
    search_text = '{"name": "web_search", "arguments": "python docs"}'
    assert recover_proposal(
        search_text, tool_ids=TOOL_IDS, required_args={"web_search": ["query"]}
    ) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }


def test_recover_openai_arguments_pseudo_pairs() -> None:
    text = '{"name": "web_search", "arguments": "query=\\"python docs\\""}'
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }


def test_recover_single_tool_id_arguments_object() -> None:
    text = '{"tool_id": "open_url", "arguments": {"url": "https://example.com"}}'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "open_url", "arguments": {"url": "https://example.com"}}],
        "text": "",
    }


def test_recover_single_call_with_inline_arguments() -> None:
    act_text = '{"tool_id": "act", "script": "click #1"}'
    assert recover_proposal(act_text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }
    generic = '{"tool": "open_url", "url": "https://example.com"}'
    assert recover_proposal(generic, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "open_url", "arguments": {"url": "https://example.com"}}],
        "text": "",
    }


def test_recover_single_call_arguments_string_for_act() -> None:
    text = '{"tool_id": "act", "arguments": "type #1 \\"hi\\""}'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": 'type #1 "hi"'}}],
        "text": "",
    }


def test_recover_single_call_with_single_unknown_argument_key_for_act() -> None:
    text = '{"name": "act", "arguments": {"command": "click #1"}}'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }


def test_recover_unwraps_nested_args_wrapper() -> None:
    text = '{"tool_calls": [{"tool_id": "web_search", "arguments": {"args": {"query": "x"}}}]}'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "x"}}],
        "text": "",
    }


def test_recover_arguments_list_for_act_and_json_string_scalar() -> None:
    list_text = '{"name": "act", "arguments": ["open gmail", "click #1"]}'
    assert recover_proposal(list_text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "open gmail\nclick #1"}}],
        "text": "",
    }
    scalar_text = '{"name": "act", "arguments": "\\"click #1\\""}'
    assert recover_proposal(scalar_text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }


def test_recover_normalizes_case_insensitive_tool_id() -> None:
    text = '{"tool_calls": [{"tool_id": "Web_Search", "arguments": {"query": "x"}}]}'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "x"}}],
        "text": "",
    }


def test_recover_skips_unknown_calls_but_keeps_known_ones() -> None:
    text = (
        '{"tool_calls": ['
        '{"tool_id": "unknown_tool", "arguments": {}},'
        '{"tool_id": "web_search", "arguments": {"query": "x"}}'
        "]}"
    )
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "x"}}],
        "text": "",
    }
    unknown_only = '{"tool_calls": [{"tool_id": "nope", "arguments": {}}]}'
    assert recover_proposal(unknown_only, tool_ids=TOOL_IDS) is None


def test_recover_returns_none_for_empty_or_unusable_json() -> None:
    assert recover_proposal('{"tool_calls": [], "text": "hello"}', tool_ids=TOOL_IDS) is None
    assert recover_proposal('{"text": "hello"}', tool_ids=TOOL_IDS) is None
    assert recover_proposal('```json\n{"broken": }\n```', tool_ids=TOOL_IDS) is None
    assert recover_proposal("", tool_ids=TOOL_IDS) is None
    assert recover_proposal("just a plain answer", tool_ids=TOOL_IDS) is None


def test_recover_uses_later_json_object_when_first_is_unrelated() -> None:
    text = (
        'Note {"unrelated": true} then '
        '{"tool_calls": [{"tool_id": "web_search", "arguments": {"query": "x"}}]}'
    )
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "x"}}],
        "text": "",
    }


def test_recover_returns_none_when_no_tool_ids_available() -> None:
    text = '{"tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}]}'
    assert recover_proposal(text, tool_ids=set()) is None


# ── recover_proposal: pseudo act text ────────────────────────────────────────


def test_recover_pseudo_act_quoted_script_lines() -> None:
    text = r'act "open gmail" "click #1" "type #1 \"hi\""'
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [
            {
                "tool_id": "act",
                "arguments": {"script": 'open gmail\nclick #1\ntype #1 "hi"'},
            }
        ],
        "text": "",
    }


def test_recover_pseudo_act_quoted_piece_without_verb_stays_one_line() -> None:
    text = 'act "hello world" "click #1"'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "hello world\nclick #1"}}],
        "text": "",
    }


def test_recover_pseudo_act_ignores_trailing_notes() -> None:
    quoted_note = 'act "click #1" (then wait for the page to load)'
    assert recover_proposal(quoted_note, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }
    bare_note = 'act "click #1" and then explain what happened'
    assert recover_proposal(bare_note, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }
    semicolon_note = 'act "click #1";'
    assert recover_proposal(semicolon_note, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }


def test_recover_pseudo_act_single_quotes_and_paren_call() -> None:
    single = "act 'open gmail' 'click #1'"
    assert recover_proposal(single, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "open gmail\nclick #1"}}],
        "text": "",
    }
    paren = 'act("open gmail", "click #1") extra note'
    assert recover_proposal(paren, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "open gmail\nclick #1"}}],
        "text": "",
    }


def test_recover_pseudo_act_unquoted_script_requires_known_verb() -> None:
    assert recover_proposal("act click #1", tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }
    assert recover_proposal("act as a helpful assistant", tool_ids=TOOL_IDS) is None


def test_recover_pseudo_act_mixed_bare_prefix_and_quoted_argument() -> None:
    text = 'act type "hello world"'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": 'type "hello world"'}}],
        "text": "",
    }


def test_recover_pseudo_act_script_key_value_forms() -> None:
    for text in (
        'act script="open gmail"',
        "act script='open gmail'",
        'act script: "open gmail"',
        'act script = "open gmail"',
    ):
        assert recover_proposal(text, tool_ids=TOOL_IDS) == {
            "tool_calls": [{"tool_id": "act", "arguments": {"script": "open gmail"}}],
            "text": "",
        }, text


def test_recover_pseudo_act_does_not_lose_parenthesized_quotes_inside_argument() -> None:
    text = 'act "type #1 \\"hello (world)\\"" note'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": 'type #1 "hello (world)"'}}],
        "text": "",
    }


def test_recover_pseudo_act_uppercase_id_and_no_args() -> None:
    assert recover_proposal('ACT "click #1"', tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }
    assert recover_proposal("act", tool_ids=TOOL_IDS) is None
    assert recover_proposal("act ()", tool_ids=TOOL_IDS) is None


# ── recover_proposal: generic pseudo tool lines ──────────────────────────────


def test_recover_generic_quoted_and_unquoted_positional_arg() -> None:
    assert recover_proposal(
        'web_search "python docs"', tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }
    assert recover_proposal(
        "web_search python docs", tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }


def test_recover_generic_trailing_notes_after_quote_or_paren_ignored() -> None:
    quoted = 'web_search "python docs" (because the user asked)'
    assert recover_proposal(quoted, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }
    more_quoted = 'web_search "python docs" note "extra ignored text"'
    assert recover_proposal(more_quoted, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }
    paren = 'web_search("python docs") trailing note'
    assert recover_proposal(paren, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }


def test_recover_generic_key_value_and_colon_pairs() -> None:
    assert recover_proposal(
        'web_search query="python docs"', tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }
    assert recover_proposal(
        'web_search query: "python docs"', tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }
    assert recover_proposal(
        "web_search query=python", tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python"}}],
        "text": "",
    }


def test_recover_generic_key_value_works_without_required_args() -> None:
    assert recover_proposal('web_search query="x"', tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "x"}}],
        "text": "",
    }


def test_recover_generic_url_values_are_not_mistaken_for_colon_pairs() -> None:
    assert recover_proposal(
        "open_url https://example.com/a?b=c", tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "open_url", "arguments": {"url": "https://example.com/a?b=c"}}],
        "text": "",
    }
    assert recover_proposal(
        "open_url url=https://example.com", tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "open_url", "arguments": {"url": "https://example.com"}}],
        "text": "",
    }
    assert recover_proposal(
        "open_url url: https://example.com", tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "open_url", "arguments": {"url": "https://example.com"}}],
        "text": "",
    }


def test_recover_generic_multi_pair_arguments_and_windows_path_value() -> None:
    assert recover_proposal(
        'multi a="1" b: "two words"', tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "multi", "arguments": {"a": "1", "b": "two words"}}],
        "text": "",
    }
    assert recover_proposal(
        r"type_text text: C:\Users\me\notes.txt",
        tool_ids=TOOL_IDS,
        required_args=REQUIRED,
    ) == {
        "tool_calls": [
            {
                "tool_id": "type_text",
                "arguments": {"text": r"C:\Users\me\notes.txt"},
            }
        ],
        "text": "",
    }


def test_recover_generic_positional_with_multiple_required_args_returns_none() -> None:
    assert recover_proposal('multi "x"', tool_ids=TOOL_IDS, required_args=REQUIRED) is None


def test_recover_generic_positional_without_required_args_returns_none() -> None:
    assert recover_proposal('web_search "x"', tool_ids=TOOL_IDS) is None


def test_recover_generic_no_arg_tool_bare_id() -> None:
    assert recover_proposal("get_current_datetime", tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "get_current_datetime", "arguments": {}}],
        "text": "",
    }
    assert recover_proposal("get_current_datetime:", tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "get_current_datetime", "arguments": {}}],
        "text": "",
    }
    assert recover_proposal("web_search", tool_ids=TOOL_IDS, required_args=REQUIRED) is None


def test_recover_generic_leading_colon_after_tool_id_and_lowercase_args() -> None:
    text = 'web_search: "python docs"'
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "python docs"}}],
        "text": "",
    }


# ── pseudo text framing and robustness ───────────────────────────────────────


def test_recover_multiple_pseudo_lines_with_fences_bullets_prefixes_and_inline_code() -> None:
    text = (
        "Here is my plan:\n"
        "```text\n"
        '- act "click #1"\n'
        '2. web_search "latest news"\n'
        "Tool call: open_url https://example.com\n"
        "`unknown_var = value`\n"
        '`act` "wait 500"\n'
        "```\n"
        "That should do it."
    )
    recovered = recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED)
    assert recovered is not None
    assert recovered["text"] == ""
    assert recovered["tool_calls"] == [
        {"tool_id": "act", "arguments": {"script": "click #1"}},
        {"tool_id": "web_search", "arguments": {"query": "latest news"}},
        {"tool_id": "open_url", "arguments": {"url": "https://example.com"}},
        {"tool_id": "act", "arguments": {"script": "wait 500"}},
    ]


def test_recover_falls_back_to_pseudo_line_when_json_block_is_broken() -> None:
    text = '```json\n{"tool_calls": [\n```\nact "click #1"'
    assert recover_proposal(text, tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }


def test_recover_ignores_unknown_pseudo_tool_lines_and_prose() -> None:
    text = 'unknown_tool "arg"\nI think we should act soon.\nSomething else entirely.'
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) is None


def test_recover_pseudo_unknown_required_args_generic_returns_none() -> None:
    assert recover_proposal('other "x"', tool_ids=TOOL_IDS, required_args=REQUIRED) is None


def test_recover_never_raises_for_odd_inputs() -> None:
    assert recover_proposal(cast(Any, None), tool_ids=TOOL_IDS) is None
    assert recover_proposal(cast(Any, 42), tool_ids=TOOL_IDS) is None
    assert recover_proposal("", tool_ids=TOOL_IDS) is None
    assert recover_proposal("   \n\n", tool_ids=TOOL_IDS) is None
    assert (
        recover_proposal(
            '{"tool_calls": [{"tool_id": "act", "arguments": 123}]}',
            tool_ids=TOOL_IDS,
        )
        is None
    )
    assert recover_proposal('act "unterminated', tool_ids=TOOL_IDS) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "unterminated"}}],
        "text": "",
    }
    # Malformed tool_ids/required_args containers do not raise.
    assert recover_proposal('act "click #1"', tool_ids=cast(Any, None)) is None
    assert recover_proposal(
        'web_search query="x"',
        tool_ids=TOOL_IDS,
        required_args=cast(Any, ["not", "a", "dict"]),
    ) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "x"}}],
        "text": "",
    }
