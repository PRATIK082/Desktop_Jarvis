"""Hermetic latency regression tests for local audio providers and pipeline.

No real microphones, models, OpenWhispr app, Ollama server or Piper install
is needed: HTTP traffic is mocked with ``httpx.MockTransport`` and models are
in-memory fakes.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import jarvis.audio.pipeline as pipeline_module
import jarvis.audio.providers as provmod
from jarvis.audio.buffer import AudioChunk
from jarvis.audio.pipeline import VoicePipeline
from jarvis.audio.providers import (
    FasterWhisperSTT,
    OllamaAudioSTT,
    OpenWhisprSTT,
    PiperTTS,
    ResilientSTT,
)
from jarvis.orchestration.events import StreamChunkEvent, TranscriptEvent
from jarvis.providers.base import MockSTTProvider, MockTTSProvider

BRIDGE_TOKEN = "latency-test-token"  # noqa: S105 — not a real credential
_TIMEOUT_MSG = "provider hung"
_WAIT_FOR_MSG = "stop_recording must not wait for extra audio"
_FAST_SECONDS = 0.5
_FAST_COOLDOWN_SECONDS = 0.2
_TWO_CALLS = 2


def _write_bridge(tmp_path: Path, port: int = 8200) -> str:
    path = tmp_path / "cli-bridge.json"
    path.write_text(
        json.dumps({"version": 1, "port": port, "token": BRIDGE_TOKEN}),
        encoding="utf-8",
    )
    return str(path)


def _capture_provider_events(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []

    def _fake_log_event(component: str, event: str, **kwargs: Any) -> None:
        events.append((event, dict(kwargs)))

    monkeypatch.setattr(provmod, "log_event", _fake_log_event)
    return events


def _capture_pipeline_events(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []

    def _fake_log_event(component: str, event: str, **kwargs: Any) -> None:
        events.append((event, dict(kwargs)))

    monkeypatch.setattr(pipeline_module, "log_event", _fake_log_event)
    return events


# ── OpenWhispr bridge bounds ───────────────────────────────────────────


async def test_openwhispr_timeout_is_capped_and_cooldown_skips_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout(_TIMEOUT_MSG, request=request)

    events = _capture_provider_events(monkeypatch)
    provider = OpenWhisprSTT(
        model_name="openwhispr-ribbon-1",
        bridge_path=_write_bridge(tmp_path),
        timeout_s=60.0,
        transport=httpx.MockTransport(handler),
    )
    assert provider._request_timeout_s() <= provmod._OPENWHISPR_TIMEOUT_CAP_S

    try:
        assert await provider.transcribe_audio(b"audio") == ""
        # A hung bridge trips the breaker: the next turn fails over instantly.
        assert await provider.transcribe_audio(b"audio") == ""
        assert calls == 1
    finally:
        assert provider._cooldown_until > 0

    names = [event for event, _ in events]
    assert "openwhispr_request_failed" in names
    assert "openwhispr_cooldown_skip" in names


async def test_openwhispr_retry_shares_budget_and_is_skipped_when_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            500,
            json={"error": {"code": "invalid_response", "message": "junk"}},
        )

    events = _capture_provider_events(monkeypatch)
    provider = OpenWhisprSTT(
        model_name="openwhispr-ribbon-1",
        bridge_path=_write_bridge(tmp_path),
        timeout_s=0.05,
        transport=httpx.MockTransport(handler),
    )

    assert await provider.transcribe_audio(b"audio") == ""
    # The retry budget is smaller than the configured budget, so it is skipped.
    assert calls == 1
    names = [event for event, _ in events]
    assert "openwhispr_retry_skipped" in names
    assert "openwhispr_http_error" in names
    http_error = next(details for event, details in events if event == "openwhispr_http_error")
    assert http_error["details"]["attempts"] == 1


async def test_openwhispr_cooldown_retries_after_bridge_file_changes(
    tmp_path: Path,
) -> None:
    bridge = _write_bridge(tmp_path, port=8200)
    ports: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ports.append(request.url.port or 0)
        if len(ports) == 1:
            raise httpx.ReadTimeout(_TIMEOUT_MSG, request=request)
        return httpx.Response(200, json={"data": {"text": "hello there"}})

    provider = OpenWhisprSTT(
        model_name="openwhispr-ribbon-1",
        bridge_path=bridge,
        transport=httpx.MockTransport(handler),
    )
    assert await provider.transcribe_audio(b"audio") == ""

    _write_bridge(tmp_path, port=8201)
    os.utime(bridge, (1_700_000_000, 1_700_000_000))
    assert await provider.transcribe_audio(b"audio") == "hello there"
    assert ports == [8200, 8201]


async def test_openwhispr_discovery_failure_trips_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout(_TIMEOUT_MSG, request=request)

    events = _capture_provider_events(monkeypatch)
    provider = OpenWhisprSTT(
        model_name="",
        bridge_path=_write_bridge(tmp_path),
        timeout_s=60.0,
        transport=httpx.MockTransport(handler),
    )
    assert await provider.transcribe_audio(b"audio") == ""
    assert await provider.transcribe_audio(b"audio") == ""
    assert calls == 1
    assert "openwhispr_cooldown_skip" in [event for event, _ in events]


# ── Ollama audio bounds ────────────────────────────────────────────────


async def test_ollama_audio_timeouts_are_capped() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "hello there"})

    stt = OllamaAudioSTT(
        model_name="lfm3-audio:latest",
        base_url="http://127.0.0.1:11434",
        timeout_s=60.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        assert stt._request_timeout_s() == provmod._OLLAMA_AUDIO_TIMEOUT_CAP_S
        # Warm-up is off the request path and may wait for a cold model load.
        assert stt._warmup_timeout_s() == provmod._WARMUP_TIMEOUT_CAP_S
        assert stt._request_timeout_s() < stt._warmup_timeout_s()
    finally:
        await stt._client.aclose()


async def test_ollama_audio_timeout_trips_cooldown_and_skips_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout(_TIMEOUT_MSG, request=request)

    events = _capture_provider_events(monkeypatch)
    stt = OllamaAudioSTT(
        model_name="lfm3-audio:latest",
        base_url="http://127.0.0.1:11434",
        timeout_s=60.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        assert await stt.transcribe_audio(b"audio") == ""
        assert await stt.transcribe_audio(b"audio") == ""
        assert calls == 1
    finally:
        await stt._client.aclose()
    names = [event for event, _ in events]
    assert "ollama_audio_request_failed" in names
    assert "ollama_audio_cooldown_skip" in names


# ── ResilientSTT fallback chain bounds ─────────────────────────────────


async def test_resilient_stt_bounds_slow_provider_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Slow:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            await asyncio.sleep(5)
            return "too slow"

    class _Good:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            return "open the browser"

    events = _capture_provider_events(monkeypatch)
    stt = ResilientSTT([_Slow(), _Good()], provider_timeout_s=0.05, total_budget_s=1.0)
    started = time.monotonic()
    out = await stt.transcribe_audio(b"audio")
    elapsed = time.monotonic() - started

    assert out == "open the browser"
    assert elapsed < _FAST_SECONDS
    assert "stt_provider_timeout" in [event for event, _ in events]
    assert "stt_timing" in [event for event, _ in events]


async def test_resilient_stt_cooldown_skips_timed_out_provider_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_calls = 0

    class _Slow:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            nonlocal slow_calls
            slow_calls += 1
            await asyncio.sleep(5)
            return ""

    class _Good:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            return "hello jarvis"

    events = _capture_provider_events(monkeypatch)
    stt = ResilientSTT([_Slow(), _Good()], provider_timeout_s=0.02, total_budget_s=1.0)
    assert await stt.transcribe_audio(b"audio") == "hello jarvis"
    assert slow_calls == 1

    started = time.monotonic()
    assert await stt.transcribe_audio(b"audio") == "hello jarvis"
    assert slow_calls == 1
    assert time.monotonic() - started < _FAST_COOLDOWN_SECONDS
    assert "stt_provider_cooldown_skip" in [event for event, _ in events]


async def test_resilient_stt_total_budget_stops_fallback_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Hang:
        def __init__(self) -> None:
            self.calls = 0

        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            self.calls += 1
            await asyncio.sleep(5)
            return ""

    first, second = _Hang(), _Hang()
    events = _capture_provider_events(monkeypatch)
    stt = ResilientSTT([first, second], provider_timeout_s=0.05, total_budget_s=0.02)
    started = time.monotonic()
    assert await stt.transcribe_audio(b"audio") == ""
    elapsed = time.monotonic() - started

    assert elapsed < _FAST_SECONDS
    assert first.calls == 1
    assert second.calls == 0
    assert "stt_budget_exhausted" in [event for event, _ in events]


async def test_resilient_stt_empty_result_does_not_trigger_cooldown() -> None:
    class _Flaky:
        def __init__(self) -> None:
            self.calls = 0

        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            self.calls += 1
            return "" if self.calls == 1 else "hello jarvis"

    provider = _Flaky()
    stt = ResilientSTT([provider])
    assert await stt.transcribe_audio(b"audio") == ""
    assert await stt.transcribe_audio(b"audio") == "hello jarvis"
    assert provider.calls == _TWO_CALLS


# ── Model warm-up / reuse ─────────────────────────────────────────────


async def test_faster_whisper_concurrent_warmup_loads_model_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loads = 0

    class _FakeWhisperModel:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            nonlocal loads
            loads += 1
            time.sleep(0.05)

    monkeypatch.setattr(provmod, "WhisperModel", _FakeWhisperModel)
    stt = FasterWhisperSTT(model_name="tiny")

    results = await asyncio.gather(
        asyncio.to_thread(stt._ensure_loaded),
        asyncio.to_thread(stt._ensure_loaded),
        stt.warm_up(),
    )
    assert results == [True, True, True]
    assert loads == 1
    assert stt.available is True


async def test_piper_concurrent_warmup_and_synthesis_load_voice_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loads = 0
    synth_calls = 0

    class _FakeVoice:
        def synthesize(self, text: str, wav_buf: Any) -> None:
            nonlocal synth_calls
            synth_calls += 1
            time.sleep(0.02)
            wav_buf.write(b"RIFF" + text.encode())

    class _FakePiperVoice:
        @staticmethod
        def load(path: str) -> _FakeVoice:
            nonlocal loads
            loads += 1
            time.sleep(0.03)
            return _FakeVoice()

    class _FakePiper:
        PiperVoice = _FakePiperVoice

    async def _collect(stream: AsyncIterator[bytes]) -> bytes:
        return b"".join([chunk async for chunk in stream])

    monkeypatch.setattr(provmod, "_piper", _FakePiper)
    tts = PiperTTS(model_path="voice.onnx")

    warm, audio = await asyncio.gather(
        tts.warm_up(),
        _collect(tts.synthesize_stream("hello")),
    )
    assert warm is True
    assert audio == b"RIFFhello"
    assert loads == 1
    assert synth_calls == 1

    # Later utterances reuse the loaded voice instead of reloading it.
    more = await _collect(tts.synthesize_stream("again"))
    assert more == b"RIFFagain"
    assert loads == 1


# ── Pipeline latency paths ────────────────────────────────────────────


class _ScriptedOrchestrator:
    def __init__(self, events: list[Any] | None = None) -> None:
        self._events = events or []
        self.turns = 0

    async def run_turn(
        self, user_input: str, conversation_id: str, request_id: str
    ) -> AsyncIterator[Any]:
        self.turns += 1
        for event in self._events:
            yield event


class _HangingSTT:
    async def transcribe_stream(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
        async for _chunk in audio_chunks:
            pass
        await asyncio.sleep(5)
        yield "never"


async def test_pipeline_stt_timeout_returns_idle_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _capture_pipeline_events(monkeypatch)
    orch = _ScriptedOrchestrator()
    pipe = VoicePipeline(
        orchestrator=orch,
        stt_provider=_HangingSTT(),
        tts_provider=MockTTSProvider(),
        stt_timeout_s=0.05,
    )
    await pipe.start()
    await pipe.buffer.put(
        AudioChunk(data=b"\x00\x00" * 100, sample_rate=16000, channels=1, timestamp_ms=0.0)
    )
    await pipe.start_recording()
    started = time.monotonic()
    await pipe.stop_recording()
    elapsed = time.monotonic() - started
    await pipe.stop()

    assert orch.turns == 0
    assert pipe.current_state == "idle"
    assert elapsed < _FAST_SECONDS
    assert "stt_timeout" in [event for event, _ in events]


async def test_pipeline_stop_recording_does_not_wait_for_more_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NoWaitForAsyncio:
        def __getattr__(self, name: str) -> Any:
            if name == "wait_for":
                raise AssertionError(_WAIT_FOR_MSG)
            return getattr(asyncio, name)

    monkeypatch.setattr(pipeline_module, "asyncio", _NoWaitForAsyncio())
    orch = _ScriptedOrchestrator(
        [TranscriptEvent(role="assistant", text="The time is nine.", is_final=True)]
    )
    pipe = VoicePipeline(
        orchestrator=orch,
        stt_provider=MockSTTProvider(transcripts=["what time is it"]),
        tts_provider=MockTTSProvider(),
    )
    await pipe.start()
    await pipe.buffer.put(
        AudioChunk(data=b"\x00\x00" * 100, sample_rate=16000, channels=1, timestamp_ms=0.0)
    )
    await pipe.start_recording()
    await pipe.stop_recording()
    await pipe.stop()

    assert orch.turns == 1


async def test_pipeline_warmup_runs_stt_and_tts_concurrently() -> None:
    stt_started = asyncio.Event()
    tts_started = asyncio.Event()

    class _BarrierProvider:
        def __init__(self, mine: asyncio.Event, other: asyncio.Event) -> None:
            self._mine = mine
            self._other = other

        async def warm_up(self) -> bool:
            self._mine.set()
            await asyncio.wait_for(self._other.wait(), timeout=0.2)
            return True

    pipe = VoicePipeline(
        orchestrator=_ScriptedOrchestrator(),
        stt_provider=_BarrierProvider(stt_started, tts_started),
        tts_provider=_BarrierProvider(tts_started, stt_started),
    )
    results = await asyncio.wait_for(pipe.warm_up_providers(), timeout=1.0)
    assert results == {"stt": True, "tts": True}


async def test_pipeline_start_schedules_background_warmup() -> None:
    warmed = asyncio.Event()

    class _WarmProvider:
        async def warm_up(self) -> bool:
            warmed.set()
            return True

    pipe = VoicePipeline(
        orchestrator=_ScriptedOrchestrator(),
        stt_provider=_WarmProvider(),
        tts_provider=MockTTSProvider(),
    )
    await pipe.start()
    await asyncio.wait_for(warmed.wait(), timeout=0.5)
    await pipe.stop()


async def test_pipeline_logs_stage_timings_and_speaks_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _capture_pipeline_events(monkeypatch)

    class _RecordingTTS:
        def __init__(self) -> None:
            self.spoken: list[str] = []

        async def synthesize_stream(self, text: str) -> AsyncIterator[bytes]:
            self.spoken.append(text)
            yield b"\x00" * 160

    tts = _RecordingTTS()
    orch = _ScriptedOrchestrator(
        [
            TranscriptEvent(role="user", text="hello jarvis", is_final=True),
            StreamChunkEvent(delta="Hello "),
            StreamChunkEvent(delta="there."),
            TranscriptEvent(role="assistant", text="Hello there.", is_final=True),
        ]
    )
    pipe = VoicePipeline(
        orchestrator=orch,
        stt_provider=MockSTTProvider(transcripts=["hello jarvis"]),
        tts_provider=tts,
    )
    await pipe.start()
    await pipe.buffer.put(
        AudioChunk(data=b"\x00\x00" * 100, sample_rate=16000, channels=1, timestamp_ms=0.0)
    )
    await pipe.start_recording()
    await pipe.stop_recording()
    await pipe.stop()

    assert tts.spoken == ["Hello there."]
    names = [event for event, _ in events]
    for expected in (
        "stt_complete",
        "orchestration_complete",
        "first_audio_ready",
        "tts_complete",
    ):
        assert expected in names
    assert pipe.latency_metrics.get("first_audio", -1) >= 0
    assert pipe.latency_metrics.get("total_turn", -1) >= 0
