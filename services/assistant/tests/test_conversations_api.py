"""Tests for the conversation-history REST endpoints (Phase 5).

The orchestrator persists one JSONL record per completed turn under
``<conversations_dir>/<conversation_id>.jsonl``. These tests write through that
existing persistence path and read the conversations back through the API, so
the UI can list and resume sessions after an app restart.

Hermetic: Ollama is stubbed and the conversation directory is redirected to a
tmp path.
"""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from fastapi.testclient import TestClient
from starlette import status as http_status

import jarvis.api.app as app_module
from jarvis.api.app import create_app
from jarvis.config import settings
from jarvis.orchestration.orchestrator import Orchestrator, TurnRecord
from jarvis.policy.engine import PolicyEngine
from jarvis.providers.base import LLMProvider
from jarvis.tools.registry import ToolRegistry

AUTH = {"Authorization": "Bearer secret123"}

# One persisted turn renders a user message plus an assistant message.
MESSAGES_PER_TURN = 2


class _FakeOllama:
    async def list_models(self) -> list[str]:
        return []


@pytest.fixture()
def conversations_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Path:
    directory = tmp_path / "conversations"
    monkeypatch.setattr(settings, "conversations_dir", str(directory))
    return directory


@pytest.fixture()
def client(conversations_dir: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "auth_token", "secret123")
    monkeypatch.setattr(settings, "ollama_chat_model", "")
    monkeypatch.setattr(app_module, "_ollama_client", _FakeOllama())
    return TestClient(create_app())


def _persist_turn(
    conversation_id: str,
    user_input: str,
    final_response: str,
    *,
    request_id: str,
    started_at: str,
    completed_at: str,
) -> None:
    """Write one turn through the orchestrator's real persistence path."""
    orchestrator = Orchestrator(
        ollama=cast(LLMProvider, object()),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    turn = TurnRecord(
        request_id=request_id,
        conversation_id=conversation_id,
        user_input=user_input,
        category="conversation",
        final_response=final_response,
        started_at=started_at,
        completed_at=completed_at,
    )
    orchestrator._persist_turn(turn)  # exercising the real persistence path


def test_conversations_require_auth(client: TestClient) -> None:
    assert client.get("/v1/conversations").status_code == http_status.HTTP_401_UNAUTHORIZED
    assert (
        client.get("/v1/conversations/some-id").status_code
        == http_status.HTTP_401_UNAUTHORIZED
    )


def test_list_empty_when_nothing_persisted(client: TestClient) -> None:
    resp = client.get("/v1/conversations", headers=AUTH)
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    body = resp.json()
    assert body["conversations"] == []
    assert body["count"] == 0


def test_list_returns_sessions_newest_first(client: TestClient) -> None:
    _persist_turn(
        "older-session",
        "first question",
        "first answer",
        request_id="req-older",
        started_at="2026-01-01T10:00:00+00:00",
        completed_at="2026-01-01T10:00:05+00:00",
    )
    _persist_turn(
        "newer-session",
        "latest question",
        "latest answer",
        request_id="req-newer",
        started_at="2026-01-02T10:00:00+00:00",
        completed_at="2026-01-02T10:00:05+00:00",
    )

    resp = client.get("/v1/conversations", headers=AUTH)
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    body = resp.json()
    assert body["count"] == len(body["conversations"])
    assert [c["id"] for c in body["conversations"]] == [
        "newer-session",
        "older-session",
    ]
    newest = body["conversations"][0]
    assert newest["title"] == "latest question"
    assert newest["updated_at"] == "2026-01-02T10:00:05+00:00"
    assert newest["message_count"] == MESSAGES_PER_TURN


def test_get_returns_ordered_messages(client: TestClient) -> None:
    _persist_turn(
        "session-one",
        "hello",
        "hi there",
        request_id="req-1",
        started_at="2026-01-01T10:00:00+00:00",
        completed_at="2026-01-01T10:00:01+00:00",
    )
    _persist_turn(
        "session-one",
        "second turn",
        "second reply",
        request_id="req-2",
        started_at="2026-01-01T10:01:00+00:00",
        completed_at="2026-01-01T10:01:01+00:00",
    )

    resp = client.get("/v1/conversations/session-one", headers=AUTH)
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    body = resp.json()
    assert body["conversation_id"] == "session-one"
    assert [m["role"] for m in body["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert [m["text"] for m in body["messages"]] == [
        "hello",
        "hi there",
        "second turn",
        "second reply",
    ]
    assert body["messages"][0]["timestamp"] == "2026-01-01T10:00:00+00:00"
    assert body["messages"][3]["timestamp"] == "2026-01-01T10:01:01+00:00"
    assert body["count"] == MESSAGES_PER_TURN * 2


def test_persisted_ws_style_turn_round_trips(client: TestClient) -> None:
    # "web-turn" is the id existing WS/REST clients send today; it must remain
    # readable after the UI starts sending real session ids.
    _persist_turn(
        "web-turn",
        "legacy typed turn",
        "legacy reply",
        request_id="req-legacy",
        started_at="2026-01-03T10:00:00+00:00",
        completed_at="2026-01-03T10:00:01+00:00",
    )

    listing = client.get("/v1/conversations", headers=AUTH).json()
    assert [c["id"] for c in listing["conversations"]] == ["web-turn"]

    detail = client.get("/v1/conversations/web-turn", headers=AUTH).json()
    assert [m["text"] for m in detail["messages"]] == [
        "legacy typed turn",
        "legacy reply",
    ]


def test_unknown_conversation_returns_404(client: TestClient) -> None:
    resp = client.get("/v1/conversations/does-not-exist", headers=AUTH)
    assert resp.status_code == http_status.HTTP_404_NOT_FOUND, resp.text


def test_path_traversal_id_returns_404(client: TestClient) -> None:
    resp = client.get("/v1/conversations/..%2F..%2Fsecrets", headers=AUTH)
    assert resp.status_code == http_status.HTTP_404_NOT_FOUND, resp.text
