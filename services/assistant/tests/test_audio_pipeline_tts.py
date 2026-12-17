"""Voice pipeline TTS selection tests — hermetic, no live audio providers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from jarvis.audio.buffer import AudioChunk
from jarvis.audio.pipeline import VoicePipeline, _sanitize_spoken_text
from jarvis.orchestration.events import StreamChunkEvent, TranscriptEvent
from jarvis.providers.base import MockSTTProvider, MockTTSProvider


class _RecordingTTS:
    """Records exactly what the pipeline asks TTS to speak."""

    def __init__(self) -> None:
        self.spoken: list[str] = []

    async def synthesize_stream(self, text: str) -> AsyncIterator[bytes]:
        self.spoken.append(text)
        yield b"\x00" * 160

    async def health(self) -> bool:
        return True


class _ScriptedOrchestrator:
    """Yields pre-built events for a single voice turn."""

    def __init__(self, events: list[Any]) -> None:
        self._events = events
        self.turns = 0

    async def run_turn(
        self, user_input: str, conversation_id: str, request_id: str
    ) -> AsyncIterator[Any]:
        self.turns += 1
        for event in self._events:
            yield event


def _make_pipeline(events: list[Any], tts: _RecordingTTS) -> VoicePipeline:
    return VoicePipeline(
        orchestrator=_ScriptedOrchestrator(events),
        stt_provider=MockSTTProvider(transcripts=["hello jarvis"]),
        tts_provider=tts,
    )


async def _run_voice_turn(pipe: VoicePipeline) -> None:
    await pipe.start()
    await pipe.buffer.put(
        AudioChunk(data=b"\x00\x00" * 100, sample_rate=16000, channels=1, timestamp_ms=0.0)
    )
    await pipe.start_recording()
    await pipe.stop_recording()
    await pipe.stop()


def _extract(events: list[Any]) -> str:
    pipe = _make_pipeline([], _RecordingTTS())
    return pipe._extract_final_answer(events)


def test_extract_final_answer_prefers_final_without_duplicating_stream() -> None:
    events = [
        TranscriptEvent(role="user", text="what is the news", is_final=True),
        StreamChunkEvent(delta="Hello "),
        StreamChunkEvent(delta="there."),
        TranscriptEvent(role="assistant", text="Hello there.", is_final=True),
    ]
    assert _extract(events) == "Hello there."


def test_extract_final_answer_uses_stream_once_when_no_final_transcript() -> None:
    events = [
        TranscriptEvent(role="user", text="hello", is_final=True),
        StreamChunkEvent(delta="Good "),
        StreamChunkEvent(delta="morning."),
    ]
    assert _extract(events) == "Good morning."


@pytest.mark.parametrize(
    "events",
    [
        [
            TranscriptEvent(
                role="assistant",
                text='```json\n{"action":"get_top_news","args":{"query":"India"}}\n```',
                is_final=True,
            )
        ],
        [StreamChunkEvent(delta='{"action":"open_application","args":{"application":"Excel"}}')],
        [
            StreamChunkEvent(delta="```json\n"),
            StreamChunkEvent(delta='{"tool":"get_top_news","args":{}}'),
            StreamChunkEvent(delta="\n```"),
        ],
        [
            StreamChunkEvent(delta='{"action":"get_top_news","args":{}}'),
            TranscriptEvent(
                role="assistant",
                text='```json\n{"action":"get_top_news","args":{}}\n```',
                is_final=True,
            ),
        ],
    ],
)
def test_extract_final_answer_drops_fenced_or_pseudo_tool_json(events: list[Any]) -> None:
    assert _extract(events) == ""


def test_sanitize_spoken_text_strips_fenced_block_keeps_plain_prose() -> None:
    assert _sanitize_spoken_text("Normal reply.") == "Normal reply."
    assert _sanitize_spoken_text('Result:\n```json\n{"foo": 1}\n```') == "Result:"
    assert _sanitize_spoken_text('{"action": "get_top_news"}') == ""


def test_sanitize_spoken_text_strips_model_wrappers() -> None:
    assert (
        _sanitize_spoken_text('(tool_calls=[],"text":"I\'ve opened Excel.")')
        == "I've opened Excel."
    )
    assert (
        _sanitize_spoken_text("{'tool_calls': [], 'text': 'Workbook saved.'}")
        == "Workbook saved."
    )
    assert (
        _sanitize_spoken_text(
            '(tool_calls=[{"tool_id": "office_document"}],"text":"Done.")'
        )
        == "Done."
    )
    assert _sanitize_spoken_text('{"tool_calls": [], "text": "All done."}') == "All done."


@pytest.mark.asyncio
async def test_pipeline_stream_chunks_and_final_transcript_speak_once() -> None:
    tts = _RecordingTTS()
    pipe = _make_pipeline(
        [
            TranscriptEvent(role="user", text="hello jarvis", is_final=True),
            StreamChunkEvent(delta="Hello "),
            StreamChunkEvent(delta="there."),
            TranscriptEvent(role="assistant", text="Hello there.", is_final=True),
        ],
        tts,
    )

    await _run_voice_turn(pipe)

    assert tts.spoken == ["Hello there."]


@pytest.mark.asyncio
async def test_pipeline_final_transcript_normal_reply_spoken_once() -> None:
    tts = _RecordingTTS()
    pipe = _make_pipeline(
        [
            TranscriptEvent(role="user", text="hello jarvis", is_final=True),
            TranscriptEvent(role="assistant", text="The news is ready.", is_final=True),
        ],
        tts,
    )

    await _run_voice_turn(pipe)

    assert tts.spoken == ["The news is ready."]


@pytest.mark.asyncio
async def test_pipeline_stream_only_fallback_spoken_once() -> None:
    tts = _RecordingTTS()
    pipe = _make_pipeline(
        [
            TranscriptEvent(role="user", text="hello jarvis", is_final=True),
            StreamChunkEvent(delta="Good "),
            StreamChunkEvent(delta="morning."),
        ],
        tts,
    )

    await _run_voice_turn(pipe)

    assert tts.spoken == ["Good morning."]


@pytest.mark.asyncio
async def test_pipeline_never_speaks_fenced_or_pseudo_tool_json() -> None:
    tts = _RecordingTTS()
    pipe = _make_pipeline(
        [
            TranscriptEvent(role="user", text="get top news", is_final=True),
            StreamChunkEvent(delta='{"action":"get_top_news","args":{"query":"India"}}'),
            TranscriptEvent(
                role="assistant",
                text='```json\n{"action":"get_top_news","args":{"query":"India"}}\n```',
                is_final=True,
            ),
        ],
        tts,
    )

    await _run_voice_turn(pipe)

    assert tts.spoken == []


def test_pipeline_ignores_mock_tts_wiring() -> None:
    # Sanity: default mock TTS construction remains unchanged.
    pipe = VoicePipeline(
        orchestrator=_ScriptedOrchestrator([]),
        stt_provider=MockSTTProvider(),
        tts_provider=MockTTSProvider(),
    )
    assert pipe.tts is not None
