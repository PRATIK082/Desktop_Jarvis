"""System prompt includes saved user data and generic-tool guidance."""

from __future__ import annotations

import sys
import types
from typing import Any, cast

import pytest

from jarvis.orchestration.orchestrator import Orchestrator, TurnRecord
from jarvis.policy.engine import PolicyEngine
from jarvis.tools.registry import ToolRegistry

_STORE_ERROR = "store unavailable"
_MODULE_ERROR = "module broken"


class _FakeStore:
    def __init__(self, *, raise_error: bool = False) -> None:
        self.raise_error = raise_error
        self.front_app: str | None = None

    def context_for_prompt(self, front_app: str | None = None) -> str:
        if self.raise_error:
            raise RuntimeError(_STORE_ERROR)
        self.front_app = front_app
        return "User data (saved): Bookmarks: Docs=https://example.com; Shortcuts: mail=ctrl+m"

    def snapshot(self) -> dict[str, Any]:
        return {"app_notes": {"Excel": ["Keep formulas on row 1"]}}


def _orchestrator() -> Orchestrator:
    return Orchestrator(
        ollama=cast(Any, object()), registry=ToolRegistry(), policy=PolicyEngine()
    )


def _install_store(monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
    module = types.ModuleType("jarvis.userdata.store")
    module.get_user_data_store = lambda: store  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.userdata.store", module)


def test_prompt_injects_user_data_and_app_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore()
    _install_store(monkeypatch, store)

    prompt = _orchestrator()._system_prompt("conversation", {"front_app": "Excel"})

    assert "User data context:" in prompt
    assert "Bookmarks: Docs=https://example.com" in prompt
    assert "Keep formulas on row 1" in prompt
    assert store.front_app == "Excel"


def test_prompt_includes_act_and_user_data_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_store(monkeypatch, _FakeStore())

    prompt = _orchestrator()._system_prompt("conversation", {})

    for phrase in (
        "'act'",
        "'user_data'",
        "one command per line",
        "dry_run",
        "background",
        "guide",
        "drive",
        "confirmation",
        "bookmarks",
        "shortcuts",
        "preferences",
        "never invent stored entries",
        "no built-in site, app, or shortcut tables",
        "well-known URL",
        "ask the user",
        "never claim success",
    ):
        assert phrase in prompt, phrase


def test_prompt_survives_missing_or_broken_user_data(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_store(monkeypatch, _FakeStore(raise_error=True))
    prompt = _orchestrator()._system_prompt("conversation", {})
    assert "User data context:" in prompt
    assert "none saved" in prompt

    broken = types.ModuleType("jarvis.userdata.store")

    def _boom() -> Any:
        raise RuntimeError(_MODULE_ERROR)

    broken.get_user_data_store = _boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.userdata.store", broken)
    prompt = _orchestrator()._system_prompt("conversation", {})
    assert "User data context:" in prompt


def test_prompt_authorizes_desktop_control_and_documents_voice_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_store(monkeypatch, _FakeStore())

    prompt = _orchestrator()._system_prompt("conversation", {})

    for phrase in (
        "authorized desktop controller",
        "Desktop actions are authorized",
        "without asking for blanket permission",
        "Benign desktop tools run directly",
        "some Level 2 tools such as close_application show an approval card",
        "Level 3 destructive tools (delete_path, move_path, rename_path, sleep_pc, "
        "empty_recycle_bin, run_coding_agent) are denied by policy",
        "never promise or pretend to run them",
        "approval card",
        "act confirmation pill",
        "never self-confirm",
        "Current act mode: drive.",
        "take control",
        "drive mode",
        "guide mode",
        "background mode",
        "dry run",
        "confirm",
        "cancel",
        "https://mail.google.com",
        "Prefer concrete tools or 'act' over asking",
    ):
        assert phrase in prompt, phrase
    assert "only destructive tools need an approval card" not in prompt
    assert "destructive ones (delete, move, rename, clicking, sleep, coding agents)" not in prompt


def test_prompt_guides_tool_json_shape_and_desktop_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_store(monkeypatch, _FakeStore())

    prompt = _orchestrator()._system_prompt("conversation", {})

    for phrase in (
        "Tool call JSON shape",
        '{"tool_calls":[{"tool_id":"<exact tool id>","arguments":{...}}],"text":""}',
        'Never write {"action":"...","args":{...}}',
        "open_application",
        "launch_app",
        "open Excel",
        "Visual Studio Code",
        "notes.md",
        "browse_to",
        "open_url",
        "https://www.youtube.com/results?search_query=",
        "https://www.google.com/search?q=",
        "https://www.bing.com/search?q=",
        "editor_control",
        "quick_open",
        "find_text",
        "switch_tab",
        "ctrl+p",
        "ctrl+f",
        "ctrl+tab",
        '{"tool_calls":[{"tool_id":"editor_control","arguments":'
        '{"action":"quick_open","path":"src/app.py"}}]}',
        "'done' means checked and true",
        "'unverified' means the request went out but stayed unconfirmed",
        "'failed' means it did not happen",
        "'ask' means nothing was done",
        "'started' means it is under way",
    ):
        assert phrase in prompt, phrase
    assert '(for example {"action":"quick_open"' not in prompt


def test_prompt_includes_current_act_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_store(monkeypatch, _FakeStore())
    fake_service = types.SimpleNamespace(
        state=lambda: {"mode": "guide", "pending": None, "tasks": [], "notes": []}
    )
    monkeypatch.setattr(
        "jarvis.act.service.get_act_service", lambda: fake_service, raising=False
    )

    prompt = _orchestrator()._system_prompt("conversation", {})

    assert "Current act mode: guide." in prompt


def test_prompt_mentions_pending_action_for_voice_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_store(monkeypatch, _FakeStore())
    fake_service = types.SimpleNamespace(
        state=lambda: {
            "mode": "drive",
            "pending": {
                "id": "p1",
                "command_raw": 'delete "notes.txt"',
                "reason": "destructive action",
            },
            "tasks": [],
            "notes": [],
        }
    )
    monkeypatch.setattr(
        "jarvis.act.service.get_act_service", lambda: fake_service, raising=False
    )

    prompt = _orchestrator()._system_prompt("local_action", {})

    assert "waiting for confirmation" in prompt
    assert 'delete "notes.txt"' in prompt


class _CatalogProbeLLM:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        self.messages = list(kwargs["messages"])
        return {"tool_calls": [], "text": "Hello there."}


@pytest.mark.asyncio
async def test_tool_catalog_prompt_guides_desktop_control_and_act(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_store(monkeypatch, _FakeStore())
    llm = _CatalogProbeLLM()
    registry = ToolRegistry()
    orch = Orchestrator(
        ollama=cast(Any, llm), registry=registry, policy=PolicyEngine()
    )
    turn = TurnRecord(
        request_id="r1",
        conversation_id="c1",
        user_input="take control of my pc",
        category="local_action",
    )
    events = [
        event
        async for event in orch._run_loop(
            user_input="take control of my pc",
            category="local_action",
            context={},
            request_id="r1",
            conversation_id="c1",
            turn=turn,
            model="m",
        )
    ]
    assert events
    catalog_message = "\n".join(
        str(message.get("content", ""))
        for message in llm.messages
        if message.get("role") == "system"
    )
    for phrase in (
        "authorized desktop controller",
        "without asking for blanket permission",
        "Benign desktop tools run directly",
        "some Level 2 tools such as close_application show an approval card",
        "Level 3 destructive tools",
        "are denied by policy",
        "never promise or pretend to run",
        "act confirmation pill",
        "never self-confirm",
        "approval card",
        "Use 'act' for multi-step mouse, keyboard, or app UI work",
        "one command per line",
        "drive mode by default",
        "take control",
        "confirm or cancel",
        "Tool call JSON shape",
        '{"tool_calls":[{"tool_id":"<exact tool id>","arguments":{...}}],"text":""}',
        "open_application",
        "Visual Studio Code",
        "browse_to",
        "https://www.youtube.com/results?search_query=",
        "https://www.google.com/search?q=",
        "https://www.bing.com/search?q=",
        "editor_control",
        "quick_open",
        "find_text",
        "switch_tab",
        "Speak verdicts honestly",
    ):
        assert phrase in catalog_message, phrase
