"""Tests for the act, user-data, diagnostics and clock telemetry REST routes.

Sibling subsystems (act service, user-data store, diagnostics, clocks) are
stubbed via the route module's lazy resolvers, so these tests verify the HTTP
contract without touching the OS or the user's real data files.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette import status as http_status

from jarvis.api import act_routes
from jarvis.api import app as app_module
from jarvis.api.app import create_app
from jarvis.config import settings

AUTH = {"Authorization": "Bearer secret123"}
DEFAULT_CLOCK_LIMIT = 50
MAX_CLOCK_LIMIT = 500
CUSTOM_CLOCK_LIMIT = 25


class _FakeOllama:
    async def list_models(self) -> list[str]:
        return []


class _FakeResult:
    def __init__(self, *, ok: bool = True, mode: str = "dry_run") -> None:
        self._payload: dict[str, Any] = {
            "ok": ok,
            "mode": mode,
            "outcomes": [],
            "annotations": [],
            "pending": None,
            "spoken": [],
            "notes": [],
            "done": None,
            "telemetry": {},
        }

    def to_dict(self) -> dict[str, Any]:
        return dict(self._payload)


class _FakeActService:
    def __init__(self) -> None:
        self.mode = "dry_run"
        self.run_calls: list[dict[str, Any]] = []
        self.confirm_calls: list[tuple[str, bool]] = []
        self.raise_on_run: ValueError | None = None

    def state(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "pending": None,
            "tasks": [{"title": "demo", "status": "open", "active": False}],
            "notes": ["hello"],
        }

    def set_mode(self, mode: str) -> None:
        if mode not in {"dry_run", "background", "drive", "guide"}:
            msg = f"invalid act mode: {mode}"
            raise ValueError(msg)
        self.mode = mode

    def run_script(self, script: str, **kwargs: Any) -> _FakeResult:
        if self.raise_on_run is not None:
            raise self.raise_on_run
        self.run_calls.append({"script": script, **kwargs})
        return _FakeResult(ok=True, mode=self.mode)

    def confirm(self, confirmation_id: str, approve: bool) -> _FakeResult:
        self.confirm_calls.append((confirmation_id, approve))
        return _FakeResult(ok=approve, mode=self.mode)


class _FakeUserDataStore:
    def __init__(self) -> None:
        self.snapshot_data: dict[str, Any] = {
            "bookmarks": [{"name": "Example", "url": "https://example.com", "aliases": []}],
            "shortcuts": [],
            "apps": [],
            "app_notes": {},
            "preferences": {},
        }
        self.applied: list[tuple[str, dict[str, Any]]] = []

    def snapshot(self) -> dict[str, Any]:
        return dict(self.snapshot_data)

    def apply_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "invalid":
            msg = f"unknown user-data action: {action}"
            raise ValueError(msg)
        self.applied.append((action, payload))
        updated = dict(self.snapshot_data)
        updated["preferences"] = {"last_action": action}
        return updated


class _FakeRecorder:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self._entries = entries
        self.limits: list[int] = []

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        self.limits.append(limit)
        return self._entries[-limit:]


@pytest.fixture()
def fake_service() -> _FakeActService:
    return _FakeActService()


@pytest.fixture()
def fake_store() -> _FakeUserDataStore:
    return _FakeUserDataStore()


@pytest.fixture()
def fake_recorder() -> _FakeRecorder:
    return _FakeRecorder(
        [
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "observation_ms": 0.0,
                "transport_ms": 0.0,
                "inference_ms": 1.0,
                "dispatch_ms": 2.0,
                "app_response_ms": 3.0,
                "feedback_ms": 0.0,
                "total_ms": 6.0,
            }
        ]
    )


@pytest.fixture()
def doctor_calls() -> list[dict[str, Any]]:
    return []


@pytest.fixture()
def client(
    monkeypatch: pytest.MonkeyPatch,
    fake_service: _FakeActService,
    fake_store: _FakeUserDataStore,
    fake_recorder: _FakeRecorder,
    doctor_calls: list[dict[str, Any]],
) -> TestClient:
    monkeypatch.setattr(settings, "auth_token", "secret123")
    monkeypatch.setattr(settings, "ollama_chat_model", "")
    monkeypatch.setattr(app_module, "_ollama_client", _FakeOllama())
    monkeypatch.setattr(act_routes, "_get_act_service", lambda: fake_service)
    monkeypatch.setattr(act_routes, "_get_user_data_store", lambda: fake_store)
    monkeypatch.setattr(act_routes, "_make_clock_recorder", lambda: fake_recorder)

    def _fake_doctor(**kwargs: Any) -> dict[str, Any]:
        doctor_calls.append(dict(kwargs))
        return {
            "healthy": True,
            "checks": [],
            "generated_at": "2026-01-01T00:00:00Z",
            "platform": "win32/Windows",
        }

    monkeypatch.setattr(act_routes, "_run_doctor", _fake_doctor)
    return TestClient(create_app())


def test_new_routes_require_auth(client: TestClient) -> None:
    cases = [
        ("get", "/v1/act/state", None),
        ("post", "/v1/act/mode", {"mode": "dry_run"}),
        ("post", "/v1/act/run", {"script": "wait 10"}),
        (
            "post",
            "/v1/act/confirm",
            {"confirmation_id": "abc", "approve": True},
        ),
        ("get", "/v1/user-data", None),
        ("post", "/v1/user-data", {"action": "list", "payload": {}}),
        ("get", "/v1/doctor", None),
        ("get", "/v1/telemetry/clocks", None),
    ]
    for method, path, body in cases:
        call = getattr(client, method)
        if body is None:
            resp = call(path)
        else:
            resp = call(path, json=body)
        assert resp.status_code == http_status.HTTP_401_UNAUTHORIZED, (path, resp.text)
        wrong = call(
            path,
            headers={"Authorization": "Bearer wrong"},
            **({} if body is None else {"json": body}),
        )
        assert wrong.status_code == http_status.HTTP_401_UNAUTHORIZED, path


def test_get_act_state_returns_service_state(
    client: TestClient,
    fake_service: _FakeActService,
) -> None:
    resp = client.get("/v1/act/state", headers=AUTH)
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    body = resp.json()
    assert body["mode"] == "dry_run"
    assert body["pending"] is None
    assert body["tasks"] == [{"title": "demo", "status": "open", "active": False}]
    assert body["notes"] == ["hello"]
    assert fake_service.mode == "dry_run"


def test_set_act_mode_updates_and_returns_state(
    client: TestClient,
    fake_service: _FakeActService,
) -> None:
    resp = client.post("/v1/act/mode", headers=AUTH, json={"mode": "guide"})
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert resp.json()["mode"] == "guide"
    assert fake_service.mode == "guide"

    listed = client.get("/v1/act/state", headers=AUTH)
    assert listed.json()["mode"] == "guide"


def test_set_act_mode_invalid_returns_400(client: TestClient) -> None:
    resp = client.post("/v1/act/mode", headers=AUTH, json={"mode": "turbo"})
    assert resp.status_code == http_status.HTTP_400_BAD_REQUEST, resp.text
    body = resp.json()
    assert "detail" in body
    assert "turbo" in body["detail"]


def test_run_act_passes_body_fields_and_returns_result(
    client: TestClient,
    fake_service: _FakeActService,
) -> None:
    payload = {
        "script": "move 10 20\nsay \"hi\"",
        "elements": [{"index": 1, "name": "OK"}],
        "screen_bounds": {"left": 0.0, "top": 0.0, "width": 1920.0, "height": 1080.0},
        "front_app": "Notepad",
        "compose_like": True,
        "sensitive_field": False,
        "danger_target": True,
        "confirm_enabled": False,
        "confirmed": True,
    }
    resp = client.post("/v1/act/run", headers=AUTH, json=payload)
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["mode"] == "dry_run"
    assert len(fake_service.run_calls) == 1
    call = fake_service.run_calls[0]
    assert call["script"] == payload["script"]
    assert call["elements"] == payload["elements"]
    assert call["screen_bounds"] == payload["screen_bounds"]
    assert call["front_app"] == "Notepad"
    assert call["compose_like"] is True
    assert call["sensitive_field"] is False
    assert call["danger_target"] is True
    # Client-provided bypass fields are accepted for compatibility but ignored.
    assert call["confirm_enabled"] is True
    assert call["confirmed"] is False


def test_run_act_cannot_disable_or_self_confirm_gate(
    client: TestClient,
    fake_service: _FakeActService,
) -> None:
    resp = client.post(
        "/v1/act/run",
        headers=AUTH,
        json={
            "script": "press alt+f4",
            "confirm_enabled": False,
            "confirmed": True,
        },
    )
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    call = fake_service.run_calls[-1]
    assert call["confirm_enabled"] is True
    assert call["confirmed"] is False


def test_run_act_defaults(
    client: TestClient,
    fake_service: _FakeActService,
) -> None:
    resp = client.post("/v1/act/run", headers=AUTH, json={"script": "wait 5"})
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    call = fake_service.run_calls[0]
    assert call["elements"] is None
    assert call["screen_bounds"] is None
    assert call["front_app"] is None
    assert call["compose_like"] is False
    assert call["sensitive_field"] is False
    assert call["danger_target"] is False
    assert call["confirm_enabled"] is True
    assert call["confirmed"] is False


def test_run_act_value_error_returns_400(
    client: TestClient,
    fake_service: _FakeActService,
) -> None:
    fake_service.raise_on_run = ValueError("script is too long")
    resp = client.post("/v1/act/run", headers=AUTH, json={"script": "x" * 100})
    assert resp.status_code == http_status.HTTP_400_BAD_REQUEST, resp.text
    assert resp.json()["detail"] == "script is too long"


def test_run_act_requires_script(client: TestClient) -> None:
    resp = client.post("/v1/act/run", headers=AUTH, json={})
    assert resp.status_code == http_status.HTTP_422_UNPROCESSABLE_ENTITY, resp.text


def test_confirm_act_forwards_id_and_decision(
    client: TestClient,
    fake_service: _FakeActService,
) -> None:
    resp = client.post(
        "/v1/act/confirm",
        headers=AUTH,
        json={"confirmation_id": "deadbeef", "approve": True},
    )
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert resp.json()["ok"] is True
    assert fake_service.confirm_calls == [("deadbeef", True)]

    resp = client.post(
        "/v1/act/confirm",
        headers=AUTH,
        json={"confirmation_id": "deadbeef", "approve": False},
    )
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert resp.json()["ok"] is False
    assert fake_service.confirm_calls[-1] == ("deadbeef", False)


def test_get_user_data_returns_snapshot(
    client: TestClient,
    fake_store: _FakeUserDataStore,
) -> None:
    resp = client.get("/v1/user-data", headers=AUTH)
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    body = resp.json()
    assert body["bookmarks"][0]["name"] == "Example"
    assert body == fake_store.snapshot_data


def test_post_user_data_applies_action(
    client: TestClient,
    fake_store: _FakeUserDataStore,
) -> None:
    resp = client.post(
        "/v1/user-data",
        headers=AUTH,
        json={
            "action": "set_preference",
            "payload": {"key": "theme", "value": "dark"},
        },
    )
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert resp.json()["preferences"] == {"last_action": "set_preference"}
    assert fake_store.applied == [
        ("set_preference", {"key": "theme", "value": "dark"})
    ]


def test_post_user_data_invalid_action_returns_400(
    client: TestClient,
    fake_store: _FakeUserDataStore,
) -> None:
    resp = client.post(
        "/v1/user-data",
        headers=AUTH,
        json={"action": "invalid", "payload": {}},
    )
    assert resp.status_code == http_status.HTTP_400_BAD_REQUEST, resp.text
    assert "invalid" in resp.json()["detail"]
    assert fake_store.applied == []


def test_doctor_returns_report_without_network(
    client: TestClient,
    doctor_calls: list[dict[str, Any]],
) -> None:
    resp = client.get("/v1/doctor", headers=AUTH)
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    body = resp.json()
    assert body["healthy"] is True
    assert body["checks"] == []
    # include_ollama must stay off by default (no live network on this route).
    assert doctor_calls == [{}]


def test_clocks_default_and_clamped_limit(
    client: TestClient,
    fake_recorder: _FakeRecorder,
) -> None:
    entry = fake_recorder._entries[0]

    resp = client.get("/v1/telemetry/clocks", headers=AUTH)
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert resp.json() == {"entries": [entry]}
    assert fake_recorder.limits[-1] == DEFAULT_CLOCK_LIMIT

    resp = client.get("/v1/telemetry/clocks", headers=AUTH, params={"limit": 0})
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert fake_recorder.limits[-1] == 1

    resp = client.get("/v1/telemetry/clocks", headers=AUTH, params={"limit": -5})
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert fake_recorder.limits[-1] == 1

    resp = client.get("/v1/telemetry/clocks", headers=AUTH, params={"limit": 9999})
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert fake_recorder.limits[-1] == MAX_CLOCK_LIMIT

    resp = client.get(
        "/v1/telemetry/clocks",
        headers=AUTH,
        params={"limit": CUSTOM_CLOCK_LIMIT},
    )
    assert resp.status_code == http_status.HTTP_200_OK, resp.text
    assert fake_recorder.limits[-1] == CUSTOM_CLOCK_LIMIT
