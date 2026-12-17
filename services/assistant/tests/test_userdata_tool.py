"""Tests for the `user_data` tool (schema, action mapping, verdicts)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from jarvis.tools.registry import ToolRegistry
from jarvis.userdata.store import (
    SECTIONS,
    UserDataStore,
    get_user_data_store,
    reset_user_data_store,
)
from jarvis.userdata.tools import UserDataTool
from jarvis.userdata.tools import get_user_data_store as tools_get_store
from jarvis.userdata.tools import reset_user_data_store as tools_reset_store


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("JARVIS_USERDATA_PATH", str(tmp_path / "userdata.json"))
    reset_user_data_store()
    yield
    reset_user_data_store()


def _tool() -> UserDataTool:
    return UserDataTool()


# ── definition ──────────────────────────────────────────────────────────


def test_definition_and_schema() -> None:
    tool = _tool()
    definition = tool.definition
    assert definition.id == "user_data"
    assert definition.risk_level == 1
    assert definition.permission_category == "user_data"
    assert definition.timeout_s > 0
    assert "bookmarks" in definition.description.lower()
    properties = definition.input_schema["properties"]
    assert properties["action"]["enum"] == ["list", "add", "remove", "update"]
    assert properties["section"]["enum"] == list(SECTIONS)
    assert properties["data"]["type"] == "object"
    assert properties["name"]["type"] == "string"
    assert definition.input_schema["required"] == ["action"]


# ── list ────────────────────────────────────────────────────────────────


def test_list_snapshot_and_section() -> None:
    tool = _tool()
    result = tool.execute({"action": "list"})
    assert result.tool_id == "user_data"
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result == {
        "bookmarks": [],
        "shortcuts": [],
        "apps": [],
        "app_notes": {},
        "preferences": {},
    }
    assert "0 bookmarks" in (result.message or "")

    result = tool.execute({"action": "list", "section": "bookmarks"})
    assert result.ok is True
    assert result.result == {"bookmarks": []}
    assert result.verdict == "done"

    tool.execute(
        {
            "action": "add",
            "section": "bookmarks",
            "data": {"name": "Docs", "url": "https://docs.example.com"},
        }
    )
    listed = tool.execute({"action": "list", "section": "bookmarks"})
    assert listed.result == {
        "bookmarks": [
            {"name": "Docs", "url": "https://docs.example.com", "aliases": []}
        ]
    }


# ── add / update ────────────────────────────────────────────────────────


def test_add_and_update_all_sections() -> None:
    tool = _tool()

    result = tool.execute(
        {
            "action": "add",
            "section": "bookmarks",
            "data": {
                "name": " Docs ",
                "url": " https://docs.example.com ",
                "aliases": ["manual"],
            },
        }
    )
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["bookmarks"][0]["name"] == "Docs"

    result = tool.execute(
        {
            "action": "update",
            "section": "bookmarks",
            "data": {
                "name": "docs",
                "url": "https://docs.example.com/v2",
                "aliases": ["manual", "help"],
            },
        }
    )
    assert result.ok is True
    assert len(result.result["bookmarks"]) == 1
    assert result.result["bookmarks"][0]["url"] == "https://docs.example.com/v2"

    result = tool.execute(
        {
            "action": "add",
            "section": "shortcuts",
            "data": {
                "phrase": "Open docs",
                "keys": "ctrl+alt+d",
                "description": "Opens docs",
            },
        }
    )
    assert result.ok is True
    assert result.result["shortcuts"][0]["keys"] == "ctrl+alt+d"

    result = tool.execute(
        {
            "action": "add",
            "section": "apps",
            "data": {"name": "Notepad", "target": "notepad.exe", "aliases": ["np"]},
        }
    )
    assert result.ok is True
    assert result.result["apps"][0]["target"] == "notepad.exe"

    result = tool.execute(
        {
            "action": "add",
            "section": "app_notes",
            "data": {"app": "Notepad", "notes": ["Scratch pad", "Second"]},
        }
    )
    assert result.ok is True
    assert result.result["app_notes"]["Notepad"] == ["Scratch pad", "Second"]

    result = tool.execute(
        {
            "action": "add",
            "section": "preferences",
            "data": {"key": "theme", "value": "dark"},
        }
    )
    assert result.ok is True
    assert result.result["preferences"] == {"theme": "dark"}
    assert result.result["bookmarks"][0]["name"] == "docs"


def test_update_uses_name_fallback() -> None:
    tool = _tool()
    result = tool.execute(
        {
            "action": "add",
            "section": "bookmarks",
            "name": "Docs",
            "data": {"url": "https://docs.example.com"},
        }
    )
    assert result.ok is True
    assert result.result["bookmarks"][0]["name"] == "Docs"


# ── remove ──────────────────────────────────────────────────────────────


def test_remove_all_sections_via_name_and_data() -> None:
    tool = _tool()
    tool.execute(
        {
            "action": "add",
            "section": "bookmarks",
            "data": {"name": "Docs", "url": "https://docs.example.com"},
        }
    )
    tool.execute(
        {
            "action": "add",
            "section": "shortcuts",
            "data": {"phrase": "Calc", "keys": "ctrl+c"},
        }
    )
    tool.execute(
        {
            "action": "add",
            "section": "apps",
            "data": {"name": "Notepad", "target": "notepad.exe"},
        }
    )
    tool.execute(
        {
            "action": "add",
            "section": "app_notes",
            "data": {"app": "Notepad", "notes": ["note"]},
        }
    )
    tool.execute(
        {
            "action": "add",
            "section": "preferences",
            "data": {"key": "theme", "value": "dark"},
        }
    )

    result = tool.execute({"action": "remove", "section": "bookmarks", "name": "docs"})
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["bookmarks"] == []

    result = tool.execute(
        {"action": "remove", "section": "shortcuts", "data": {"phrase": "calc"}}
    )
    assert result.ok is True
    assert result.result["shortcuts"] == []

    result = tool.execute({"action": "remove", "section": "apps", "name": "NOTEPAD"})
    assert result.ok is True
    assert result.result["apps"] == []

    result = tool.execute(
        {"action": "remove", "section": "app_notes", "name": "notepad"}
    )
    assert result.ok is True
    assert result.result["app_notes"] == {}

    result = tool.execute(
        {"action": "remove", "section": "preferences", "data": {"key": "theme"}}
    )
    assert result.ok is True
    assert result.result["preferences"] == {}


def test_remove_missing_target_fails() -> None:
    tool = _tool()
    result = tool.execute({"action": "remove", "section": "bookmarks", "name": "Docs"})
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "not_found"
    assert "Docs" in (result.message or "")

    result = tool.execute({"action": "remove", "section": "bookmarks"})
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "invalid_arguments"
    assert "name" in (result.message or "").lower()

    result = tool.execute({"action": "remove", "section": "shortcuts", "data": {}})
    assert result.ok is False
    assert result.error_code == "invalid_arguments"
    assert "phrase" in (result.message or "")


# ── invalid args / errors ───────────────────────────────────────────────


def test_invalid_actions_and_arguments() -> None:
    tool = _tool()

    result = tool.execute({})
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "invalid_arguments"

    result = tool.execute({"action": "frobnicate"})
    assert result.ok is False
    assert result.verdict == "failed"
    assert "unknown action" in (result.message or "")

    result = tool.execute({"action": "add", "data": {}})
    assert result.ok is False
    assert "section" in (result.message or "").lower()

    result = tool.execute(
        {"action": "add", "section": "bookmarks", "data": "not-an-object"}
    )
    assert result.ok is False
    assert result.error_code == "invalid_arguments"

    result = tool.execute({"action": "list", "section": "nope"})
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "user_data_error"
    assert "unknown section" in (result.message or "")


def test_invalid_payload_reports_store_error_and_does_not_mutate() -> None:
    tool = _tool()
    cases: list[dict[str, Any]] = [
        {"action": "add", "section": "bookmarks", "data": {"name": "Bad", "url": "ftp://x"}},
        {"action": "add", "section": "bookmarks", "data": {"name": "", "url": "https://x.com"}},
        {"action": "add", "section": "shortcuts", "data": {"phrase": "x", "keys": ""}},
        {"action": "add", "section": "apps", "data": {"name": "x", "target": ""}},
        {
            "action": "add",
            "section": "app_notes",
            "data": {"app": "x", "notes": "not-a-list"},
        },
        {
            "action": "add",
            "section": "app_notes",
            "data": {"app": "x", "notes": ["n"] * 6},
        },
        {"action": "add", "section": "preferences", "data": {"key": "k" * 81}},
    ]
    for args in cases:
        result = tool.execute(args)
        assert result.ok is False, args
        assert result.verdict == "failed"
        assert result.error_code == "user_data_error"
        assert result.message

    assert tool.execute({"action": "list"}).result == {
        "bookmarks": [],
        "shortcuts": [],
        "apps": [],
        "app_notes": {},
        "preferences": {},
    }


# ── singleton & registry ────────────────────────────────────────────────


def test_singleton_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reset_user_data_store()
    store = get_user_data_store()
    assert tools_get_store() is store
    store.add_bookmark("Docs", "https://docs.example.com")
    assert UserDataStore(tmp_path / "userdata.json").snapshot()["bookmarks"][0]["name"] == "Docs"

    tools_reset_store()
    assert get_user_data_store() is not store
    assert get_user_data_store().snapshot()["bookmarks"][0]["name"] == "Docs"


def test_tool_works_through_registry() -> None:
    registry = ToolRegistry()
    registry.register(_tool())
    result = registry.execute(
        "user_data",
        {
            "action": "add",
            "section": "preferences",
            "data": {"key": "theme", "value": "dark"},
        },
    )
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["preferences"] == {"theme": "dark"}
