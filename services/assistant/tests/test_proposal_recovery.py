"""Tests for tolerant JSON extraction and pseudo-text proposal recovery."""

from __future__ import annotations

import json
from typing import Any, cast

from jarvis.orchestration.proposal_recovery import extract_json_object, recover_proposal
from jarvis.tools.registry import build_default_registry

TOOL_IDS = {
    "act",
    "web_search",
    "open_url",
    "open_application",
    "get_top_news",
    "type_text",
    "get_current_datetime",
    "multi",
}

REQUIRED = {
    "act": ["script"],
    "web_search": ["query"],
    "open_url": ["url"],
    "open_application": ["name"],
    "get_top_news": ["query"],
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


# ── recover_proposal: action/args JSON shape (small local models) ────────────


def test_recover_action_args_get_top_news() -> None:
    text = '{"action":"get_top_news","args":{"query":"India","limit":10}}'
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India", "limit": 10}}],
        "text": "",
    }


def test_recover_action_args_open_application_preserves_model_args() -> None:
    text = '{"action":"open_application","args":{"application":"Excel","mode":"new_window"}}'
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [
            {
                "tool_id": "open_application",
                "arguments": {"application": "Excel", "mode": "new_window"},
            }
        ],
        "text": "",
    }


def test_recover_action_args_fenced_json_with_prose_and_trailing_notes() -> None:
    text = (
        "Sure, fetching the headlines now.\n"
        "```json\n"
        '{"action": "get_top_news", "args": {"query": "India", "limit": 10}}\n'
        "```\n"
        "Let me know if you need anything else."
    )
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India", "limit": 10}}],
        "text": "",
    }


def test_recover_action_args_embedded_in_prose() -> None:
    text = (
        "I will call "
        '{"action": "open_application", "args": {"application": "Excel", "mode": "new_window"}}'
        " right away."
    )
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [
            {
                "tool_id": "open_application",
                "arguments": {"application": "Excel", "mode": "new_window"},
            }
        ],
        "text": "",
    }


def test_recover_action_args_nested_json_shapes() -> None:
    cases = {
        '{"response": {"result": {"action": "get_top_news", "args": {"query": "India"}}}}': (
            "get_top_news",
            {"query": "India"},
        ),
        '{"tool_call": {"action": "open_application", "args": {"application": "Excel"}}}': (
            "open_application",
            {"application": "Excel"},
        ),
        '{"function_call": {"action": "get_top_news", "args": {"query": "India"}}}': (
            "get_top_news",
            {"query": "India"},
        ),
        '{"function": {"action": "get_top_news", "args": {"query": "India"}}}': (
            "get_top_news",
            {"query": "India"},
        ),
    }
    for text, (tool_id, arguments) in cases.items():
        assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
            "tool_calls": [{"tool_id": tool_id, "arguments": arguments}],
            "text": "",
        }, text


def test_recover_action_json_after_unrelated_json_object() -> None:
    text = (
        'Metadata {"source": "model"} then '
        '{"action": "get_top_news", "args": {"query": "India", "limit": 10}}'
    )
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India", "limit": 10}}],
        "text": "",
    }


def test_recover_action_accepts_argument_container_aliases_and_json_string() -> None:
    for key in ("arguments", "args", "parameters", "input"):
        text = json.dumps({"action": "get_top_news", key: {"query": "India"}})
        assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
            "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India"}}],
            "text": "",
        }, text
    string_args = '{"action": "get_top_news", "args": "{\\"query\\": \\"India\\", \\"limit\\": 5}"}'
    assert recover_proposal(string_args, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India", "limit": 5}}],
        "text": "",
    }


def test_recover_action_inline_arguments_shapes() -> None:
    assert recover_proposal(
        '{"action": "act", "script": "click #1"}', tool_ids=TOOL_IDS, required_args=REQUIRED
    ) == {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "click #1"}}],
        "text": "",
    }
    assert recover_proposal(
        '{"action": "open_application", "name": "Excel"}',
        tool_ids=TOOL_IDS,
        required_args=REQUIRED,
    ) == {
        "tool_calls": [{"tool_id": "open_application", "arguments": {"name": "Excel"}}],
        "text": "",
    }


def test_recover_app_actions_when_name_is_not_schema_required() -> None:
    # Launch tools relax required:["name"] to accept aliases; inline and
    # positional recovery must still keep the app target.
    ids = TOOL_IDS | {"launch_app"}
    assert recover_proposal(
        '{"action": "open_application", "application": "Excel"}',
        tool_ids=ids,
        required_args={},
    ) == {
        "tool_calls": [{"tool_id": "open_application", "arguments": {"application": "Excel"}}],
        "text": "",
    }
    assert recover_proposal(
        '{"action": "launch_app", "target": "Excel"}',
        tool_ids=ids,
        required_args={},
    ) == {
        "tool_calls": [{"tool_id": "launch_app", "arguments": {"target": "Excel"}}],
        "text": "",
    }
    assert recover_proposal('open_application "Excel"', tool_ids=ids, required_args={}) == {
        "tool_calls": [{"tool_id": "open_application", "arguments": {"name": "Excel"}}],
        "text": "",
    }
    assert recover_proposal(
        '{"action": "open_application", "args": "Excel"}',
        tool_ids=ids,
        required_args={},
    ) == {
        "tool_calls": [{"tool_id": "open_application", "arguments": {"name": "Excel"}}],
        "text": "",
    }


def test_recover_mixed_tool_call_shapes_in_one_proposal() -> None:
    payload = {
        "tool_calls": [
            {"action": "get_top_news", "args": {"query": "India", "limit": 10}},
            {"name": "web_search", "arguments": json.dumps({"query": "python docs"})},
            {"tool_id": "open_url", "url": "https://example.com"},
            {
                "type": "function",
                "function": {
                    "name": "open_application",
                    "arguments": json.dumps({"application": "Excel", "mode": "new_window"}),
                },
            },
            {"function": {"action": "act", "args": {"script": "click #1"}}},
        ]
    }
    assert recover_proposal(json.dumps(payload), tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [
            {"tool_id": "get_top_news", "arguments": {"query": "India", "limit": 10}},
            {"tool_id": "web_search", "arguments": {"query": "python docs"}},
            {"tool_id": "open_url", "arguments": {"url": "https://example.com"}},
            {
                "tool_id": "open_application",
                "arguments": {"application": "Excel", "mode": "new_window"},
            },
            {"tool_id": "act", "arguments": {"script": "click #1"}},
        ],
        "text": "",
    }


def test_recover_multiple_action_calls_in_tool_calls_list() -> None:
    text = (
        '{"tool_calls": ['
        '{"action": "get_top_news", "args": {"query": "India", "limit": 10}},'
        '{"action": "open_application", "args": {"application": "Excel"}}'
        "]}"
    )
    assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [
            {"tool_id": "get_top_news", "arguments": {"query": "India", "limit": 10}},
            {"tool_id": "open_application", "arguments": {"application": "Excel"}},
        ],
        "text": "",
    }


def test_recover_case_insensitive_action_ids() -> None:
    assert recover_proposal(
        '{"action": "Get_Top_News", "args": {"query": "India"}}',
        tool_ids=TOOL_IDS,
        required_args=REQUIRED,
    ) == {
        "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India"}}],
        "text": "",
    }
    assert recover_proposal(
        '```json\n{"action": "OPEN_APPLICATION", "args": {"application": "Excel"}}\n```',
        tool_ids=TOOL_IDS,
        required_args=REQUIRED,
    ) == {
        "tool_calls": [{"tool_id": "open_application", "arguments": {"application": "Excel"}}],
        "text": "",
    }
    assert recover_proposal(
        '{"tool_calls": [{"action": "Web_Search", "args": {"query": "x"}}]}',
        tool_ids=TOOL_IDS,
        required_args=REQUIRED,
    ) == {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "x"}}],
        "text": "",
    }


def test_recover_unknown_action_rejected() -> None:
    assert (
        recover_proposal(
            '{"action": "not_a_tool", "args": {"query": "India"}}',
            tool_ids=TOOL_IDS,
            required_args=REQUIRED,
        )
        is None
    )
    fenced_unknown = '```json\n{"action": "get_top_news_v2", "args": {"query": "India"}}\n```'
    assert recover_proposal(fenced_unknown, tool_ids=TOOL_IDS, required_args=REQUIRED) is None
    mixed_unknown = (
        '{"tool_calls": ['
        '{"action": "unknown_action", "args": {"query": "x"}},'
        '{"action": "get_top_news", "args": {"query": "India"}}'
        "]}"
    )
    assert recover_proposal(mixed_unknown, tool_ids=TOOL_IDS, required_args=REQUIRED) == {
        "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India"}}],
        "text": "",
    }


def test_recover_invalid_action_values_rejected() -> None:
    for text in (
        '{"action": "", "args": {}}',
        '{"action": "   ", "args": {}}',
        '{"action": null, "args": {}}',
        '{"action": 123, "args": {}}',
        '{"action": ["get_top_news"], "args": {}}',
    ):
        assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) is None, text


def test_recover_tool_id_takes_precedence_over_action_argument() -> None:
    ids = TOOL_IDS | {"editor_control"}
    text = '{"tool_id": "editor_control", "arguments": {"action": "open_file", "path": "notes.md"}}'
    assert recover_proposal(text, tool_ids=ids) == {
        "tool_calls": [
            {
                "tool_id": "editor_control",
                "arguments": {"action": "open_file", "path": "notes.md"},
            }
        ],
        "text": "",
    }


# ── recover_proposal: production registry context ────────────────────────────


def _production_recovery_context() -> tuple[set[str], dict[str, list[str]]]:
    """Mirror Orchestrator._proposal_recovery_context using the real registry."""
    registry = build_default_registry()
    tool_ids: set[str] = set()
    required_args: dict[str, list[str]] = {}
    for definition in registry.list_tools():
        tool_ids.add(definition.id)
        required = definition.input_schema.get("required", [])
        if isinstance(required, list):
            names = [name for name in required if isinstance(name, str)]
            if names:
                required_args[definition.id] = names
    return tool_ids, required_args


def test_recover_production_registry_inline_optional_fields() -> None:
    tool_ids, required_args = _production_recovery_context()
    # Guard the production conditions this regression covers.
    assert "get_top_news" not in required_args
    assert required_args.get("editor_control") == ["action"]

    cases: dict[str, tuple[str, dict[str, Any]]] = {
        '{"action":"get_top_news","query":"India","limit":10}': (
            "get_top_news",
            {"query": "India", "limit": 10},
        ),
        '{"action":"get_top_news","topic":"Technology"}': (
            "get_top_news",
            {"topic": "Technology"},
        ),
        '{"tool_id":"editor_control","action":"open_file","path":"notes.md"}': (
            "editor_control",
            {"action": "open_file", "path": "notes.md"},
        ),
        # Models sometimes repeat the ``action`` key: tool id first, arg second.
        '{"action":"editor_control","action":"open_file","path":"notes.md"}': (
            "editor_control",
            {"action": "open_file", "path": "notes.md"},
        ),
        '{"action":"editor_control","args":{"action":"quick_open","path":"src/main.py"}}': (
            "editor_control",
            {"action": "quick_open", "path": "src/main.py"},
        ),
    }
    for text, (tool_id, arguments) in cases.items():
        assert recover_proposal(text, tool_ids=tool_ids, required_args=required_args) == {
            "tool_calls": [{"tool_id": tool_id, "arguments": arguments}],
            "text": "",
        }, text


def test_recover_production_registry_string_arguments() -> None:
    tool_ids, required_args = _production_recovery_context()
    cases: dict[str, tuple[str, dict[str, Any]]] = {
        '{"action":"get_top_news","args":"India"}': (
            "get_top_news",
            {"query": "India"},
        ),
        '{"action":"get_top_news","args":"India top news"}': (
            "get_top_news",
            {"query": "India top news"},
        ),
        '{"action":"get_top_news","args":"\\"India\\""}': (
            "get_top_news",
            {"query": "India"},
        ),
        '{"tool_id":"editor_control","args":"open_file"}': (
            "editor_control",
            {"action": "open_file"},
        ),
        (
            '{"action":"editor_control","args":'
            '"{\\"action\\": \\"find_text\\", \\"text\\": \\"TODO\\"}"}'
        ): (
            "editor_control",
            {"action": "find_text", "text": "TODO"},
        ),
    }
    for text, (tool_id, arguments) in cases.items():
        assert recover_proposal(text, tool_ids=tool_ids, required_args=required_args) == {
            "tool_calls": [{"tool_id": tool_id, "arguments": arguments}],
            "text": "",
        }, text


def test_recover_production_registry_positional_arguments() -> None:
    tool_ids, required_args = _production_recovery_context()
    cases: dict[str, tuple[str, dict[str, Any]]] = {
        'get_top_news "India"': ("get_top_news", {"query": "India"}),
        "get_top_news India today": ("get_top_news", {"query": "India today"}),
        '```\nget_top_news "India" trailing note\n```': (
            "get_top_news",
            {"query": "India"},
        ),
        'editor_control "open_file"': ("editor_control", {"action": "open_file"}),
        'editor_control "open_file" "notes.md"': (
            "editor_control",
            {"action": "open_file", "path": "notes.md"},
        ),
        'editor_control "find_text" "TODO"': (
            "editor_control",
            {"action": "find_text", "query": "TODO"},
        ),
        'editor_control action="open_file" path="notes.md"': (
            "editor_control",
            {"action": "open_file", "path": "notes.md"},
        ),
    }
    for text, (tool_id, arguments) in cases.items():
        assert recover_proposal(text, tool_ids=tool_ids, required_args=required_args) == {
            "tool_calls": [{"tool_id": tool_id, "arguments": arguments}],
            "text": "",
        }, text


def test_recover_inline_arguments_drop_wrapper_metadata_but_keep_real_args() -> None:
    tool_ids, required_args = _production_recovery_context()
    wrapped = (
        '{"tool_id":"get_top_news","query":"India","limit":10,'
        '"type":"function","id":"call_1","text":"Let me check"}'
    )
    assert recover_proposal(wrapped, tool_ids=tool_ids, required_args=required_args) == {
        "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India", "limit": 10}}],
        "text": "",
    }
    # ``text`` is a real optional arg for editor_control and required for type_text.
    assert recover_proposal(
        '{"tool_id":"editor_control","action":"find_text","text":"TODO"}',
        tool_ids=tool_ids,
        required_args=required_args,
    ) == {
        "tool_calls": [
            {"tool_id": "editor_control", "arguments": {"action": "find_text", "text": "TODO"}}
        ],
        "text": "",
    }
    assert recover_proposal(
        '{"tool_id":"type_text","text":"hello","type":"function"}',
        tool_ids=tool_ids,
        required_args=required_args,
    ) == {
        "tool_calls": [{"tool_id": "type_text", "arguments": {"text": "hello"}}],
        "text": "",
    }
    # Keys that look like metadata but are real arguments for some tools stay.
    assert recover_proposal(
        '{"tool_id":"click_element","index":2,"role":"button"}',
        tool_ids=tool_ids,
        required_args=required_args,
    ) == {
        "tool_calls": [{"tool_id": "click_element", "arguments": {"index": 2, "role": "button"}}],
        "text": "",
    }
    assert recover_proposal(
        '{"tool_id":"create_text_file","path":"notes.txt","content":"hello"}',
        tool_ids=tool_ids,
        required_args=required_args,
    ) == {
        "tool_calls": [
            {
                "tool_id": "create_text_file",
                "arguments": {"path": "notes.txt", "content": "hello"},
            }
        ],
        "text": "",
    }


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


def test_recover_pseudo_act_open_and_click_with_trailing_notes_and_fences() -> None:
    expected = {
        "tool_calls": [{"tool_id": "act", "arguments": {"script": "open notepad\nclick #1"}}],
        "text": "",
    }
    cases = (
        'act "open notepad" "click #1"',
        'act "open notepad" "click #1" and then tell me what happened',
        'act "open notepad" "click #1" (ignore trailing prose)',
        '```\nact "open notepad" "click #1"\n```',
        'Action: act "open notepad" "click #1"',
    )
    for text in cases:
        assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == expected, text


def test_recover_pseudo_generic_tool_id_arg_with_trailing_notes() -> None:
    expected = {
        "tool_calls": [{"tool_id": "web_search", "arguments": {"query": "India news"}}],
        "text": "",
    }
    cases = (
        'web_search "India news"',
        'web_search "India news" and summarize the top results',
        'web_search "India news" (top results)',
        'web_search("India news") trailing note',
        'web_search: "India news"',
        'Tool call: web_search "India news"',
    )
    for text in cases:
        assert recover_proposal(text, tool_ids=TOOL_IDS, required_args=REQUIRED) == expected, text


def test_recover_pseudo_action_prefix_for_action_json_tool_id() -> None:
    assert recover_proposal(
        'Action: get_top_news "India"',
        tool_ids=TOOL_IDS,
        required_args=REQUIRED,
    ) == {
        "tool_calls": [{"tool_id": "get_top_news", "arguments": {"query": "India"}}],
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
