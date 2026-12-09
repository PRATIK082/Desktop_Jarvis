"""Startup model warm-up tests (T2).

Verifies the background preload is best-effort: each provider is attempted
exactly once, failures are swallowed and logged, and FastAPI startup never
waits for a slow model load.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import jarvis.api.app as app_module
from jarvis.api.app import create_app, preload_models
from jarvis.config import settings

_EXPECTED_WARMUP_FAILURES = 2
_MAX_STARTUP_SECONDS = 3.0


class _FakeWarmProvider:
    def __init__(
        self,
        *,
        result: bool = True,
        exc: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self.calls = 0
        self.result = result
        self.exc = exc
        self.delay = delay

    async def warm_up(self, *args: Any, **kwargs: Any) -> bool:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.result


async def test_preload_models_warms_each_provider_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ollama_chat_model", "lfm3-audio:latest")
    chat = _FakeWarmProvider()
    stt = _FakeWarmProvider()

    results = await preload_models(chat, stt)

    assert results == {"chat": True, "stt": True}
    assert chat.calls == 1
    assert stt.calls == 1


async def test_preload_models_swallows_failures_and_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, object]]] = []

    def _capture(component: str, event: str, **kwargs: object) -> None:
        events.append((event, kwargs))

    monkeypatch.setattr(app_module, "log_event", _capture)
    monkeypatch.setattr(settings, "ollama_chat_model", "lfm3-audio:latest")
    chat = _FakeWarmProvider(exc=RuntimeError("ollama down"))
    stt = _FakeWarmProvider(exc=RuntimeError("stt down"))

    results = await preload_models(chat, stt)

    assert results == {"chat": False, "stt": False}
    assert chat.calls == 1
    assert stt.calls == 1
    failed = [kwargs for event, kwargs in events if event == "warmup_failed"]
    assert len(failed) == _EXPECTED_WARMUP_FAILURES
    assert all(kwargs.get("details") for kwargs in failed)
    assert all(isinstance(kwargs.get("duration_ms"), float) for kwargs in failed)


def test_startup_does_not_block_on_slow_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_chat = _FakeWarmProvider(delay=5.0)
    slow_stt = _FakeWarmProvider(delay=5.0)
    monkeypatch.setattr(app_module, "_get_ollama", lambda: slow_chat)
    monkeypatch.setattr(app_module, "_get_stt", lambda: slow_stt)
    monkeypatch.setattr(
        app_module.lifecycle,
        "check_dependencies",
        lambda: SimpleNamespace(ok=True, to_state="idle", error_code=None),
    )

    started = time.monotonic()
    with TestClient(create_app()):
        # Give the background task a moment to start; startup itself must
        # already have returned before this sleep begins.
        time.sleep(0.1)
    elapsed = time.monotonic() - started

    assert elapsed < _MAX_STARTUP_SECONDS, f"startup blocked on warm-up for {elapsed:.2f}s"
    assert slow_chat.calls == 1
    assert slow_stt.calls == 1
