"""STT / TTS provider implementations (Agent.md §7).

Real providers (faster-whisper for STT, Piper for TTS) are implemented
behind try/import guards so the sidecar stays operational when they are
not installed (degraded mode). Tests use the deterministic Mock* providers
from `jarvis.providers.base` which require no microphone or model.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import re
import tempfile
import threading
import time
import unicodedata
import wave
from array import array
from collections.abc import AsyncIterator
from typing import Any

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover — numpy optional
    _np = None  # type: ignore[assignment]

try:
    from faster_whisper import WhisperModel  # type: ignore[import-not-found, import-untyped]
except ImportError:  # pragma: no cover — faster-whisper optional
    WhisperModel = None  # type: ignore[assignment, misc]

try:
    import av as _av  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover — av optional (pulled by faster-whisper)
    _av = None  # type: ignore[assignment]

try:
    import piper as _piper  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover — piper optional
    _piper = None  # type: ignore[assignment]

import httpx

from jarvis.config import settings
from jarvis.telemetry.logger import log_event

# Whisper segments whose no-speech probability is at least this high are
# treated as silence/noise and dropped from the transcript.
_NO_SPEECH_THRESHOLD = 0.5
# Lenient fallback: looser no-speech cut and the shortest clip worth retrying.
_LENIENT_NO_SPEECH_THRESHOLD = 0.85
_MIN_FALLBACK_SECONDS = 0.8
# Clips below these energy/length floors are silence, not speech: Whisper
# invents phrases such as "Thank you." on them.
_MIN_CLIP_SECONDS = 0.5
# Real mics (echo-cancelled, noise-suppressed) measure ~0.007-0.010 RMS for
# normal quiet speech. A 0.012 floor rejected every such clip as silence.
# Keep it just above the digital-silence floor; confidence gating below is the
# primary defence against Whisper hallucinations on near-silent audio.
_SILENCE_RMS = 0.004
# Short clips whose whole transcript is boilerplate are hallucinations.
_SHORT_CLIP_SECONDS = 2.5
# Minimum total voiced (VAD) duration to accept a transcript as speech.
_MIN_SPEECH_SECONDS = 0.4
# Minimum transcript length (chars) before a clip can count as speech.
_MIN_TRANSCRIPT_CHARS = 6
# Segments decoded with an average log-probability at least this high are
# real speech; noise and hallucinations decode far below it (real speech is
# typically > -0.5, hallucinations often < -1.0). Primary confidence signal.
_MIN_SEGMENT_LOGPROB = -0.8
# A segment this confident marks the whole clip as trusted speech.
_CONFIDENT_LOGPROB = -0.5
# Without a confident segment, a transcript must be this substantial
# (chars AND words) before we accept it as speech.
_UNCERTAIN_MIN_CHARS = 10
_UNCERTAIN_MIN_WORDS = 3
# Minimum number of words (or chars) for a transcript to be considered real speech.
_MIN_TRANSCRIPT_WORDS = 2
# A phrase/sentence repeated at least this often is boilerplate, not speech.
_REPEAT_MIN_SENTENCES = 2
# A single word of repeated characters ("AHHHHHHH") is never speech.
_GIBBERISH_MIN_CHARS = 3
_GIBBERISH_MAX_DISTINCT_CHARS = 2
# Phrase-repeat window (2..6 words) inside a single sentence.
_REPEAT_PHRASE_MAX_WORDS = 6
# HTTP status the Ollama audio endpoints must return to count as success.
_HTTP_OK = 200
# Ollama rejects audio it cannot process (typically sub-second clips).
_HTTP_BAD_REQUEST = 400
# 5xx responses from the local OpenWhispr bridge can be transient.
_HTTP_SERVER_ERROR = 500
_HTTP_SERVER_ERROR_LIMIT = 600

# Latency bounds for local STT/TTS. A live voice turn must never stall on a
# hung provider: larger configured timeouts are capped, smaller ones are
# honored. Warm-up runs off the request path and may wait longer for a cold
# model load; live requests fail fast and fall through to the next provider.
_OPENWHISPR_TIMEOUT_CAP_S = 8.0
_OLLAMA_AUDIO_TIMEOUT_CAP_S = 10.0
_WARMUP_TIMEOUT_CAP_S = 45.0
_PROVIDER_COOLDOWN_S = 8.0
_CONNECT_TIMEOUT_S = 2.0
_MIN_REQUEST_TIMEOUT_S = 0.05
_MIN_RETRY_BUDGET_S = 0.5
_STT_PROVIDER_TIMEOUT_S = 12.0
_STT_TOTAL_BUDGET_S = 20.0


def _bounded_timeout_s(configured: float, cap: float) -> float:
    """Clamp a configured timeout to the latency cap (floor for tiny tests)."""
    try:
        value = float(configured)
    except (TypeError, ValueError):
        value = cap
    if value <= 0:
        value = cap
    return max(_MIN_REQUEST_TIMEOUT_S, min(value, cap))


def _http_timeout(seconds: float) -> httpx.Timeout:
    """HTTP timeout with a short connect bound so dead loopback ports fail fast."""
    return httpx.Timeout(seconds, connect=min(seconds, _CONNECT_TIMEOUT_S))


# Boilerplate Whisper invents on silence/noise. Rejected on the lenient
# fallback pass and on short clips, where real speech cannot be that terse.
_HALLUCINATION_PHRASES = frozenset(
    {
        "thank you",
        "thanks for watching",
        "thank you for watching",
        "ill see you in the next video",
        "see you in the next video",
        "thats what im talking about",
        "where did the big house go",
        "please subscribe",
        "like and subscribe",
        "subtitles by",
        "bye",
        "okay",
        "you",
        "the",
        "so",
        "i love you",
        "sorry",
        "oh",
        "hmm",
        "um",
        "uh",
        "yeah",
        "yes",
        "no",
        "thanks",
        "a",
        "i",
        "it",
        "oh my god",
        "im unable to plan that action right now",
        "oh i cant believe it",
        "i cant believe it",
        "the end",
        "ill see you next time",
        "see you next time",
        "internet for me",
        "goodbye",
        "welcome",
        "hello",
        "hi",
        "hey",
        "you and the journalist",
    }
)


def _normalize_transcript(text: str) -> str:
    """Casefold and strip punctuation while keeping Unicode letters/digits.

    Non-Latin transcripts (for example Hindi or CJK) must not normalize to an
    empty string, or they would be rejected as silence/hallucination.
    """
    folded = text.casefold()
    cleaned = "".join(
        ch
        for ch in folded
        if ch.isalnum() or ch.isspace() or unicodedata.category(ch).startswith("M")
    )
    return " ".join(cleaned.split())


def _is_hallucinated(text: str) -> bool:
    """True when text looks like Whisper boilerplate rather than speech."""
    norm = _normalize_transcript(text)
    if not norm or norm in _HALLUCINATION_PHRASES:
        return True
    if norm.startswith(("internet for me", "ill see you next time", "see you next time")):
        return True
    # Repeated identical sentence, e.g. "Thank you. Thank you."
    sentences = [s.strip() for s in re.split(r"[.!?]+", norm) if s.strip()]
    repeated = len(sentences) >= _REPEAT_MIN_SENTENCES and len(set(sentences)) == 1
    # Repeat of a phrase inside one sentence: "the end the end".
    words = norm.split()
    for n in range(2, min(_REPEAT_PHRASE_MAX_WORDS + 1, len(words) // 2 + 1)):
        if words[:n] == words[n : n * 2]:
            return True
    if (
        len(words) == 1
        and len(words[0]) > _GIBBERISH_MIN_CHARS
        and len(set(words[0])) <= _GIBBERISH_MAX_DISTINCT_CHARS
    ):
        return True
    # Length floor: require >=2 words OR >=6 chars before accepting.
    floor_fail = not (len(words) >= _MIN_TRANSCRIPT_WORDS or len(norm) >= _MIN_TRANSCRIPT_CHARS)
    return repeated or floor_fail


def _is_too_short(text: str) -> bool:
    """True when transcript fails the >=2 words OR >=6 chars floor."""
    norm = _normalize_transcript(text)
    words = norm.split()
    return not (len(words) >= _MIN_TRANSCRIPT_WORDS or len(norm) >= _MIN_TRANSCRIPT_CHARS)


def _meets_length_floor(text: str) -> bool:
    return not _is_too_short(text)


def _meets_uncertain_floor(text: str) -> bool:
    """True when a non-confident transcript is substantial enough to accept.

    When no segment decoded with avg_logprob >= _CONFIDENT_LOGPROB, short
    fluent output is far more likely a Whisper hallucination than real
    speech, so require both a minimum character count and word count.
    """
    norm = _normalize_transcript(text)
    return len(norm) >= _UNCERTAIN_MIN_CHARS and len(norm.split()) >= _UNCERTAIN_MIN_WORDS


def _transcript_ok(text: str) -> bool:
    return not _is_hallucinated(text)


class FasterWhisperSTT:
    """STT using faster-whisper (local Whisper via CTranslate2).

    Clean-room implementation. The model is loaded lazily — construction
    never imports heavy packages or downloads anything, so the sidecar
    starts fast and stays operational when faster-whisper is not
    installed (degraded mode). First transcription (or an explicit
    :meth:`warm_up`) triggers the one-time download + load.
    """

    def __init__(self, model_name: str | None = None) -> None:
        self.model_name = model_name or settings.stt_model
        self._model: Any = None
        self._load_error: str | None = None
        # Concurrent warm-up + live transcription must not load the model twice.
        self._load_lock = threading.Lock()

    def _ensure_loaded(self) -> bool:
        """Load the model on first use. Returns True when ready."""
        if self._model is not None:
            return True
        with self._load_lock:
            if self._model is not None:
                return True
            if WhisperModel is None:
                self._load_error = "faster-whisper not installed"
                return False
            try:
                self._model = WhisperModel(
                    self.model_name,
                    device="cpu",
                    compute_type="int8",
                )
            except Exception as exc:  # noqa: BLE001 — model load failure is non-fatal
                log_event(
                    "jarvis.audio.providers",
                    "faster_whisper_load_failed",
                    level="warning",
                    details={"error": str(exc)},
                )
                self._model = None
                self._load_error = str(exc)
                return False
            return True

    async def warm_up(self) -> bool:
        """Pre-load the model (one-time download) outside a live turn.

        Call once at startup/idle so the first real utterance pays ~1s
        instead of ~9s. Never raises.
        """
        return await asyncio.to_thread(self._ensure_loaded)

    @property
    def available(self) -> bool:
        """True once the model is loaded and ready to transcribe."""
        return self._model is not None

    async def health(self) -> bool:
        """True when the faster-whisper package is importable."""
        return WhisperModel is not None

    async def transcribe_stream(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
        """Transcribe streaming audio chunks into text.

        Buffers chunks into a list, then transcribes the accumulated
        utterance. Yields the final transcript.
        """
        buffer = [chunk async for chunk in audio_chunks]
        if not buffer:
            return
        audio = b"".join(buffer)
        text = await asyncio.to_thread(self._load_and_transcribe, audio)
        if text.strip():
            yield text

    async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:
        """Transcribe a complete audio blob (any format av can decode).

        Writes the blob to a temp file and lets faster-whisper/av decode
        it. Returns the transcript text (empty string on failure).
        """
        if not audio:
            return ""
        fd, path = tempfile.mkstemp(suffix=suffix)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(audio)
            return await asyncio.to_thread(self._load_and_transcribe_file, path)
        finally:
            _unlink_quietly(path)

    def _load_and_transcribe(self, audio: bytes) -> str:
        """Load the model if needed and transcribe raw PCM in one worker hop."""
        if not self._ensure_loaded():
            return ""
        return self._transcribe(audio)

    def _load_and_transcribe_file(self, path: str) -> str:
        """Load the model if needed and transcribe a file in one worker hop."""
        if not self._ensure_loaded():
            return ""
        return self._transcribe_file(path)

    def _transcribe_file(self, path: str) -> str:
        """Blocking transcription of an audio file path.

        Decodes the audio with PyAV into a 16 kHz mono float32 PCM array
        and feeds that to faster-whisper, avoiding faster-whisper's own
        av.open(..., metadata_errors=...) call which is incompatible with
        the installed PyAV version.
        """
        if self._model is None:
            return ""
        try:
            samples = self._decode_audio_to_pcm(path)
            if samples is None or len(samples) == 0:
                log_event(
                    "jarvis.audio.providers",
                    "faster_whisper_transcribe_failed",
                    level="warning",
                    details={"error": "no audio samples decoded", "path": path},
                )
                return ""
            duration_s = len(samples) / 16000.0
            text = self._transcribe_samples(samples)
            if text:
                log_event(
                    "jarvis.audio.providers",
                    "faster_whisper_transcribed",
                    level="info",
                    details={"chars": len(text), "duration_s": round(duration_s, 2)},
                )
            else:
                log_event(
                    "jarvis.audio.providers",
                    "faster_whisper_empty_transcript",
                    level="info",
                    details={"duration_s": round(duration_s, 2)},
                )
            return text  # noqa: TRY300
        except Exception as exc:  # noqa: BLE001 — transcription failure is non-fatal
            log_event(
                "jarvis.audio.providers",
                "faster_whisper_transcribe_failed",
                level="warning",
                details={"error": str(exc)},
            )
            return ""

    def _decode_audio_to_pcm(self, path: str) -> Any:
        """Decode an audio file to a 16 kHz mono float32 numpy array."""
        if _av is None or _np is None:
            return None
        try:
            container = _av.open(path)
            stream = container.streams.audio[0]
            resampler = _av.AudioResampler(format="fltp", layout="mono", rate=16000)
            chunks: list[Any] = []
            for frame in container.decode(stream):
                for resampled in resampler.resample(frame):
                    arr = resampled.to_ndarray()
                    if arr.ndim > 1:
                        arr = arr[0]
                    chunks.append(arr)
            container.close()
            if not chunks:
                return None
            return _np.concatenate(chunks).astype(_np.float32)
        except Exception as exc:  # noqa: BLE001
            log_event(
                "jarvis.audio.providers",
                "audio_decode_failed",
                level="warning",
                details={"error": str(exc)},
            )
            return None

    def _transcribe(self, audio: bytes) -> str:
        """Blocking transcription of raw 16-bit PCM audio."""
        if self._model is None or _np is None:
            return ""
        samples = _np.frombuffer(audio, dtype=_np.int16).astype(_np.float32) / 32768.0
        return self._transcribe_samples(samples)

    def _transcribe_samples(self, samples: Any) -> str:  # noqa: PLR0911
        """Transcribe PCM samples: strict VAD pass, then a lenient fallback.

        The strict pass removes silence (and with it most Whisper
        hallucinations) and drops segments whose decoding confidence
        (avg_logprob) marks them as noise. If it yields nothing on an
        audible clip, retry without VAD so quiet speech is not lost, and
        reject boilerplate phrases Whisper invents on silence.
        """
        if self._model is None:
            return ""
        duration_s = len(samples) / 16000.0
        if duration_s < _MIN_CLIP_SECONDS or not self._has_audible_energy(samples, duration_s):
            return ""
        text, voiced_s, confident = self._strict_transcript(samples)
        if text:
            if voiced_s < _MIN_SPEECH_SECONDS:
                return ""
            if _is_hallucinated(text):
                return ""
            # Uncertain clip (no segment decoded with avg_logprob >=
            # _CONFIDENT_LOGPROB): short fluent text is usually
            # hallucinated, so require a substantial transcript or treat
            # the clip as no-speech.
            if not confident and not _meets_uncertain_floor(text):
                return ""
            return text
        if _np is None or duration_s < _MIN_FALLBACK_SECONDS:
            return ""
        return self._lenient_transcript(samples)

    def _strict_transcript(self, samples: Any) -> tuple[str, float, bool]:
        segments, _ = self._model.transcribe(
            samples,
            language=settings.stt_language,
            vad_filter=True,
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
            log_prob_threshold=-1.0,
            temperature=0.0,
        )
        # Confidence gating: keep segments Whisper decoded with reasonable
        # certainty. avg_logprob is the primary signal — noise and
        # hallucinations decode with very low log-probs even when
        # no_speech_prob alone looks acceptable.
        kept = [
            seg
            for seg in segments
            if seg.no_speech_prob < _NO_SPEECH_THRESHOLD
            and float(seg.avg_logprob) >= _MIN_SEGMENT_LOGPROB
        ]
        text = "".join(seg.text for seg in kept).strip()
        voiced_s = sum(max(0.0, float(seg.end) - float(seg.start)) for seg in kept)
        # Clip confidence: at least one segment decoded confidently.
        confident = any(float(seg.avg_logprob) >= _CONFIDENT_LOGPROB for seg in kept)
        return text, voiced_s, confident

    def _lenient_transcript(self, samples: Any) -> str:
        segments, _ = self._model.transcribe(
            samples,
            language=settings.stt_language,
            vad_filter=False,
            condition_on_previous_text=False,
            no_speech_threshold=0.85,
            log_prob_threshold=-2.0,
            temperature=0.0,
        )
        # Same confidence gating as the strict pass: quiet-but-real speech
        # must still decode confidently; hallucinated noise must not.
        kept = [
            seg
            for seg in segments
            if seg.no_speech_prob < _LENIENT_NO_SPEECH_THRESHOLD
            and float(seg.avg_logprob) >= _MIN_SEGMENT_LOGPROB
        ]
        fallback = "".join(seg.text for seg in kept).strip()
        voiced_s = sum(max(0.0, float(seg.end) - float(seg.start)) for seg in kept)
        if not fallback or voiced_s < _MIN_SPEECH_SECONDS:
            return ""
        if len(_normalize_transcript(fallback)) < _MIN_TRANSCRIPT_CHARS:
            return ""
        if _is_hallucinated(fallback):
            return ""
        # Without a confidently decoded segment the transcript must be
        # substantial, exactly like the strict pass.
        confident = any(float(seg.avg_logprob) >= _CONFIDENT_LOGPROB for seg in kept)
        if not confident and not _meets_uncertain_floor(fallback):
            return ""
        log_event(
            "jarvis.audio.providers",
            "faster_whisper_lenient_fallback",
            level="info",
            details={"chars": len(fallback)},
        )
        return fallback

    def _has_audible_energy(self, samples: Any, duration_s: float) -> bool:
        """False (and logged) when the clip is silence: Whisper hallucinates there."""
        rms = _rms(samples)
        if rms is None:
            return True
        if rms >= _SILENCE_RMS:
            return True
        log_event(
            "jarvis.audio.providers",
            "faster_whisper_silence_rejected",
            level="info",
            details={"duration_s": round(duration_s, 2), "rms": round(rms, 5)},
        )
        return False


def _rms(samples: Any) -> float | None:
    """Root-mean-square level of a sample sequence, or None when empty."""
    if _np is not None:
        return float(_np.sqrt(_np.mean(_np.square(samples))))
    count = len(samples)
    if count == 0:
        return None
    total = sum(float(sample) * float(sample) for sample in samples)
    return math.sqrt(total / count)


def _looks_degenerate(text: str) -> bool:
    """True for a non-empty single character repeated many times (a tone, not speech)."""
    norm = _normalize_transcript(text)
    if not norm:
        return False
    words = norm.split()
    return (
        len(words) == 1
        and len(words[0]) > _GIBBERISH_MIN_CHARS
        and len(set(words[0])) <= _GIBBERISH_MAX_DISTINCT_CHARS
    )


def _classify_transcript(text: str) -> str:
    """Classify provider output as ``empty``, ``degenerate`` or ``ok``.

    Empty output is kept distinct from repeated-character gibberish so logs
    and status handling no longer report a 0-char silence as degenerate.
    """
    if not _normalize_transcript(text):
        return "empty"
    if _looks_degenerate(text):
        return "degenerate"
    return "ok"


def _parse_error_body(body: str) -> tuple[str, str]:
    """Extract ``(error_code, error_message)`` from a provider error body."""
    snippet = " ".join(body.split()).strip()
    if not snippet:
        return "", ""
    try:
        payload = json.loads(snippet)
    except ValueError:
        return "", snippet[:200]
    if not isinstance(payload, dict):
        return "", snippet[:200]
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code") or error.get("type") or ""
        message = error.get("message") or ""
        return str(code)[:80], str(message)[:200]
    if isinstance(error, str):
        return "", error[:200]
    code = payload.get("code") or ""
    message = payload.get("message") or payload.get("detail") or ""
    return str(code)[:80], str(message)[:200]


class OllamaAudioSTT:
    """STT backed by an Ollama audio model (for example ``lfm3-audio``).

    Ollama serves models with the ``audio`` capability through an
    OpenAI-compatible ``/v1/audio/transcriptions`` endpoint. Running STT
    through the model server keeps a single local model process, uses the
    GPU, and therefore shows up in the OS task manager — faster-whisper runs
    on CPU by design and never appears there.
    """

    def __init__(
        self,
        model_name: str | None = None,
        base_url: str | None = None,
        timeout_s: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model_name = model_name or settings.ollama_audio_model
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")
        self.timeout_s = timeout_s or settings.ollama_audio_timeout_s
        self._cooldown_until = 0.0
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=_http_timeout(self._request_timeout_s()),
            transport=transport,
        )

    def _request_timeout_s(self) -> float:
        """Timeout for one live transcription request (bounded for latency)."""
        return _bounded_timeout_s(self.timeout_s, _OLLAMA_AUDIO_TIMEOUT_CAP_S)

    def _warmup_timeout_s(self) -> float:
        """Off-path warm-up may wait for a cold model load, still bounded."""
        return _bounded_timeout_s(self.timeout_s, _WARMUP_TIMEOUT_CAP_S)

    def _cooldown_active(self) -> bool:
        return self._cooldown_until > time.monotonic()

    def _mark_cooldown(self) -> None:
        self._cooldown_until = time.monotonic() + _PROVIDER_COOLDOWN_S

    def _clear_cooldown(self) -> None:
        self._cooldown_until = 0.0

    @property
    def available(self) -> bool:
        """Always true: availability is decided per request by the server."""
        return True

    async def health(self) -> bool:
        """True when the Ollama server answers and lists the audio model."""
        try:
            resp = await self._client.get("/api/tags", timeout=3.0)
            if resp.status_code != _HTTP_OK:
                return False
            payload = resp.json()
        except Exception:  # noqa: BLE001 — health must never raise
            return False
        names = {
            str(item.get("name", ""))
            for item in payload.get("models", [])
            if isinstance(item, dict)
        }
        return self.model_name in names

    async def warm_up(self) -> bool:
        """Load the model into memory so the first real utterance is fast.

        Returns True only when the server actually accepted a clip: anything
        shorter than ~1s is rejected with HTTP 400 and would leave the model
        unloaded (which is why an idle ``ollama ps`` looked empty).
        """
        started = time.monotonic()
        try:
            resp = await self._client.post(
                "/v1/audio/transcriptions",
                data={"model": self.model_name},
                files={"file": ("warmup.wav", _WARMUP_WAV, "audio/wav")},
                timeout=self._warmup_timeout_s(),
            )
        except Exception as exc:  # noqa: BLE001 — warm-up is best effort
            log_event(
                "jarvis.audio.providers",
                "ollama_audio_warmup_failed",
                level="warning",
                duration_ms=(time.monotonic() - started) * 1000.0,
                details={"error": str(exc)},
            )
            return False
        if resp.status_code == _HTTP_OK:
            self._clear_cooldown()
            log_event(
                "jarvis.audio.providers",
                "ollama_audio_warmed",
                level="info",
                duration_ms=(time.monotonic() - started) * 1000.0,
                details={"model": self.model_name},
            )
            return True
        log_event(
            "jarvis.audio.providers",
            "ollama_audio_warmup_failed",
            level="warning",
            duration_ms=(time.monotonic() - started) * 1000.0,
            details={"status": resp.status_code, "model": self.model_name},
        )
        return False

    async def transcribe_stream(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
        """Buffer streaming chunks and yield one transcript for the utterance."""
        buffer = [chunk async for chunk in audio_chunks]
        if not buffer:
            return
        text = await self.transcribe_audio(b"".join(buffer))
        if text.strip():
            yield text

    async def transcribe_audio(  # noqa: PLR0911
        self, audio: bytes, suffix: str = ".webm"
    ) -> str:
        """Transcribe a complete audio blob through Ollama.

        Returns an empty string on any failure so the caller can fall back
        to another provider instead of failing the whole turn.
        """
        if not audio:
            return ""
        if self._cooldown_active():
            log_event(
                "jarvis.audio.providers",
                "ollama_audio_cooldown_skip",
                level="info",
                details={"model": self.model_name},
            )
            return ""
        started = time.monotonic()
        mime = "audio/wav" if suffix == ".wav" else "application/octet-stream"
        try:
            resp = await self._client.post(
                "/v1/audio/transcriptions",
                data={"model": self.model_name},
                files={"file": (f"audio{suffix}", audio, mime)},
                timeout=self._request_timeout_s(),
            )
        except Exception as exc:  # noqa: BLE001 — provider failure is non-fatal
            self._mark_cooldown()
            log_event(
                "jarvis.audio.providers",
                "ollama_audio_request_failed",
                level="warning",
                duration_ms=(time.monotonic() - started) * 1000.0,
                details={"error": str(exc), "timeout_s": self._request_timeout_s()},
            )
            return ""
        duration_ms = (time.monotonic() - started) * 1000.0
        if resp.status_code != _HTTP_OK:
            # 400 means the server rejected the audio itself (e.g. a clip
            # shorter than ~1 s) — a normal condition, not a fault.
            if resp.status_code == _HTTP_BAD_REQUEST:
                log_event(
                    "jarvis.audio.providers",
                    "ollama_audio_clip_rejected",
                    level="info",
                    duration_ms=duration_ms,
                    details={"status": resp.status_code, "bytes": len(audio)},
                )
            else:
                # Server/model error: trip the breaker so repeat turns fail
                # over immediately instead of paying the timeout again.
                self._mark_cooldown()
                code, message = _parse_error_body(resp.text)
                details: dict[str, object] = {"status": resp.status_code}
                if code:
                    details["error_code"] = code
                if message:
                    details["error_message"] = message
                log_event(
                    "jarvis.audio.providers",
                    "ollama_audio_http_error",
                    level="warning",
                    duration_ms=duration_ms,
                    details=details,
                )
            return ""
        self._clear_cooldown()
        try:
            payload = resp.json()
        except Exception:  # noqa: BLE001 — malformed body is non-fatal
            log_event(
                "jarvis.audio.providers",
                "ollama_audio_invalid_response",
                level="warning",
                duration_ms=duration_ms,
                details={"model": self.model_name},
            )
            return ""
        text = payload.get("text") if isinstance(payload, dict) else None
        text = str(text or "").strip()
        reason = _classify_transcript(text)
        if reason == "empty":
            log_event(
                "jarvis.audio.providers",
                "ollama_audio_empty_transcript",
                level="info",
                duration_ms=duration_ms,
                details={"chars": len(text), "model": self.model_name},
            )
            return ""
        if reason == "degenerate":
            log_event(
                "jarvis.audio.providers",
                "ollama_audio_degenerate",
                level="info",
                duration_ms=duration_ms,
                details={"chars": len(text), "model": self.model_name},
            )
            return ""
        log_event(
            "jarvis.audio.providers",
            "ollama_audio_transcribed",
            level="info",
            duration_ms=duration_ms,
            details={"chars": len(text), "model": self.model_name},
        )
        return text


# The app's own ASR model: smallest download and the one the user enabled.
_OPENWHISPR_PREFERRED_MODEL = "openwhispr-ribbon-1"


def _unlink_quietly(path: str) -> None:
    """Remove a temporary clip; a leftover file must never fail a turn."""
    try:
        os.unlink(path)
    except OSError:
        pass


def _is_transient_status(status: int) -> bool:
    """True for an HTTP 5xx bridge error worth one immediate retry."""
    return _HTTP_SERVER_ERROR <= status < _HTTP_SERVER_ERROR_LIMIT


class OpenWhisprSTT:
    """STT backed by the OpenWhispr desktop app's local dictation models.

    OpenWhispr runs its own speech-to-text models (Ribbon 1, Whisper,
    Parakeet, ...) inside the app and exposes them over a loopback HTTP
    bridge on ``127.0.0.1`` guarded by a bearer token. Using that bridge
    means the transcription model is the app's — already downloaded,
    already warmed, and independent of JARVIS's own model downloads.

    The bridge transcribes a *file path* rather than an upload, so every
    clip is written to a temporary file first. The bridge port changes
    whenever the app restarts, so the credentials file is re-read when its
    mtime changes instead of being cached forever.
    """

    def __init__(
        self,
        model_name: str | None = None,
        bridge_path: str | None = None,
        timeout_s: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        configured = model_name if model_name is not None else settings.openwhispr_stt_model
        self.model_name = str(configured or "").strip()
        self.bridge_path = bridge_path or settings.openwhispr_bridge_path
        self.timeout_s = timeout_s or settings.openwhispr_stt_timeout_s
        self._transport = transport
        self._bridge: tuple[str, str] | None = None
        self._bridge_stamp: int | None = None
        self._cooldown_until = 0.0
        self._cooldown_stamp: int | None = None

    def _request_timeout_s(self) -> float:
        """Timeout for one live transcription request (bounded for latency)."""
        return _bounded_timeout_s(self.timeout_s, _OPENWHISPR_TIMEOUT_CAP_S)

    def _warmup_timeout_s(self) -> float:
        """Off-path warm-up may wait for the app to load a model, still bounded."""
        return _bounded_timeout_s(self.timeout_s, _WARMUP_TIMEOUT_CAP_S)

    def _mark_cooldown(self) -> None:
        self._cooldown_until = time.monotonic() + _PROVIDER_COOLDOWN_S
        self._cooldown_stamp = self._bridge_stamp

    def _clear_cooldown(self) -> None:
        self._cooldown_until = 0.0
        self._cooldown_stamp = None

    def _cooldown_active(self) -> bool:
        """True while the bridge is known-bad and its port/token is unchanged."""
        if self._cooldown_until <= 0:
            return False
        if time.monotonic() >= self._cooldown_until:
            self._clear_cooldown()
            return False
        bridge = self._load_bridge()
        if bridge is None or self._bridge_stamp != self._cooldown_stamp:
            # Bridge restarted/moved (new port or token): retry immediately.
            self._clear_cooldown()
            return False
        return True

    @property
    def available(self) -> bool:
        """Always true: availability is decided per request by the app."""
        return True

    def _load_bridge(self) -> tuple[str, str] | None:
        """Return ``(base_url, token)`` from the app's bridge file, or None.

        Cached on the file's mtime so a restart on a new port is picked up
        on the next call without re-reading the file on every clip.
        """
        path = os.path.expanduser(self.bridge_path)
        try:
            stamp = os.stat(path).st_mtime_ns
        except OSError:
            self._bridge = None
            self._bridge_stamp = None
            return None
        if self._bridge is not None and self._bridge_stamp == stamp:
            return self._bridge
        try:
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            port = int(payload["port"])
            token = str(payload["token"])
        except Exception:  # noqa: BLE001 — a malformed file is a missing bridge
            self._bridge = None
            self._bridge_stamp = None
            return None
        if port <= 0 or not token:
            self._bridge = None
            self._bridge_stamp = None
            return None
        self._bridge = (f"http://127.0.0.1:{port}", token)
        self._bridge_stamp = stamp
        return self._bridge

    def _client(self, base_url: str, timeout_s: float | None = None) -> httpx.AsyncClient:
        """A short-lived client, so a moved port never sticks in a pool."""
        seconds = self._request_timeout_s() if timeout_s is None else timeout_s
        return httpx.AsyncClient(
            base_url=base_url,
            timeout=_http_timeout(max(_MIN_REQUEST_TIMEOUT_S, seconds)),
            transport=self._transport,
        )

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _body(path: str, model: str) -> dict[str, str]:
        body = {"path": path, "model": model}
        if settings.stt_language:
            body["language"] = settings.stt_language
        return body

    async def _resolve_model(self, client: httpx.AsyncClient, headers: dict[str, str]) -> str:
        """Configured model, else the first downloaded one (Ribbon 1 first)."""
        if self.model_name:
            return self.model_name
        try:
            resp = await client.get("/v1/transcribe/models", headers=headers)
            payload = resp.json()
        except Exception:  # noqa: BLE001 — discovery failure means no model
            # Bridge unreachable/timed out: trip the breaker instead of
            # paying the same timeout on the next turn.
            self._mark_cooldown()
            return ""
        models = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return ""
        downloaded = [
            str(item.get("model", ""))
            for item in models
            if isinstance(item, dict) and item.get("downloaded") and item.get("model")
        ]
        if _OPENWHISPR_PREFERRED_MODEL in downloaded:
            self.model_name = _OPENWHISPR_PREFERRED_MODEL
        elif downloaded:
            self.model_name = downloaded[0]
        return self.model_name

    async def _run_bridge(self, path: str, timeout_s: float | None = None) -> tuple[int, str, str]:
        """POST one file path to the bridge.

        Returns ``(status, model, body)``; status ``0`` means the request
        never reached the app, which is not an HTTP failure.
        """
        bridge = self._load_bridge()
        if bridge is None:
            log_event(
                "jarvis.audio.providers",
                "openwhispr_bridge_missing",
                level="warning",
                details={"path": os.path.expanduser(self.bridge_path)},
            )
            return 0, "", ""
        base_url, token = bridge
        headers = self._headers(token)
        started = time.monotonic()
        request_timeout = self._request_timeout_s() if timeout_s is None else timeout_s
        try:
            # Bound the whole attempt (model discovery + transcribe), not just
            # one HTTP read, so a slow discovery call cannot double the wait.
            async with asyncio.timeout(max(_MIN_REQUEST_TIMEOUT_S, request_timeout)):
                async with self._client(base_url, request_timeout) as client:
                    model = await self._resolve_model(client, headers)
                    if not model:
                        log_event(
                            "jarvis.audio.providers",
                            "openwhispr_no_model",
                            level="warning",
                            duration_ms=(time.monotonic() - started) * 1000.0,
                            details={
                                "hint": "download a model in OpenWhispr → Settings → Speech to Text"
                            },
                        )
                        return 0, "", ""
                    resp = await client.post(
                        "/v1/transcribe",
                        json=self._body(path, model),
                        headers=headers,
                    )
        except Exception as exc:  # noqa: BLE001 — provider failure is non-fatal
            # Timeout/connection failure: trip the breaker so the next turn
            # fails over immediately instead of waiting on the same dead bridge.
            self._mark_cooldown()
            log_event(
                "jarvis.audio.providers",
                "openwhispr_request_failed",
                level="warning",
                duration_ms=(time.monotonic() - started) * 1000.0,
                details={"error": str(exc), "timeout_s": round(request_timeout, 2)},
            )
            return 0, "", ""
        return resp.status_code, model, resp.text

    async def health(self) -> bool:
        """True when the OpenWhispr bridge answers on its advertised port."""
        bridge = self._load_bridge()
        if bridge is None:
            return False
        base_url, token = bridge
        try:
            async with self._client(base_url, min(self._request_timeout_s(), 3.0)) as client:
                resp = await client.get(
                    "/v1/health",
                    headers=self._headers(token),
                    timeout=min(self._request_timeout_s(), 3.0),
                )
        except Exception:  # noqa: BLE001 — health must never raise
            return False
        if resp.status_code == _HTTP_OK:
            self._clear_cooldown()
            return True
        return False

    async def warm_up(self) -> bool:
        """Load the app's transcription model so the first real clip is fast."""
        handle, path = tempfile.mkstemp(prefix="jarvis-openwhispr-warmup-", suffix=".wav")
        try:
            with os.fdopen(handle, "wb") as sink:
                sink.write(_WARMUP_WAV)
            status, _, _ = await self._run_bridge(path, timeout_s=self._warmup_timeout_s())
        finally:
            _unlink_quietly(path)
        if status == _HTTP_OK:
            self._clear_cooldown()
        return status == _HTTP_OK

    async def transcribe_stream(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
        """Buffer streaming chunks and yield one transcript for the utterance."""
        buffer = [chunk async for chunk in audio_chunks]
        if not buffer:
            return
        text = await self.transcribe_audio(b"".join(buffer))
        if text.strip():
            yield text

    async def transcribe_audio(  # noqa: PLR0911, PLR0912, PLR0915
        self, audio: bytes, suffix: str = ".webm"
    ) -> str:
        """Transcribe a complete audio blob through the OpenWhispr bridge.

        Returns an empty string on any failure so the caller can fall back
        to another provider instead of failing the whole turn.
        """
        if not audio:
            return ""
        if self._cooldown_active():
            remaining_s = max(0.0, self._cooldown_until - time.monotonic())
            log_event(
                "jarvis.audio.providers",
                "openwhispr_cooldown_skip",
                level="info",
                details={"retry_after_s": round(remaining_s, 2)},
            )
            return ""
        handle, path = tempfile.mkstemp(prefix="jarvis-openwhispr-", suffix=suffix or ".webm")
        started = time.monotonic()
        deadline = started + self._request_timeout_s()
        try:
            with os.fdopen(handle, "wb") as sink:
                sink.write(audio)
            status, model, body = await self._run_bridge(
                path, timeout_s=max(_MIN_REQUEST_TIMEOUT_S, deadline - time.monotonic())
            )
            attempts = 1
            # The local bridge occasionally answers a transient 500
            # ("invalid_response") on a clip it can immediately handle. One
            # immediate loopback retry recovers that turn without backoff
            # latency; the retry shares the original time budget so a hung
            # second attempt cannot double the turn latency. Persistent 5xx
            # errors fall through to the next provider immediately.
            if _is_transient_status(status):
                remaining = deadline - time.monotonic()
                if remaining >= _MIN_RETRY_BUDGET_S:
                    attempts = 2
                    error_code, _ = _parse_error_body(body)
                    log_event(
                        "jarvis.audio.providers",
                        "openwhispr_retrying",
                        level="info",
                        details={
                            "status": status,
                            "error_code": error_code,
                            "attempt": attempts,
                        },
                    )
                    status, model, body = await self._run_bridge(path, timeout_s=remaining)
                else:
                    log_event(
                        "jarvis.audio.providers",
                        "openwhispr_retry_skipped",
                        level="info",
                        details={
                            "status": status,
                            "remaining_ms": round(max(0.0, remaining) * 1000.0),
                        },
                    )
        finally:
            _unlink_quietly(path)
        duration_ms = (time.monotonic() - started) * 1000.0
        if status == 0:
            # _run_bridge already logged the specific bridge/request failure.
            return ""
        if status != _HTTP_OK:
            # A 400 "not downloaded" means the cached choice is stale; drop it
            # so the next turn re-discovers whatever the app actually has.
            stale = status != 0 and "not downloaded" in body.lower()
            error_code, error_message = _parse_error_body(body)
            details: dict[str, object] = {"status": status, "attempts": attempts}
            if error_code:
                details["error_code"] = error_code
            if error_message:
                details["error_message"] = error_message
            if stale:
                log_event(
                    "jarvis.audio.providers",
                    "openwhispr_model_not_downloaded",
                    level="warning",
                    duration_ms=duration_ms,
                    details=details,
                )
                self.model_name = ""
            elif status == _HTTP_BAD_REQUEST:
                log_event(
                    "jarvis.audio.providers",
                    "openwhispr_clip_rejected",
                    level="info",
                    duration_ms=duration_ms,
                    details=details,
                )
            else:
                if _is_transient_status(status):
                    # Bridge is reachable but persistently erroring: fail over
                    # immediately on the next turn instead of retrying it.
                    self._mark_cooldown()
                log_event(
                    "jarvis.audio.providers",
                    "openwhispr_http_error",
                    level="warning",
                    duration_ms=duration_ms,
                    details=details,
                )
            return ""
        try:
            payload = json.loads(body)
        except ValueError:  # malformed body is non-fatal
            log_event(
                "jarvis.audio.providers",
                "openwhispr_invalid_response",
                level="warning",
                duration_ms=duration_ms,
                details={"model": model},
            )
            return ""
        text = ""
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, dict):
                text = str(data.get("text") or "")
            if not text:
                text = str(payload.get("text") or "")
        text = " ".join(text.split()).strip()
        reason = _classify_transcript(text)
        if reason == "empty":
            log_event(
                "jarvis.audio.providers",
                "openwhispr_empty_transcript",
                level="info",
                duration_ms=duration_ms,
                details={"chars": len(text), "model": model},
            )
            return ""
        if reason == "degenerate":
            log_event(
                "jarvis.audio.providers",
                "openwhispr_degenerate",
                level="info",
                duration_ms=duration_ms,
                details={"chars": len(text), "model": model},
            )
            return ""
        log_event(
            "jarvis.audio.providers",
            "openwhispr_transcribed",
            level="info",
            duration_ms=duration_ms,
            details={"chars": len(text), "model": model},
        )
        return text


class ResilientSTT:
    """Try providers in order; the first non-empty transcript wins.

    Voice must never stop working because the preferred model is missing or
    its server is down, so a failed/empty result silently falls through to
    the next provider.
    """

    def __init__(
        self,
        providers: list[Any],
        provider_timeout_s: float | None = None,
        total_budget_s: float | None = None,
    ) -> None:
        self._providers = [p for p in providers if p is not None]
        self.provider_timeout_s = max(
            0.05,
            _STT_PROVIDER_TIMEOUT_S if provider_timeout_s is None else float(provider_timeout_s),
        )
        self.total_budget_s = max(
            0.05,
            _STT_TOTAL_BUDGET_S if total_budget_s is None else float(total_budget_s),
        )
        self._cooldown_until: dict[int, float] = {}

    @property
    def available(self) -> bool:
        return any(getattr(p, "available", True) for p in self._providers)

    async def warm_up(self) -> bool:
        """Warm the primary provider, falling back only if it cannot warm.

        Warming every provider loaded the Ollama audio model for ~29 s at
        startup even when OpenWhispr handled STT, which held the GPU exactly
        while the user started speaking. The next provider is only touched
        when the preferred one is not ready.
        """
        for index, provider in enumerate(self._providers):
            warm = getattr(provider, "warm_up", None)
            if warm is None:
                continue
            started = time.monotonic()
            try:
                if await warm():
                    self._cooldown_until.pop(index, None)
                    log_event(
                        "jarvis.audio.providers",
                        "stt_warmed",
                        level="info",
                        duration_ms=(time.monotonic() - started) * 1000.0,
                        details={"provider": type(provider).__name__, "index": index},
                    )
                    return True
            except Exception as exc:  # noqa: BLE001 — warm-up must never raise
                log_event(
                    "jarvis.audio.providers",
                    "stt_warmup_failed",
                    level="warning",
                    duration_ms=(time.monotonic() - started) * 1000.0,
                    details={"provider": type(provider).__name__, "error": str(exc)},
                )
                continue
        return False

    async def transcribe_stream(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
        buffer = [chunk async for chunk in audio_chunks]
        if not buffer:
            return
        audio = b"".join(buffer)
        text = await self.transcribe_audio(audio)
        if text.strip():
            yield text

    async def transcribe_audio(self, audio: bytes, suffix: str = ".webm") -> str:  # noqa: PLR0912
        if not self._providers:
            return ""
        started = time.monotonic()
        deadline = started + self.total_budget_s
        for index, provider in enumerate(self._providers):
            now = time.monotonic()
            if now >= deadline:
                log_event(
                    "jarvis.audio.providers",
                    "stt_budget_exhausted",
                    level="warning",
                    duration_ms=(now - started) * 1000.0,
                    details={"providers_tried": index},
                )
                break
            if self._cooldown_until.get(index, 0.0) > now:
                log_event(
                    "jarvis.audio.providers",
                    "stt_provider_cooldown_skip",
                    level="info",
                    details={"provider": type(provider).__name__, "index": index},
                )
                continue
            timeout_s = max(0.001, min(self.provider_timeout_s, deadline - now))
            attempt_started = time.monotonic()
            try:
                # Providers expose an async ``transcribe_audio``. Bound every
                # attempt so a hung provider cannot stall the fallback chain.
                async with asyncio.timeout(timeout_s):
                    text = await provider.transcribe_audio(audio, suffix=suffix)
            except TimeoutError:
                self._cooldown_until[index] = time.monotonic() + _PROVIDER_COOLDOWN_S
                log_event(
                    "jarvis.audio.providers",
                    "stt_provider_timeout",
                    level="warning",
                    duration_ms=(time.monotonic() - attempt_started) * 1000.0,
                    details={
                        "provider": type(provider).__name__,
                        "index": index,
                        "timeout_s": round(timeout_s, 2),
                    },
                )
                continue
            except Exception as exc:  # noqa: BLE001 — fall through to the next provider
                self._cooldown_until[index] = time.monotonic() + _PROVIDER_COOLDOWN_S
                log_event(
                    "jarvis.audio.providers",
                    "stt_provider_failed",
                    level="warning",
                    duration_ms=(time.monotonic() - attempt_started) * 1000.0,
                    details={"provider": type(provider).__name__, "error": str(exc)},
                )
                continue
            attempt_ms = (time.monotonic() - attempt_started) * 1000.0
            self._cooldown_until.pop(index, None)
            cleaned = str(text).strip() if text is not None else ""
            if cleaned:
                # First valid transcript wins: a later provider is never
                # consulted, so it cannot overwrite a good transcript.
                if index > 0:
                    log_event(
                        "jarvis.audio.providers",
                        "stt_fallback_used",
                        level="info",
                        duration_ms=attempt_ms,
                        details={"provider": type(provider).__name__, "index": index},
                    )
                log_event(
                    "jarvis.audio.providers",
                    "stt_timing",
                    level="info",
                    duration_ms=(time.monotonic() - started) * 1000.0,
                    details={
                        "provider": type(provider).__name__,
                        "index": index,
                        "attempt_ms": round(attempt_ms, 1),
                        "chars": len(cleaned),
                    },
                )
                return cleaned
            log_event(
                "jarvis.audio.providers",
                "stt_provider_empty",
                level="info",
                duration_ms=attempt_ms,
                details={"provider": type(provider).__name__, "index": index},
            )
        log_event(
            "jarvis.audio.providers",
            "stt_timing",
            level="info",
            duration_ms=(time.monotonic() - started) * 1000.0,
            details={"provider": None, "index": -1, "chars": 0},
        )
        return ""


# ~1.2 s of a quiet 200 Hz tone. Long enough for Ollama's audio endpoint to
# accept it (sub-second clips are rejected with HTTP 400) so a warm-up really
# loads the model into memory instead of silently doing nothing.
def _tone_wav(seconds: float = 1.2, rate: int = 16000, freq: float = 200.0) -> bytes:
    frames = array(
        "h",
        (
            int(0.2 * 32767 * math.sin(2 * math.pi * freq * i / rate))
            for i in range(int(seconds * rate))
        ),
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(frames.tobytes())
    return buf.getvalue()


_WARMUP_WAV = _tone_wav()


def build_stt(provider: str | None = None) -> Any:
    """Construct the configured STT provider.

    ``auto`` prefers the OpenWhispr desktop app's bridge (its models are
    already downloaded and warmed by the app), then the Ollama audio model
    (GPU, same server as chat), then faster-whisper (CPU) so voice keeps
    working when neither app nor server is available.
    """
    name = (provider or settings.stt_provider or "auto").strip().lower()
    if name == "mock":
        from jarvis.providers.base import MockSTTProvider  # noqa: PLC0415

        return MockSTTProvider()
    openwhispr = OpenWhisprSTT()
    if name == "openwhispr":
        return openwhispr
    ollama = OllamaAudioSTT()
    if name == "ollama_audio":
        return ollama
    whisper = FasterWhisperSTT(model_name=settings.stt_model)
    if name == "faster_whisper":
        return whisper
    return ResilientSTT([openwhispr, ollama, whisper])


class PiperTTS:
    """TTS using Piper (local neural text-to-speech).

    Clean-room implementation. Falls back gracefully if Piper is not
    installed. The voice model loads lazily on first synthesis (or via
    :meth:`warm_up`) so startup never pays for audio.
    """

    def __init__(self, model_path: str | None = None) -> None:
        self.model_path = model_path if model_path is not None else settings.tts_voice
        self._piper_module: Any = None
        self._voice: Any = None
        self._voice_lock = threading.Lock()
        self._synth_lock = threading.Lock()
        if _piper is not None:
            self._piper_module = _piper

    @property
    def available(self) -> bool:
        """True when the Piper package is importable."""
        return self._piper_module is not None

    async def health(self) -> bool:
        """True when the Piper package is importable."""
        return self._piper_module is not None

    async def warm_up(self) -> bool:
        """Pre-load the voice model outside a live turn. Never raises."""
        started = time.monotonic()
        ready = await asyncio.to_thread(self._ensure_voice_loaded)
        log_event(
            "jarvis.audio.providers",
            "piper_warmed" if ready else "piper_warmup_failed",
            level="info" if ready else "warning",
            duration_ms=(time.monotonic() - started) * 1000.0,
            details={"model_path": self.model_path},
        )
        return ready

    def _ensure_voice_loaded(self) -> bool:
        # Concurrent warm-up + first synthesis must load the voice once.
        with self._voice_lock:
            return self._ensure_voice_loaded_locked()

    def _ensure_voice_loaded_locked(self) -> bool:
        if self._piper_module is None:
            return False
        if self._voice is not None or not self.model_path:
            return self._piper_module is not None
        try:
            self._voice = self._piper_module.PiperVoice.load(self.model_path)
        except Exception as exc:  # noqa: BLE001 — voice load failure is non-fatal
            log_event(
                "jarvis.audio.providers",
                "piper_voice_load_failed",
                level="warning",
                details={"error": str(exc)},
            )
            self._voice = None
            return False
        return True

    async def synthesize_stream(self, text: str) -> AsyncIterator[bytes]:
        """Synthesize text into streaming PCM audio bytes."""
        if not self.available:
            return
        audio = await asyncio.to_thread(self._synthesize, text)
        # Yield in chunks for streaming playback.
        chunk_size = settings.audio_chunk_size * 2  # 2 bytes per int16 sample
        for i in range(0, len(audio), chunk_size):
            yield audio[i : i + chunk_size]

    def _synthesize(self, text: str) -> bytes:
        """Blocking synthesis of text into 16-bit PCM audio."""
        if not self.available:
            return b""
        started = time.monotonic()
        # Piper voices are not guaranteed thread-safe; serialize synthesis so
        # queued utterances reuse the loaded voice without corrupting state.
        with self._synth_lock:
            # Piper API varies by version; use a best-effort call.
            try:
                voice = self._voice
                if voice is None and self.model_path:
                    if self._ensure_voice_loaded():
                        voice = self._voice
                if voice is not None:
                    wav_buf = io.BytesIO()
                    voice.synthesize(text, wav_buf)
                    audio = wav_buf.getvalue()
                    log_event(
                        "jarvis.audio.providers",
                        "piper_synthesized",
                        level="info",
                        duration_ms=(time.monotonic() - started) * 1000.0,
                        details={"chars": len(text), "bytes": len(audio)},
                    )
                    return audio
            except Exception as exc:  # noqa: BLE001 — synthesis failure is non-fatal
                log_event(
                    "jarvis.audio.providers",
                    "piper_synthesize_failed",
                    level="warning",
                    duration_ms=(time.monotonic() - started) * 1000.0,
                    details={"error": str(exc)},
                )
        return b""


def is_faster_whisper_installed() -> bool:
    """True when the faster-whisper package is importable (no model load)."""
    return WhisperModel is not None


def is_piper_installed() -> bool:
    """True when the piper package is importable."""
    return _piper is not None


def get_audio_status() -> dict[str, object]:
    """Audio provider status for /health (no model downloads, no secrets)."""
    return {
        "stt_provider": settings.stt_provider,
        "stt_model": settings.stt_model,
        "stt_installed": is_faster_whisper_installed(),
        "tts_provider": settings.tts_provider,
        "tts_installed": is_piper_installed(),
    }
