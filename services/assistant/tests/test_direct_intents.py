"""Deterministic intent dispatch for generic linguistic patterns.

Only generic, unambiguous speech bypasses the model (datetime, system
controls, window arrangement, generic web search, generic app launch).
Site, app-name, shortcut, news-category, and template tables were removed, so
those requests stay model/user-data driven.
"""

from __future__ import annotations

from typing import Any

import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
from jarvis.orchestration.humanize import format_spoken_datetime
from jarvis.orchestration.orchestrator import (
    DirectIntent,
    format_direct_result,
    plan_direct_intent,
    plan_intent_sequence,
)
from jarvis.tools.registry import ToolResult

# Values the planner must produce verbatim.
_SECOND_ITEM = 2
_OTHER_SCREEN = -2


def _ok(result: dict[str, Any]) -> ToolResult:
    return ToolResult(tool_id="t", ok=True, result=result)


@pytest.mark.parametrize(
    "name",
    [
        "_SHORTCUTS",
        "_SITE_URLS",
        "_SEARCH_URLS",
        "_BROWSER_PROCESS",
        "_NEWS_CATEGORY_HINTS",
        "_EXPENSE_HEADERS",
        "_RESUME_TEMPLATE",
        "_APP_NAMES_BY_LENGTH",
        "ALLOWED_APPLICATIONS",
        "_shortcut_intent",
        "_site_intent",
    ],
)
def test_hardcoded_tables_and_intents_are_removed(name: str) -> None:
    assert not hasattr(orchestrator_module, name)


@pytest.mark.parametrize(
    ("utterance", "tool_id"),
    [
        ("what is the date today", "get_current_datetime"),
        ("what is the current time", "get_current_datetime"),
        ("what is my network status", "get_network_status"),
        ("am I connected to wifi", "get_network_status"),
        ("how much ram is free", "get_cpu_memory_disk_status"),
        ("open the browser", "open_web_browser"),
        ("go to the internet", "open_web_browser"),
    ],
)
def test_unambiguous_requests_map_to_their_single_tool(utterance: str, tool_id: str) -> None:
    intent = plan_direct_intent(utterance)
    assert intent is not None
    assert intent.tool_id == tool_id


@pytest.mark.parametrize(
    "utterance",
    [
        "hello jarvis can you hear me",
        "tell me about open source",
        "how do I control my weight",
        "my computer is slow",
        "thanks that was helpful",
    ],
)
def test_chatter_is_left_to_the_model(utterance: str) -> None:
    assert plan_direct_intent(utterance) is None


@pytest.mark.parametrize(
    "utterance",
    [
        "Tell me the top 10 Indian news today",
        "share market top 10 news of today",
        "Browse the internet and tell me the top 10 Indian news today",
        "try with Indian news",
        "give me the top 10 indian share market news",
        "tell me the top ten news of India from the share market",
        "top ten indian news",
        "what is the global share market news of USA today? Brief me in three points.",
        "top 5 news about America",
        "tell me the news",
        "browse the internet and tell me the news",
        "search the news",
    ],
)
def test_news_requests_are_left_to_the_model_and_generic_news_tool(utterance: str) -> None:
    assert plan_direct_intent(utterance) is None


def test_datetime_result_is_spoken_in_words() -> None:
    intent = DirectIntent("get_current_datetime")
    raw = "2026-12-09T18:33:01+05:30"
    spoken = format_direct_result(intent, _ok({"local_iso": raw}))
    assert spoken == format_spoken_datetime(raw)
    assert "2026" in spoken
    assert "December" in spoken
    assert raw not in spoken
    assert "T18:33" not in spoken
    assert "+05:30" not in spoken
    assert "2026-12-09" not in spoken
    assert "18:33" not in spoken


def test_network_result_reports_connection_and_signal() -> None:
    intent = DirectIntent("get_network_status")
    assert (
        format_direct_result(
            intent, _ok({"connected": True, "ssid": "Airtel", "signal_percent": 78})
        )
        == "You are connected to Airtel with 78% signal."
    )
    assert (
        format_direct_result(intent, _ok({"connected": False})) == "You are not connected to Wi-Fi."
    )


def test_system_result_reports_load() -> None:
    intent = DirectIntent("get_cpu_memory_disk_status")
    spoken = format_direct_result(
        intent, _ok({"cpu_percent": 12.4, "memory_percent": 51.0, "disk_percent": 88.0})
    )
    assert spoken == "Current load: CPU 12%, memory 51%, disk 88%."


def test_web_search_result_lists_titles() -> None:
    intent = DirectIntent("web_search", {"query": "python"})
    spoken = format_direct_result(
        intent,
        _ok({"results": [{"title": "Python docs"}, {"title": "Tutorial"}]}),
    )
    assert spoken == "Here is what I found: Python docs; Tutorial."


def test_offline_failure_says_what_is_needed() -> None:
    intent = DirectIntent("web_search", {"query": "python"})
    failure = ToolResult(
        tool_id="web_search",
        ok=False,
        error_code="network_unavailable",
        message="no internet connection",
    )
    assert "internet connection" in format_direct_result(intent, failure)


def test_direct_launch_without_message_uses_structured_result_detail() -> None:
    intent = DirectIntent("launch_app", {"name": "Excel"})
    result = ToolResult(
        tool_id="launch_app",
        ok=True,
        verdict="done",
        result={"name": "Excel", "launched": True},
    )
    spoken = format_direct_result(intent, result)
    assert "Excel" in spoken
    assert spoken != "Done."


def test_a_named_sheet_is_planned_without_the_model() -> None:
    # "create a new sheet named Pratik" used to reach the model, which replied
    # with a planning trace instead of creating anything.
    intent = plan_direct_intent("create a new sheet named Pratik")
    assert intent is not None
    assert intent.tool_id == "office_document"
    assert intent.args == {"app": "excel", "action": "add_sheet", "name": "Pratik"}


def test_the_real_sheet_utterance_still_names_the_sheet() -> None:
    intent = plan_direct_intent(
        "In opened excel sheet, create a blank page and give a sheet name as a pratik"
    )
    assert intent is not None
    assert intent.args["action"] == "add_sheet"
    assert intent.args["name"] == "pratik"


def test_a_finance_chart_request_builds_a_sample_table() -> None:
    # There is no data to chart, so the script writes a labelled sample table
    # and draws the chart from it instead of failing on an empty sheet.
    intent = plan_direct_intent("I need to create a one standard finance chart into it")
    assert intent is not None
    assert intent.tool_id == "office_document"
    assert intent.args == {"app": "excel", "action": "sample_chart", "chart_type": "line"}


def test_a_chart_over_a_named_range_uses_that_range() -> None:
    intent = plan_direct_intent("add a pie chart from A1:C5")
    assert intent is not None
    assert intent.tool_id == "office_document"
    assert intent.args == {
        "app": "excel",
        "action": "add_chart",
        "chart_type": "pie",
        "range": "A1:C5",
    }


def test_columns_requests_are_left_to_the_model() -> None:
    # No built-in header row: the model chooses or asks for columns.
    assert (
        plan_direct_intent(
            "Open a Excel sheet and create a one sheet name called Finance Expense "
            "and add the standard columns"
        )
        is None
    )
    assert plan_direct_intent("add the standard columns") is None
    assert plan_intent_sequence(
        "create a sheet called Finance Expense and add the standard columns"
    ) == []


def test_resume_template_is_left_to_the_model() -> None:
    assert plan_direct_intent("create a resume template") is None
    assert (
        plan_direct_intent(
            "Already the empty document is open, so now you need to create some draft resume"
        )
        is None
    )


def test_a_plain_open_is_still_only_an_open() -> None:
    intent = plan_direct_intent("open excel")
    assert intent is not None
    assert intent.tool_id == "launch_app"
    assert intent.args == {"name": "excel"}


def test_dictated_text_is_written_verbatim_into_word() -> None:
    intent = plan_direct_intent("write this in word: my name is Pratik Patil")
    assert intent is not None
    assert intent.tool_id == "office_document"
    assert intent.args == {
        "app": "word",
        "action": "write_text",
        "text": "my name is Pratik Patil",
    }


def test_a_spoken_folder_path_grants_access_to_it() -> None:
    intent = plan_direct_intent(r"grant access to D:\Project\Api and read the code")
    assert intent is not None
    assert intent.tool_id == "grant_workspace_access"
    assert intent.args == {"path": r"D:\Project\Api"}


def test_a_spoken_folder_path_can_open_in_the_editor() -> None:
    intent = plan_direct_intent(r"open D:\Project\Api in VS Code")
    assert intent is not None
    assert intent.tool_id == "open_in_editor"
    assert intent.args == {"path": r"D:\Project\Api"}


def test_an_app_outside_the_hardcoded_list_still_launches() -> None:
    intent = plan_direct_intent("open blender")
    assert intent is not None
    assert intent.tool_id == "launch_app"
    assert intent.args == {"name": "blender"}


def test_a_polite_launch_still_resolves_the_app_name() -> None:
    intent = plan_direct_intent("can you open visual studio code please")
    assert intent is not None
    assert intent.tool_id == "launch_app"
    assert intent.args == {"name": "visual studio code"}


def test_volume_and_brightness_are_handled_without_the_model() -> None:
    # The 3B model used to answer "the volume is a system setting" instead of
    # changing it, because it was asked to pick from sixty tools.
    up = plan_direct_intent("turn the volume up")
    assert up is not None
    assert up.tool_id == "change_volume"
    assert up.args == {"action": "up", "steps": 2}

    exact = plan_direct_intent("set the volume to 40")
    assert exact is not None
    assert exact.args == {"level": 40}

    bright = plan_direct_intent("set brightness to 60")
    assert bright is not None
    assert bright.tool_id == "set_brightness"
    assert bright.args == {"level": 60}


def test_a_question_about_the_screen_or_lock_is_left_to_the_model() -> None:
    # Acting on a question would lock the machine while the user is asking how.
    assert plan_direct_intent("how do I lock my screen") is None
    assert plan_direct_intent("lock my screen") is not None


def test_screenshot_and_read_screen_map_to_their_tools() -> None:
    shot = plan_direct_intent("take a screenshot")
    assert shot is not None
    assert shot.tool_id == "capture_screen"

    read = plan_direct_intent("what is on my screen")
    assert read is not None
    assert read.tool_id == "read_screen_text"

    battery = plan_direct_intent("how much battery is left")
    assert battery is not None
    assert battery.tool_id == "battery_status"


def test_generic_web_search_routes_to_web_search() -> None:
    plain = plan_direct_intent("google how to bake bread")
    assert plain is not None
    assert plain.tool_id == "web_search"
    assert plain.args == {"query": "how to bake bread"}

    web = plan_direct_intent("search the web for python")
    assert web is not None
    assert web.tool_id == "web_search"
    assert web.args == {"query": "python"}

    lookup = plan_direct_intent("look up the best pizza")
    assert lookup is not None
    assert lookup.tool_id == "web_search"
    assert lookup.args == {"query": "best pizza"}


def test_site_specific_searches_are_left_to_the_model() -> None:
    # No site URL table: the model resolves a named site from knowledge or
    # saved bookmarks, or asks instead of inventing a URL template.
    assert (
        plan_direct_intent(
            "open youtube and search me the Indian news about the delimitation bill"
        )
        is None
    )
    assert (
        plan_direct_intent("open a new tab and search about Indian cricket in Wikipedia")
        is None
    )


def test_what_is_open_on_the_desktop_lists_windows() -> None:
    # The model used to answer this with a fake tool call printed as text.
    inventory = plan_direct_intent("how many apps and windows are open on my desktop")
    assert inventory is not None
    assert inventory.tool_id == "list_windows"

    short = plan_direct_intent("what is open on my desktop")
    assert short is not None
    assert short.tool_id == "list_windows"


def test_a_window_moves_to_the_other_screen_without_being_named() -> None:
    # "move this here and there" failed because arrange_window demanded a
    # window title; an empty title now means the window in front of the user.
    other = plan_direct_intent("move this to the other screen")
    assert other is not None
    assert other.tool_id == "arrange_window"
    assert other.args == {"action": "monitor", "title": "", "monitor": -2}

    second = plan_direct_intent("move excel to the second monitor")
    assert second is not None
    assert second.args == {"action": "monitor", "title": "excel", "monitor": 1}

    numbered = plan_direct_intent("move this window to screen 2")
    assert numbered is not None
    assert numbered.args == {"action": "monitor", "title": "", "monitor": 1}


def test_window_snapping_needs_no_movement_verb() -> None:
    cases = {
        "put it on the left half": "left",
        "snap it to the right": "right",
        "maximize this": "maximize",
        "minimize excel": "minimize",
        "restore this window": "restore",
        "centre it": "center",
    }
    for utterance, action in cases.items():
        intent = plan_direct_intent(utterance)
        assert intent is not None, utterance
        assert intent.tool_id == "arrange_window", utterance
        assert intent.args["action"] == action, utterance


def test_a_question_about_windows_is_left_to_the_model() -> None:
    assert plan_direct_intent("how do I move a window to another screen") is None


def test_one_sentence_can_ask_for_two_actions() -> None:
    # "open excel and add a chart" used to lose the second half: the planner
    # kept one action per turn, so the chart never appeared.
    steps = plan_intent_sequence("open excel and add a chart")
    assert [step.tool_id for step in steps] == ["launch_app", "office_document"]
    assert steps[0].args == {"name": "excel"}
    assert steps[1].args["action"] == "sample_chart"


def test_two_system_actions_chain_in_order() -> None:
    steps = plan_intent_sequence("turn the volume up and lock my screen")
    assert [step.tool_id for step in steps] == ["change_volume", "lock_workstation"]


def test_plain_conversation_plans_nothing() -> None:
    assert plan_intent_sequence("tell me a joke") == []
    assert plan_intent_sequence("") == []


def test_pointing_at_a_result_clicks_it_instead_of_searching_again() -> None:
    """The live complaint: "in that ... open Indian Cricket second one" re-searched."""
    intent = plan_direct_intent(
        "here in a page I see multiple search in that can you open Indian Cricket second one led"
    )
    assert intent is not None
    assert intent.tool_id == "click_element"
    assert intent.args["index"] == _SECOND_ITEM
    assert "cricket" in intent.args["name"]


def test_clicking_an_unnamed_position_still_works() -> None:
    intent = plan_direct_intent("open the second result")
    assert intent is not None
    assert intent.tool_id == "click_element"
    assert intent.args == {"index": _SECOND_ITEM}


def test_menu_items_are_clicked_by_name() -> None:
    tab = plan_direct_intent("go to the file tab")
    assert tab is not None
    assert tab.tool_id == "click_element"
    assert tab.args["name"] == "file"

    edit = plan_direct_intent("click the edit menu")
    assert edit is not None
    assert edit.tool_id == "click_element"
    assert edit.args["name"] == "edit menu"

    # Without a shortcut table, "click save as" is a plain element click; the
    # model or user data decides whether a keyboard shortcut is better.
    save_as = plan_direct_intent("click save as")
    assert save_as is not None
    assert save_as.tool_id == "click_element"
    assert save_as.args["name"] == "save as"


def test_window_targeting_is_generic_without_a_process_table() -> None:
    minimize = plan_direct_intent(
        "minimize the second web browser that is opened on second monitor"
    )
    assert minimize is not None
    assert minimize.tool_id == "arrange_window"
    assert minimize.args["action"] == "minimize"
    assert "process" not in minimize.args
    assert minimize.args["title"] == "web browser"
    assert minimize.args["monitor_from"] == 1

    move = plan_direct_intent("move this current web browser to other monitor")
    assert move is not None
    assert move.tool_id == "arrange_window"
    assert move.args["action"] == "monitor"
    assert "process" not in move.args
    assert move.args["monitor"] == _OTHER_SCREEN
    assert move.args["title"] == "web browser"


def test_sites_have_no_hardcoded_url_lookup() -> None:
    # Opening a site name is now a generic app launch or left to the model;
    # nothing fabricates a site URL from a table.
    for utterance in ("open youtube", "open gmail", "open outlook"):
        intent = plan_direct_intent(utterance)
        assert intent is None or intent.tool_id == "launch_app", utterance
        if intent is not None:
            assert "url" not in intent.args

    assert plan_direct_intent("open the calendar") is None
    assert plan_direct_intent("how do I open gmail") is None


def test_shortcuts_are_not_hardcoded_direct_intents() -> None:
    """Shortcut phrases belong to the model and user_data, not a key table."""
    for utterance in (
        "save as",
        "save the document",
        "undo that",
        "select all",
        "close the tab",
        "refresh the page",
    ):
        intent = plan_direct_intent(utterance)
        assert intent is None or intent.tool_id != "press_keys", utterance


def test_file_operations_are_not_mistaken_for_shortcuts() -> None:
    """Ctrl+C must not swallow a copy that names a destination folder."""
    copy_to_disk = plan_direct_intent(r"copy the report to D:\Archive")
    assert copy_to_disk is None or copy_to_disk.tool_id != "press_keys"

    assert plan_direct_intent("how do I save a file") is None
