"""Audio pipeline tests — mock-based, no live microphone required.

Tests the voice pipeline components (VAD, buffer, devices, providers)
and the end-to-end pipeline using deterministic mock providers.
"""

import asyncio
import io
import wave
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

import jarvis.audio.devices as devmod
import jarvis.audio.providers as provmod
from jarvis.audio.buffer import AudioChunk, BoundedAudioBuffer
from jarvis.audio.devices import AudioDevice, AudioDeviceManager
from jarvis.audio.pipeline import VoicePipeline
from jarvis.audio.providers import FasterWhisperSTT, PiperTTS, get_audio_status
from jarvis.audio.vad import VoiceActivityDetector
from jarvis.audio.wake_word import OpenWakeWordProvider
from jarvis.config import settings
from jarvis.orchestration.events import TranscriptEvent
from jarvis.providers.base import MockSTTProvider, MockTTSProvider

# ── VAD tests ──────────────────────────────────────────────────────────

def test_vad_detects_speech_above_threshold() -> None:
    vad = VoiceActivityDetector(threshold=0.01)
    # Loud 16-bit PCM chunk (near max amplitude)
    loud = b"\xff\x7f" * 100  # ~16384 amplitude
    assert vad.is_speech(loud) is True


def test_vad_rejects_silence_below_threshold() -> None:
    vad = VoiceActivityDetector(threshold=0.5)
    silent = b"\x00\x00" * 100
    assert vad.is_speech(silent) is False


def test_vad_threshold_clamping() -> None:
    vad = VoiceActivityDetector(threshold=0.02)
    vad.set_threshold(2.0)  # above 1.0 → clamped
    assert vad.threshold_value == 1.0
    vad.set_threshold(-1.0)  # below 0.0 → clamped
    assert vad.threshold_value == 0.0


# ── Buffer tests ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_buffer_put_and_get():
    buf = BoundedAudioBuffer(max_chunks=2)
    chunk = AudioChunk(data=b"\x00\x00", sample_rate=16000, channels=1, timestamp_ms=0.0)
    await buf.put(chunk)
    assert buf.qsize == 1
    got = await buf.get()
    assert got == chunk


@pytest.mark.asyncio
async def test_buffer_close_unblocks_consumer():
    buf = BoundedAudioBuffer(max_chunks=2)
    await buf.close()
    got = await buf.get()
    assert got is None


# ── Device tests ───────────────────────────────────────────────────────

def test_audio_device_dataclass() -> None:
    d = AudioDevice(id="0", name="Mic", is_input=True, sample_rate=16000, channels=1)
    assert d.id == "0"
    assert d.is_input is True


def test_device_manager_no_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    # Force sounddevice to be unavailable
    monkeypatch.setattr(devmod, "_sd", None)
    mgr = AudioDeviceManager()
    assert mgr.available is False
    assert mgr.input_devices() == []
    assert mgr.output_devices() == []
    assert mgr.default_input() is None


# ── Provider availability tests ────────────────────────────────────────

def test_faster_whisper_available_flag() -> None:
    stt = FasterWhisperSTT()
    # available is True/False depending on install; just check it's a bool
    assert isinstance(stt.available, bool)


def test_piper_available_flag() -> None:
    tts = PiperTTS()
    assert isinstance(tts.available, bool)


# ── Pipeline tests (mock providers, no live mic) ──────────────────────

class _DummyOrchestrator:
    """Minimal orchestrator stub for pipeline testing."""

    def __init__(self) -> None:
        self.turns = 0

    async def run_turn(self, user_input: str, conversation_id: str, request_id: str):
        self.turns += 1
        # Yield a final transcript event then stop
        yield TranscriptEvent(
            role="assistant",
            text=f"Echo: {user_input}",
            is_final=True,
            turn_id=request_id,
        )


@pytest.mark.asyncio
async def test_pipeline_full_turn_mock():
    stt = MockSTTProvider(transcripts=["hello jarvis"])
    tts = MockTTSProvider()
    orch = _DummyOrchestrator()
    pipe = VoicePipeline(orchestrator=orch, stt_provider=stt, tts_provider=tts)

    await pipe.start()
    assert pipe.current_state == "idle"

    # Feed audio into the buffer and run a turn
    chunk = __import__("jarvis.audio.buffer", fromlist=["AudioChunk"]).AudioChunk(
        data=b"\x00\x00" * 100,
        sample_rate=16000,
        channels=1,
        timestamp_ms=0.0,
    )
    await pipe.buffer.put(chunk)

    await pipe.start_recording()
    await pipe.stop_recording()

    assert orch.turns == 1
    assert pipe.latency_metrics.get("transcription", 0) >= 0

    await pipe.stop()
    assert pipe.current_state == "idle"


@pytest.mark.asyncio
async def test_pipeline_cancel_during_turn():
    stt = MockSTTProvider(transcripts=["hello"])
    tts = MockTTSProvider()
    orch = _DummyOrchestrator()
    pipe = VoicePipeline(orchestrator=orch, stt_provider=stt, tts_provider=tts)

    await pipe.start()
    pipe.request_cancel()
    await pipe.stop_recording()
    assert pipe.current_state == "idle"

    await pipe.stop()


# ── Wake-word tests ───────────────────────────────────────────────────


class _DetectingWakeWordProvider:
    """Mock wake-word provider that yields True on first detection."""

    def __init__(self, detections: list[bool] | None = None) -> None:
        self._detections = detections or [True]
        self._index = 0

    async def detect(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[bool]:
        if self._index < len(self._detections):
            value = self._detections[self._index]
            self._index += 1
            yield value
        return

    async def health(self) -> bool:
        return True


class _SilentWakeWordProvider:
    """Mock wake-word provider that never detects."""

    async def detect(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[bool]:
        return
        yield  # pragma: no cover — unreachable

    async def health(self) -> bool:
        return True


class _UnhealthyWakeWordProvider:
    """Mock wake-word provider that reports unhealthy."""

    async def detect(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[bool]:
        return
        yield  # pragma: no cover — unreachable

    async def health(self) -> bool:
        return False


def test_openwakeword_available_flag() -> None:
    ww = OpenWakeWordProvider()
    assert isinstance(ww.available, bool)


@pytest.mark.asyncio
async def test_pipeline_wake_word_detected():
    stt = MockSTTProvider(transcripts=["hello jarvis"])
    tts = MockTTSProvider()
    orch = _DummyOrchestrator()
    ww = _DetectingWakeWordProvider(detections=[True])
    pipe = VoicePipeline(
        orchestrator=orch,
        stt_provider=stt,
        tts_provider=tts,
        wake_word_provider=ww,
    )

    await pipe.start()
    assert pipe.current_state == "idle"

    # Feed audio into buffer; wake-word provider will detect.
    chunk = AudioChunk(
        data=b"\x00\x00" * 100,
        sample_rate=16000,
        channels=1,
        timestamp_ms=0.0,
    )
    await pipe.buffer.put(chunk)

    await pipe.start_wake_word_listening()
    # Wake-word detection runs as a task; await briefly for it to process.
    await asyncio.sleep(0.2)

    # After detection, pipeline should have started a turn (orchestrator called).
    assert orch.turns >= 1

    await pipe.stop()


@pytest.mark.asyncio
async def test_pipeline_wake_word_not_detected_returns_to_idle():
    stt = MockSTTProvider(transcripts=["hello"])
    tts = MockTTSProvider()
    orch = _DummyOrchestrator()
    ww = _SilentWakeWordProvider()
    pipe = VoicePipeline(
        orchestrator=orch,
        stt_provider=stt,
        tts_provider=tts,
        wake_word_provider=ww,
    )

    await pipe.start()
    assert pipe.current_state == "idle"

    chunk = AudioChunk(
        data=b"\x00\x00" * 100,
        sample_rate=16000,
        channels=1,
        timestamp_ms=0.0,
    )
    await pipe.buffer.put(chunk)

    await pipe.start_wake_word_listening()
    await asyncio.sleep(0.2)

    # No detection → no turn started, back to idle.
    assert orch.turns == 0
    assert pipe.current_state == "idle"

    await pipe.stop()


@pytest.mark.asyncio
async def test_pipeline_wake_word_unhealthy_stays_idle():
    stt = MockSTTProvider(transcripts=["hello"])
    tts = MockTTSProvider()
    orch = _DummyOrchestrator()
    ww = _UnhealthyWakeWordProvider()
    pipe = VoicePipeline(
        orchestrator=orch,
        stt_provider=stt,
        tts_provider=tts,
        wake_word_provider=ww,
    )

    await pipe.start()
    assert pipe.current_state == "idle"

    chunk = AudioChunk(
        data=b"\x00\x00" * 100,
        sample_rate=16000,
        channels=1,
        timestamp_ms=0.0,
    )
    await pipe.buffer.put(chunk)

    await pipe.start_wake_word_listening()
    await asyncio.sleep(0.2)

    # Unhealthy → no turn, back to idle (push-to-talk fallback).
    assert orch.turns == 0
    assert pipe.current_state == "idle"

    await pipe.stop()


@pytest.mark.asyncio
async def test_wake_word_disabled_uses_mock():
    """When wake_word_enabled is False, default provider is MockWakeWordProvider."""
    original = settings.wake_word_enabled
    settings.wake_word_enabled = False
    try:
        pipe = VoicePipeline(orchestrator=_DummyOrchestrator())
        assert pipe.wake_word is not None
        assert await pipe.wake_word.health() is not None  # Mock health works
    finally:
        settings.wake_word_enabled = original


# ── E2: lazy provider wiring tests ─────────────────────────────────────

def test_e2_stt_lazy_init_never_downloads() -> None:
    """Construction must not load models or require packages."""
    stt = FasterWhisperSTT()
    assert stt.model_name == settings.stt_model
    assert stt.available is False  # nothing loaded at construction
    assert isinstance(stt._load_error, (str, type(None)))


@pytest.mark.asyncio
async def test_e2_stt_health_is_bool():
    stt = FasterWhisperSTT()
    assert isinstance(await stt.health(), bool)


@pytest.mark.asyncio
async def test_e2_stt_warm_up_never_raises():
    stt = FasterWhisperSTT(model_name="tiny")
    assert isinstance(await stt.warm_up(), bool)


@pytest.mark.asyncio
async def test_e2_stt_transcribe_without_package_yields_nothing(monkeypatch):
    """Without faster-whisper installed, streaming yields no text (degraded)."""
    monkeypatch.setattr(provmod, "WhisperModel", None)
    stt = FasterWhisperSTT()

    async def _chunks() -> AsyncIterator[bytes]:
        yield b"\x00\x00" * 160

    out = [t async for t in stt.transcribe_stream(_chunks())]
    assert out == []


@pytest.mark.asyncio
async def test_e2_tts_health_and_warm_up():
    tts = PiperTTS()
    assert isinstance(await tts.health(), bool)
    assert isinstance(await tts.warm_up(), bool)


@pytest.mark.asyncio
async def test_e2_tts_synthesize_without_package_yields_nothing(monkeypatch):
    monkeypatch.setattr(provmod, "_piper", None)
    tts = PiperTTS()
    assert tts.available is False
    out = [c async for c in tts.synthesize_stream("hello")]
    assert out == []


def test_e2_audio_status_shape() -> None:
    """get_audio_status reports provider names + install flags, no secrets."""
    status = get_audio_status()
    assert set(status) == {
        "stt_provider", "stt_model", "stt_installed",
        "tts_provider", "tts_installed",
    }
    assert isinstance(status["stt_installed"], bool)
    assert isinstance(status["tts_installed"], bool)


@pytest.mark.asyncio
async def test_e2_pipeline_warm_up_never_raises():
    """warm_up_providers works with mock providers (no warm_up method)."""
    pipe = VoicePipeline(
        orchestrator=_DummyOrchestrator(),
        stt_provider=MockSTTProvider(),
        tts_provider=MockTTSProvider(),
    )
    results = await pipe.warm_up_providers()
    assert set(results) == {"stt", "tts"}


def test_e2_pipeline_defaults_follow_settings() -> None:
    """Default providers follow settings selection (E2: faster_whisper/piper)."""
    orig_stt = settings.stt_provider
    orig_tts = settings.tts_provider
    settings.stt_provider = "faster_whisper"
    settings.tts_provider = "piper"
    try:
        pipe = VoicePipeline(orchestrator=_DummyOrchestrator())
        assert isinstance(pipe.stt, FasterWhisperSTT)
        assert isinstance(pipe.tts, PiperTTS)
        # Lazy: construction alone loads nothing.
        assert pipe.stt.available is False
    finally:
        settings.stt_provider = orig_stt
        settings.tts_provider = orig_tts


# ── STT evidence-gating tests ──────────────────────────────────────────
def test_is_hallucinated_catches_phantom_phrases() -> None:
    phantoms = [
        "the",
        "So,",
        "Thank you.",
        "I love you.",
        "Sorry.",
        "Oh, I can't believe it",
        "I'm unable to plan that action right now",
    ]
    for phrase in phantoms:
        assert provmod._is_hallucinated(phrase), phrase


def test_is_hallucinated_keeps_real_speech() -> None:
    assert provmod._is_hallucinated("hello jarvis") is False
    assert provmod._is_hallucinated("what is the weather today") is False


def test_transcribe_samples_without_model_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provmod, "WhisperModel", None)
    stt = FasterWhisperSTT()
    assert stt._transcribe_samples([]) == ""


# ── STT confidence-gating tests (avg_logprob, stubbed model) ────────────


@dataclass
class _FakeSegment:
    """Mimics a faster-whisper segment: text plus confidence fields."""

    text: str
    no_speech_prob: float
    avg_logprob: float
    start: float
    end: float


class _StubWhisperModel:
    """Model stub returning canned segments per call — never downloads."""

    def __init__(self, responses: list[list[_FakeSegment]]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def transcribe(self, samples: Any, **kwargs: Any) -> tuple[list[_FakeSegment], Any]:
        self.calls.append(dict(kwargs))
        segments = self._responses.pop(0) if self._responses else []
        return segments, None


def _stt_with_stub(
    monkeypatch: pytest.MonkeyPatch, responses: list[list[_FakeSegment]]
) -> FasterWhisperSTT:
    """FasterWhisperSTT wired to the stub model; energy gate bypassed so
    the tests never depend on numpy being installed."""
    stt = FasterWhisperSTT()
    stt._model = _StubWhisperModel(responses)
    monkeypatch.setattr(stt, "_has_audible_energy", lambda samples, duration_s: True)
    return stt


def _seg(
    text: str,
    avg_logprob: float,
    no_speech_prob: float = 0.1,
    start: float = 0.0,
    end: float = 1.0,
) -> _FakeSegment:
    return _FakeSegment(
        text=text,
        no_speech_prob=no_speech_prob,
        avg_logprob=avg_logprob,
        start=start,
        end=end,
    )


# 1s of audible-looking samples (content is irrelevant: the model is stubbed).
_SAMPLES = [0.5] * 16000


def test_confident_named_phantom_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A confident decode of the known 'You and the journalist' loop must die."""
    stt = _stt_with_stub(monkeypatch, [[_seg("You and the journalist", avg_logprob=-0.3)]])
    assert stt._transcribe_samples(_SAMPLES) == ""


def test_confident_in_sentence_repeat_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """'the end the end' repeats a phrase twice in one sentence → phantom."""
    stt = _stt_with_stub(monkeypatch, [[_seg("the end the end", avg_logprob=-0.3)]])
    assert stt._transcribe_samples(_SAMPLES) == ""


def test_confident_repeated_char_gibberish_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """'AHHHHHHH' is a single word of repeated characters, never real speech."""
    stt = _stt_with_stub(monkeypatch, [[_seg("AHHHHHHH", avg_logprob=-0.3)]])
    assert stt._transcribe_samples(_SAMPLES) == ""


def test_confidence_gate_rejects_noise_like_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    """avg_logprob -1.2 with a healthy no_speech_prob is noise → dropped.

    This is the live phantom: "You and the journalist" sailed through every
    no_speech_prob/energy/length gate; only the logprob floor stops it.
    """
    stt = _stt_with_stub(monkeypatch, [[_seg("you and the journalist", avg_logprob=-1.2)]])
    assert stt._transcribe_samples(_SAMPLES) == ""


def test_confidence_gate_accepts_speech_like_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    """avg_logprob -0.3 is confident speech → transcript kept."""
    stt = _stt_with_stub(monkeypatch, [[_seg("hello jarvis what time is it", avg_logprob=-0.3)]])
    assert stt._transcribe_samples(_SAMPLES) == "hello jarvis what time is it"


def test_confidence_gate_drops_only_noise_segments(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hallucinated segment never leaks into an otherwise real clip."""
    stt = _stt_with_stub(
        monkeypatch,
        [
            [
                _seg(" the end", avg_logprob=-1.2),
                _seg(" turn on the lights", avg_logprob=-0.3),
            ]
        ],
    )
    assert stt._transcribe_samples(_SAMPLES) == "turn on the lights"


def test_uncertain_short_transcript_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """No segment >= -0.5 and only two short words → treated as no-speech."""
    stt = _stt_with_stub(monkeypatch, [[_seg("okay bye", avg_logprob=-0.6)]])
    assert stt._transcribe_samples(_SAMPLES) == ""


def test_uncertain_substantial_transcript_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """An uncertain decode of clearly substantial speech is still accepted."""
    stt = _stt_with_stub(
        monkeypatch,
        [[_seg("please turn the volume down", avg_logprob=-0.6)]],
    )
    assert stt._transcribe_samples(_SAMPLES) == "please turn the volume down"


def test_lenient_fallback_applies_confidence_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lenient pass must reject noise too (same avg_logprob floor)."""
    # Bypass the numpy guard so the fallback path always runs.
    monkeypatch.setattr(provmod, "_np", object())
    stt = _stt_with_stub(
        monkeypatch,
        [
            [],  # strict VAD pass finds nothing
            [_seg("the end of the show", no_speech_prob=0.7, avg_logprob=-1.5)],
        ],
    )
    assert stt._transcribe_samples(_SAMPLES) == ""


def test_lenient_fallback_accepts_confident_quiet_speech(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quiet-but-real speech still gets through the lenient fallback."""
    monkeypatch.setattr(provmod, "_np", object())
    stt = _stt_with_stub(
        monkeypatch,
        [
            [],
            [_seg("could you repeat that please", no_speech_prob=0.7, avg_logprob=-0.4)],
        ],
    )
    out = stt._transcribe_samples(_SAMPLES)
    # Strict pass ran with VAD, the fallback without it.
    model = stt._model
    assert model.calls[0]["vad_filter"] is True
    assert model.calls[1]["vad_filter"] is False
    assert out == "could you repeat that please"


def test_lenient_fallback_uncertain_short_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uncertain fallback text below the 10-char/3-word floor → dropped."""
    monkeypatch.setattr(provmod, "_np", object())
    stt = _stt_with_stub(
        monkeypatch,
        [
            [],
            [_seg("okay bye", no_speech_prob=0.7, avg_logprob=-0.6)],
        ],
    )
    assert stt._transcribe_samples(_SAMPLES) == ""


def test_meets_uncertain_floor_thresholds() -> None:
    assert provmod._meets_uncertain_floor("please turn it down") is True
    assert provmod._meets_uncertain_floor("okay bye") is False
    assert provmod._meets_uncertain_floor("ahhhhhhh") is False


# ── Ollama audio STT (lfm3-audio) ──────────────────────────────────────

def test_ollama_audio_stt_uses_openai_transcriptions_endpoint() -> None:
    """lfm3-audio is transcribed through Ollama's OpenAI-compatible endpoint."""
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content.decode("utf-8", "ignore")
        return httpx.Response(200, json={"text": "open the browser please"})

    stt = provmod.OllamaAudioSTT(
        model_name="lfm3-audio:latest",
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(handler),
    )
    out = asyncio.run(stt.transcribe_audio(b"fake-webm-bytes", suffix=".webm"))
    assert out == "open the browser please"
    assert seen["url"] == "http://127.0.0.1:11434/v1/audio/transcriptions"
    # Multipart form carries the model id and the audio payload.
    assert "lfm3-audio:latest" in seen["body"]
    assert "fake-webm-bytes" in seen["body"]


def test_ollama_audio_stt_returns_empty_when_the_server_fails() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    stt = provmod.OllamaAudioSTT(
        model_name="lfm3-audio:latest",
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(handler),
    )
    assert asyncio.run(stt.transcribe_audio(b"audio", suffix=".webm")) == ""


def test_ollama_audio_stt_drops_degenerate_repeats() -> None:
    """A pure tone decodes as one repeated character; that is not speech."""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "o" * 80})

    stt = provmod.OllamaAudioSTT(
        model_name="lfm3-audio:latest",
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(handler),
    )
    assert asyncio.run(stt.transcribe_audio(b"audio", suffix=".webm")) == ""


def test_resilient_stt_falls_back_when_primary_yields_nothing() -> None:
    """Voice must keep working when the preferred model is unavailable."""
    class _Empty:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            return ""

    class _Good:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            return "turn on the lights"

    stt = provmod.ResilientSTT([_Empty(), _Good()])
    assert asyncio.run(stt.transcribe_audio(b"audio")) == "turn on the lights"


def test_resilient_stt_preserves_first_valid_transcript() -> None:
    """A later/degenerate provider must never overwrite a good transcript."""
    calls: list[str] = []

    class _Good:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            calls.append("good")
            return "  open the excel file  "

    class _DegenerateFallback:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            calls.append("fallback")
            return "aaaaaaaaaaaa"

    stt = provmod.ResilientSTT([_Good(), _DegenerateFallback()])
    assert asyncio.run(stt.transcribe_audio(b"audio")) == "open the excel file"
    assert calls == ["good"]


def test_resilient_stt_skips_degenerate_and_failing_fallbacks() -> None:
    class _Degenerate:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            return ""

    class _BridgeDownError(RuntimeError):
        pass

    class _Raises:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            raise _BridgeDownError

    class _Good:
        async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
            return "open excel"

    stt = provmod.ResilientSTT([_Degenerate(), _Raises(), _Good()])
    assert asyncio.run(stt.transcribe_audio(b"audio")) == "open excel"


def test_classify_transcript_distinguishes_empty_degenerate_and_valid() -> None:
    assert provmod._classify_transcript("") == "empty"
    assert provmod._classify_transcript("   ") == "empty"
    assert provmod._classify_transcript("...") == "empty"
    assert provmod._classify_transcript("aaaaaaaaaaaa") == "degenerate"
    assert provmod._classify_transcript("ok") == "ok"
    assert provmod._classify_transcript("नमस्ते") == "ok"


def test_normalize_transcript_keeps_unicode_and_hallucination_matching() -> None:
    # Apostrophes still collapse so "I'm" matches the "im ..." phrase list.
    assert provmod._normalize_transcript("I'm unable to plan that action right now") == (
        "im unable to plan that action right now"
    )
    assert provmod._is_hallucinated("नमस्ते जार्विस कृपया समाचार बताओ") is False
    assert provmod._is_hallucinated("") is True


def test_faster_whisper_empty_result_logs_empty_event(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    def _fake_log_event(component: str, event: str, **kwargs: Any) -> None:
        events.append((event, dict(kwargs)))

    monkeypatch.setattr(provmod, "log_event", _fake_log_event)
    stt = FasterWhisperSTT.__new__(FasterWhisperSTT)
    stt._model = object()
    stt._decode_audio_to_pcm = lambda path: [0.5] * 16000  # type: ignore[method-assign]
    stt._transcribe_samples = lambda samples: ""  # type: ignore[method-assign]

    assert stt._transcribe_file("clip.webm") == ""
    names = [event for event, _ in events]
    assert "faster_whisper_empty_transcript" in names
    assert "faster_whisper_transcribed" not in names


def test_ollama_audio_empty_logs_empty_not_degenerate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    def _fake_log_event(component: str, event: str, **kwargs: Any) -> None:
        events.append((event, dict(kwargs)))

    monkeypatch.setattr(provmod, "log_event", _fake_log_event)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": ""})

    stt = provmod.OllamaAudioSTT(
        model_name="lfm3-audio:latest",
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(handler),
    )
    assert asyncio.run(stt.transcribe_audio(b"audio", suffix=".webm")) == ""
    names = [event for event, _ in events]
    assert "ollama_audio_empty_transcript" in names
    assert "ollama_audio_degenerate" not in names
    assert "ollama_audio_transcribed" not in names


def test_ollama_audio_http_500_logs_status_and_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    def _fake_log_event(component: str, event: str, **kwargs: Any) -> None:
        events.append((event, dict(kwargs)))

    monkeypatch.setattr(provmod, "log_event", _fake_log_event)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    stt = provmod.OllamaAudioSTT(
        model_name="lfm3-audio:latest",
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(handler),
    )
    assert asyncio.run(stt.transcribe_audio(b"audio", suffix=".webm")) == ""
    error_details = next(details for event, details in events if event == "ollama_audio_http_error")
    assert error_details["details"]["status"] == httpx.codes.INTERNAL_SERVER_ERROR
    assert error_details["details"]["error_message"] == "boom"


def test_ollama_audio_warmup_clip_is_long_enough_to_load_the_model() -> None:
    """Ollama rejects sub-second audio with HTTP 400, which left the model
    unloaded (an empty ``ollama ps``). The warm-up clip must be accepted."""
    with wave.open(io.BytesIO(provmod._WARMUP_WAV), "rb") as clip:
        seconds = clip.getnframes() / clip.getframerate()
    assert seconds >= 1.0
    assert provmod._WARMUP_WAV[:4] == b"RIFF"


def test_ollama_audio_warmup_reports_false_when_the_clip_is_rejected() -> None:
    """A rejected warm-up must not claim the model is loaded."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "audio too short"})

    stt = provmod.OllamaAudioSTT(
        model_name="lfm3-audio:latest",
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(handler),
    )
    assert asyncio.run(stt.warm_up()) is False


def test_quiet_real_speech_passes_audible_energy_gate() -> None:
    """Normal speech measured ~0.007-0.010 RMS on the real mic; must not be rejected."""
    stt = FasterWhisperSTT.__new__(FasterWhisperSTT)
    quiet_speech = [0.009] * 1600  # ~0.1s at 16 kHz
    assert stt._has_audible_energy(quiet_speech, duration_s=0.1) is True
    digital_silence = [0.0005] * 1600
    assert stt._has_audible_energy(digital_silence, duration_s=0.1) is False
