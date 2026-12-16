"""Deterministic intent dispatch: unambiguous speech bypasses the model.

A 3B model asked to choose one tool out of thirty-two answered with prose,
emitted bare tool names as text, or picked the wrong tool. These tests pin the
mapping for the requests that have exactly one correct answer.
"""

from __future__ import annotations

from typing import Any

import pytest

from jarvis.orchestration.orchestrator import (
    _EXPENSE_HEADERS,
    DirectIntent,
    format_direct_result,
    plan_direct_intent,
    plan_intent_sequence,
)
from jarvis.tools.registry import MAX_NEWS_ITEMS_REQUEST, ToolResult

# Values the planner must produce verbatim.
_SECOND_ITEM = 2
_OTHER_SCREEN = -2


def _ok(result: dict[str, Any]) -> ToolResult:
    return ToolResult(tool_id="t", ok=True, result=result)


@pytest.mark.parametrize(
    ("utterance", "tool_id"),
    [
        ("Tell me the top 10 Indian news today", "get_top_news"),
        ("share market top 10 news of today", "get_top_news"),
        ("Browse the internet and tell me the top 10 Indian news today", "get_top_news"),
        ("try with Indian news", "get_top_news"),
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


def test_news_category_and_count_come_from_the_utterance() -> None:
    intent = plan_direct_intent("give me the top 10 indian share market news")
    assert intent is not None
    # India outranks the market words: checking "share market" first sent this
    # to the BBC business feed and the user got UK headlines.
    assert intent.args == {"category": "india_business", "limit": 10}


def test_news_india_and_market_resolve_to_indian_business() -> None:
    intent = plan_direct_intent("tell me the top ten news of India from the share market")
    assert intent is not None
    assert intent.args == {"category": "india_business", "limit": 10}


def test_news_india_alone_stays_indian() -> None:
    intent = plan_direct_intent("top ten indian news")
    assert intent is not None
    assert intent.args["category"] == "india"


def test_news_about_the_usa_market_is_not_bbc_business() -> None:
    # This exact utterance was answered with eight London business stories.
    intent = plan_direct_intent(
        "what is the global share market news of USA today? Brief me in three points."
    )
    assert intent is not None
    assert intent.tool_id == "get_top_news"
    assert intent.args == {"category": "us_business", "limit": 3}


def test_news_about_america_without_market_words_is_world_news() -> None:
    intent = plan_direct_intent("top 5 news about America")
    assert intent is not None
    assert intent.args == {"category": "world", "limit": 5}


def test_news_defaults_to_eight_headlines() -> None:
    intent = plan_direct_intent("tell me the news")
    assert intent is not None
    assert intent.args == {"category": "general", "limit": 8}


def test_news_count_is_clamped() -> None:
    intent = plan_direct_intent("give me top 99 news")
    assert intent is not None
    assert intent.args["limit"] == MAX_NEWS_ITEMS_REQUEST


def test_news_wins_over_opening_the_browser() -> None:
    intent = plan_direct_intent("browse the internet and tell me the news")
    assert intent is not None
    assert intent.tool_id == "get_top_news"


def test_news_result_is_spoken_as_numbered_headlines() -> None:
    intent = DirectIntent("get_top_news", {"category": "india", "limit": 2})
    spoken = format_direct_result(
        intent,
        _ok(
            {
                "items": [
                    {"title": "First headline"},
                    {"title": "Second headline"},
                ]
            }
        ),
    )
    assert spoken.startswith("Here are the Indian 2 headlines.")
    assert "1. First headline" in spoken
    assert "2. Second headline" in spoken


def test_datetime_result_is_spoken_in_words() -> None:
    intent = DirectIntent("get_current_datetime")
    spoken = format_direct_result(intent, _ok({"local_iso": "2026-12-09T18:33:01+05:30"}))
    assert spoken == "It is Wednesday 9 December 2026, 18:33."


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


def test_offline_news_failure_says_what_is_needed() -> None:
    intent = DirectIntent("get_top_news", {"category": "india", "limit": 8})
    failure = ToolResult(
        tool_id="get_top_news",
        ok=False,
        error_code="network_unavailable",
        message="no internet connection",
    )
    assert "internet connection" in format_direct_result(intent, failure)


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
    assert intent.args == {"app": "excel", "action": "sample_chart", "chart_type": "line"}


def test_a_chart_over_a_named_range_uses_that_range() -> None:
    intent = plan_direct_intent("add a pie chart from A1:C5")
    assert intent is not None
    assert intent.args == {
        "app": "excel",
        "action": "add_chart",
        "chart_type": "pie",
        "range": "A1:C5",
    }


def test_a_resume_request_writes_a_template_into_word() -> None:
    intent = plan_direct_intent("create a resume template")
    assert intent is not None
    assert intent.args["app"] == "word"
    assert intent.args["action"] == "write_text"
    assert "PROFESSIONAL SUMMARY" in intent.args["text"]


def test_opening_word_to_write_a_resume_does_not_stop_at_launching_it() -> None:
    intent = plan_direct_intent(
        "Open Microsoft Office world and I need to start creating the resume, "
        "so create a template for it right now"
    )
    assert intent is not None
    assert intent.tool_id == "office_document"
    assert intent.args["app"] == "word"


def test_a_plain_open_is_still_only_an_open() -> None:
    intent = plan_direct_intent("open excel")
    assert intent is not None
    assert intent.tool_id == "open_application"
    assert intent.args == {"name": "excel"}


def test_a_draft_resume_request_reaches_word_after_it_is_open() -> None:
    # The Word window was already open and the assistant just described it.
    intent = plan_direct_intent(
        "Already the empty document is open, so now you need to create some draft resume"
    )
    assert intent is not None
    assert intent.tool_id == "office_document"
    assert intent.args["app"] == "word"
    assert intent.args["action"] == "write_text"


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
    # Only 17 names were hardcoded, so "open blender" fell through to the
    # model, which then talked about Blender instead of starting it.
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


def test_a_named_site_search_opens_the_site_instead_of_the_news_tool() -> None:
    # "open YouTube and search the Indian news" used to run get_top_news and
    # never touch the browser at all.
    search = plan_direct_intent(
        "open youtube and search me the Indian news about the delimitation bill"
    )
    assert search is not None
    # browse_to types the address into the window that is already open, so a
    # second search replaces the page instead of opening another YouTube.
    assert search.tool_id == "browse_to"
    assert search.args["url"] == (
        "https://www.youtube.com/results?search_query=Indian+news+about+the+delimitation+bill"
    )

    plain = plan_direct_intent("google how to bake bread")
    assert plain is not None
    assert plain.tool_id == "browse_to"
    assert plain.args["url"] == "https://www.google.com/search?q=how+to+bake+bread"


def test_a_news_search_without_a_named_site_stays_a_news_request() -> None:
    news = plan_direct_intent("search the news")
    assert news is not None
    assert news.tool_id == "get_top_news"


def test_what_is_open_on_the_desktop_lists_windows() -> None:
    # The model used to answer this with a fake tool call printed as text.
    inventory = plan_direct_intent("how many apps and windows are open on my desktop")
    assert inventory is not None
    assert inventory.tool_id == "list_windows"

    short = plan_direct_intent("what is open on my desktop")
    assert short is not None
    assert short.tool_id == "list_windows"


def test_a_new_expense_sheet_arrives_with_its_columns() -> None:
    intent = plan_direct_intent(
        "Open a Excel sheet and create a one sheet name called Finance Expense "
        "and add the standard columns"
    )
    assert intent is not None
    assert intent.tool_id == "office_document"
    assert intent.args["action"] == "add_sheet"
    assert intent.args["name"] == "Finance Expense"
    assert intent.args["rows"] == [_EXPENSE_HEADERS]


def test_columns_on_an_existing_sheet_write_the_header_row() -> None:
    intent = plan_direct_intent("add the standard columns")
    assert intent is not None
    assert intent.tool_id == "office_document"
    assert intent.args["action"] == "write_cells"
    assert intent.args["cell"] == "A1"
    assert intent.args["rows"] == [_EXPENSE_HEADERS]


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
    assert [step.tool_id for step in steps] == ["open_application", "office_document"]
    assert steps[0].args == {"name": "excel"}
    assert steps[1].args["action"] == "sample_chart"


def test_a_search_query_is_never_split_in_half() -> None:
    steps = plan_intent_sequence(
        "open youtube and search me the Indian news about the delimitation bill"
    )
    assert [step.tool_id for step in steps] == ["browse_to"]
    assert steps[0].args["url"].endswith("search_query=Indian+news+about+the+delimitation+bill")


def test_a_sheet_with_its_columns_stays_one_action() -> None:
    # The rows payload belongs to the sheet, so splitting would create the
    # sheet and then write the headers into whatever sheet happened to be
    # active.
    steps = plan_intent_sequence(
        "create a sheet called Finance Expense and add the standard columns"
    )
    assert [step.tool_id for step in steps] == ["office_document"]
    assert steps[0].args["rows"] == [_EXPENSE_HEADERS]


def test_two_system_actions_chain_in_order() -> None:
    steps = plan_intent_sequence("turn the volume up and lock my screen")
    assert [step.tool_id for step in steps] == ["change_volume", "lock_workstation"]


def test_plain_conversation_plans_nothing() -> None:
    assert plan_intent_sequence("tell me a joke") == []
    assert plan_intent_sequence("") == []


def test_a_new_tab_request_is_honoured_and_keeps_the_page() -> None:
    """A second search in the same tab threw away the page being read."""
    intent = plan_direct_intent("open a new tab and search about Indian cricket in Wikipedia")
    assert intent is not None
    assert intent.tool_id == "browse_to"
    assert intent.args["new_tab"] is True
    assert intent.args["url"] == "https://en.wikipedia.org/w/index.php?search=Indian+cricket"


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

    # A named menu item that has no accelerator is still clicked.
    edit = plan_direct_intent("click the edit menu")
    assert edit is not None
    assert edit.tool_id == "click_element"
    assert edit.args["name"] == "edit menu"

    # "Save As" does have one, so the keystroke wins over hunting the menu.
    save_as = plan_direct_intent("click save as")
    assert save_as is not None
    assert save_as.tool_id == "press_keys"
    assert save_as.args["keys"] == "ctrl+shift+s"


def test_a_browser_window_is_targeted_by_process_not_by_title() -> None:
    """ "Minimize the browser" failed with "I could not find a window called browser"."""
    minimize = plan_direct_intent(
        "minimize the second web browser that is opened on second monitor"
    )
    assert minimize is not None
    assert minimize.tool_id == "arrange_window"
    assert minimize.args["action"] == "minimize"
    assert minimize.args["title"] == ""
    assert minimize.args["monitor_from"] == 1

    move = plan_direct_intent("move this current web browser to other monitor")
    assert move is not None
    assert move.tool_id == "arrange_window"
    assert move.args["action"] == "monitor"
    assert move.args["monitor"] == _OTHER_SCREEN
    assert move.args["title"] == ""


def test_a_known_site_opens_as_a_page_not_a_missing_program() -> None:
    """YouTube is a website; launching a program called YouTube always failed."""
    youtube = plan_direct_intent("open youtube")
    assert youtube is not None
    assert youtube.tool_id == "browse_to"
    assert youtube.args["url"] == "https://www.youtube.com"

    mail = plan_direct_intent("open gmail")
    assert mail is not None
    assert mail.args["url"] == "https://mail.google.com"

    calendar = plan_direct_intent("open the calendar")
    assert calendar is not None
    assert calendar.args["url"] == "https://calendar.google.com"

    # An installed program of the same name still wins.
    outlook = plan_direct_intent("open outlook")
    assert outlook is not None
    assert outlook.tool_id == "open_application"

    assert plan_direct_intent("how do I open gmail") is None


def test_everyday_shortcuts_are_pressed_without_hunting_for_a_menu() -> None:
    """Menu paths typed by hand are slow and brittle; the accelerator is neither."""
    expected = {
        "save as": "ctrl+shift+s",
        "save the document": "ctrl+s",
        "undo that": "ctrl+z",
        "select all": "ctrl+a",
        "close the tab": "ctrl+w",
        "refresh the page": "f5",
    }
    for utterance, keys in expected.items():
        intent = plan_direct_intent(utterance)
        assert intent is not None, utterance
        assert intent.tool_id == "press_keys", utterance
        assert intent.args["keys"] == keys, utterance


def test_file_operations_are_not_mistaken_for_shortcuts() -> None:
    """Ctrl+C must not swallow a copy that names a destination folder."""
    copy_to_disk = plan_direct_intent(r"copy the report to D:\Archive")
    assert copy_to_disk is None or copy_to_disk.tool_id != "press_keys"

    assert plan_direct_intent("how do I save a file") is None
