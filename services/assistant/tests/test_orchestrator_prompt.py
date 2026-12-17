"""System prompt includes saved user data and generic-tool guidance."""

from __future__ import annotations

import sys
import types
from typing import Any, cast

import pytest

from jarvis.orchestration.orchestrator import Orchestrator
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
