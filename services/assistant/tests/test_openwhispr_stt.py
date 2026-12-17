"""OpenWhispr bridge STT tests — no OpenWhispr install required.

The bridge is exercised through ``httpx.MockTransport`` so the tests assert
the exact request JARVIS makes (bearer auth, temporary file path, model)
without starting the desktop app or downloading a model.
"""

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

import jarvis.audio.providers as provmod
from jarvis.audio.providers import OpenWhisprSTT

BRIDGE_TOKEN = "test-token"  # noqa: S105 — not a real credential
_EXPECTED_RETRY_ATTEMPTS = 2


def _write_bridge(tmp_path: Path, port: int = 8200) -> str:
    path = tmp_path / "cli-bridge.json"
    path.write_text(
        json.dumps({"version": 1, "port": port, "token": BRIDGE_TOKEN}),
        encoding="utf-8",
    )
    return str(path)


def _provider(
    bridge_path: str,
    handler: Any,
    model: str = "",
) -> OpenWhisprSTT:
    return OpenWhisprSTT(
        model_name=model,
        bridge_path=bridge_path,
        transport=httpx.MockTransport(handler),
    )


async def test_missing_bridge_returns_empty(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        pytest.fail(f"the bridge must not be called: {request.url}")

    provider = _provider(str(tmp_path / "missing.json"), handler)

    assert await provider.transcribe_audio(b"audio") == ""
    assert await provider.health() is False


async def test_transcribes_through_bridge_and_removes_temp_file(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        clip = Path(body["path"])
        seen["auth"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        seen["body"] = body
        seen["clip"] = clip
        seen["existed"] = clip.exists()
        seen["audio"] = clip.read_bytes()
        return httpx.Response(200, json={"data": {"text": "open excel"}})

    provider = _provider(
        _write_bridge(tmp_path),
        handler,
        model="openwhispr-ribbon-1",
    )
    text = await provider.transcribe_audio(b"fake-webm-bytes", suffix=".webm")

    assert text == "open excel"
    assert seen["auth"] == f"Bearer {BRIDGE_TOKEN}"
    assert seen["url"] == "http://127.0.0.1:8200/v1/transcribe"
    assert seen["body"]["model"] == "openwhispr-ribbon-1"
    assert seen["body"]["language"] == "en"
    assert str(seen["body"]["path"]).endswith(".webm")
    assert seen["existed"] is True
    assert seen["audio"] == b"fake-webm-bytes"
    # The clip is a temporary file: it must not outlive the request.
    assert seen["clip"].exists() is False


async def test_not_downloaded_reports_and_forgets_model(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "validation_error",
                    "message": "Model 'whisper:base' is not downloaded.",
                }
            },
        )

    provider = _provider(_write_bridge(tmp_path), handler, model="whisper:base")

    assert await provider.transcribe_audio(b"audio") == ""
    # The cached choice is stale, so the next turn re-discovers.
    assert provider.model_name == ""


async def test_empty_and_degenerate_text_are_rejected(tmp_path: Path) -> None:
    replies = iter(["   ", "aaaaaaaaaaaa"])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"text": next(replies)}})

    provider = _provider(_write_bridge(tmp_path), handler, model="openwhispr-ribbon-1")

    assert await provider.transcribe_audio(b"audio") == ""
    assert await provider.transcribe_audio(b"audio") == ""


def _capture_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []

    def _fake_log_event(component: str, event: str, **kwargs: Any) -> None:
        events.append((event, dict(kwargs)))

    monkeypatch.setattr(provmod, "log_event", _fake_log_event)
    return events


async def test_empty_reply_logs_empty_not_degenerate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"text": "   "}})

    events = _capture_events(monkeypatch)
    provider = _provider(_write_bridge(tmp_path), handler, model="openwhispr-ribbon-1")

    assert await provider.transcribe_audio(b"audio") == ""
    names = [event for event, _ in events]
    assert "openwhispr_empty_transcript" in names
    assert "openwhispr_degenerate" not in names
    assert "openwhispr_transcribed" not in names
    empty_details = next(
        details for event, details in events if event == "openwhispr_empty_transcript"
    )
    assert empty_details["details"]["chars"] == 0


async def test_degenerate_reply_logs_degenerate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"text": "aaaaaaaaaaaa"}})

    events = _capture_events(monkeypatch)
    provider = _provider(_write_bridge(tmp_path), handler, model="openwhispr-ribbon-1")

    assert await provider.transcribe_audio(b"audio") == ""
    names = [event for event, _ in events]
    assert "openwhispr_degenerate" in names
    assert "openwhispr_empty_transcript" not in names
    assert "openwhispr_transcribed" not in names


async def test_unicode_transcript_is_not_dropped(tmp_path: Path) -> None:
    transcript = "नमस्ते जार्विस कृपया आज की खबरें बताओ"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"text": transcript}})

    provider = _provider(_write_bridge(tmp_path), handler, model="openwhispr-ribbon-1")

    assert await provider.transcribe_audio(b"audio") == transcript


async def test_transient_500_invalid_response_is_retried_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                500,
                json={"error": {"code": "invalid_response", "message": "model returned junk"}},
            )
        return httpx.Response(200, json={"data": {"text": "open the browser"}})

    events = _capture_events(monkeypatch)
    provider = _provider(_write_bridge(tmp_path), handler, model="openwhispr-ribbon-1")

    assert await provider.transcribe_audio(b"audio") == "open the browser"
    assert calls == _EXPECTED_RETRY_ATTEMPTS
    names = [event for event, _ in events]
    assert "openwhispr_retrying" in names
    assert "openwhispr_transcribed" in names
    assert "openwhispr_http_error" not in names


async def test_persistent_500_reports_clear_http_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            httpx.codes.INTERNAL_SERVER_ERROR,
            json={
                "error": {"code": "invalid_response", "message": "model returned invalid response"}
            },
        )

    events = _capture_events(monkeypatch)
    provider = _provider(_write_bridge(tmp_path), handler, model="openwhispr-ribbon-1")

    assert await provider.transcribe_audio(b"audio") == ""
    assert calls == _EXPECTED_RETRY_ATTEMPTS
    error_details = next(details for event, details in events if event == "openwhispr_http_error")
    assert error_details["details"]["status"] == httpx.codes.INTERNAL_SERVER_ERROR
    assert error_details["details"]["error_code"] == "invalid_response"
    assert error_details["details"]["error_message"] == "model returned invalid response"
    assert error_details["details"]["attempts"] == _EXPECTED_RETRY_ATTEMPTS
    assert "openwhispr_transcribed" not in [event for event, _ in events]


async def test_400_clip_rejected_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            json={"error": {"code": "bad_request", "message": "audio too short"}},
        )

    events = _capture_events(monkeypatch)
    provider = _provider(_write_bridge(tmp_path), handler, model="openwhispr-ribbon-1")

    assert await provider.transcribe_audio(b"audio") == ""
    assert calls == 1
    names = [event for event, _ in events]
    assert "openwhispr_clip_rejected" in names
    assert "openwhispr_http_error" not in names
    assert provider.model_name == "openwhispr-ribbon-1"


async def test_auto_discovery_prefers_ribbon(tmp_path: Path) -> None:
    posted: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/transcribe/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "provider": "nvidia",
                            "model": "parakeet-tdt-0.6b-v3",
                            "downloaded": True,
                        },
                        {
                            "provider": "openwhispr",
                            "model": "openwhispr-ribbon-1",
                            "downloaded": True,
                        },
                        {"provider": "whisper", "model": "base", "downloaded": False},
                    ]
                },
            )
        posted.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"text": "hello there"}})

    provider = _provider(_write_bridge(tmp_path), handler)

    assert await provider.transcribe_audio(b"audio") == "hello there"
    assert posted["model"] == "openwhispr-ribbon-1"


async def test_no_downloaded_model_returns_empty(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/transcribe/models":
            return httpx.Response(
                200,
                json={"data": [{"provider": "whisper", "model": "base", "downloaded": False}]},
            )
        pytest.fail("transcribe must not be called without a model")

    provider = _provider(_write_bridge(tmp_path), handler)

    assert await provider.transcribe_audio(b"audio") == ""


async def test_health_and_warm_up(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"data": {"ok": True, "version": 1}})
        body = json.loads(request.content)
        assert str(body["path"]).endswith(".wav")
        return httpx.Response(200, json={"data": {"text": ""}})

    provider = _provider(_write_bridge(tmp_path), handler, model="openwhispr-ribbon-1")

    assert await provider.health() is True
    assert await provider.warm_up() is True
    assert calls == ["/v1/health", "/v1/transcribe"]


async def test_rewritten_bridge_file_moves_port(tmp_path: Path) -> None:
    bridge = _write_bridge(tmp_path, port=8200)
    ports: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ports.append(request.url.port or 0)
        return httpx.Response(200, json={"data": {"text": "ok"}})

    provider = _provider(bridge, handler, model="openwhispr-ribbon-1")
    assert await provider.transcribe_audio(b"a") == "ok"

    _write_bridge(tmp_path, port=8201)
    # Force a distinct mtime so the cache invalidation is deterministic.
    os.utime(bridge, (1_700_000_000, 1_700_000_000))
    assert await provider.transcribe_audio(b"a") == "ok"

    assert ports == [8200, 8201]


def test_build_stt_selects_openwhispr() -> None:
    assert isinstance(provmod.build_stt("openwhispr"), OpenWhisprSTT)

    auto = provmod.build_stt("auto")
    assert isinstance(auto, provmod.ResilientSTT)
    assert isinstance(auto._providers[0], OpenWhisprSTT)
