"""WebSocket turn dispatch: a new user turn must not wait behind a stalled one.

Regression for the reported "typed input is not taken" symptom: the previous
/events loop awaited each run_turn fully before reading the next frame, so a
phantom turn that stalled for 120s starved every typed turn behind it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from jarvis.api.app import _TurnDispatcher


class _GatedTurns:
    """Fake orchestrator whose turns block until explicitly released."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.gates: list[asyncio.Event] = []

    async def run(
        self,
        *,
        user_input: str,
        conversation_id: str,
        request_id: str,
        model: str | None,
    ) -> AsyncIterator[dict[str, object]]:
        self.started.append(request_id)
        gate = asyncio.Event()
        self.gates.append(gate)
        await gate.wait()
        yield {"type": "transcript", "text": user_input, "request_id": request_id}


@pytest.mark.asyncio
async def test_new_turn_starts_without_waiting_for_running_turn() -> None:
    fake = _GatedTurns()

    async def send(event: dict[str, object]) -> None:
        return None

    dispatcher = _TurnDispatcher(fake.run, send)
    await dispatcher.submit(
        user_input="phantom", conversation_id="c", request_id="r1", model=None
    )
    await asyncio.sleep(0)
    assert fake.started == ["r1"]

    await dispatcher.submit(
        user_input="typed question", conversation_id="c", request_id="r2", model=None
    )
    await asyncio.sleep(0)
    assert fake.started == ["r1", "r2"], "second turn was queued behind the stalled one"

    for gate in fake.gates:
        gate.set()
    await asyncio.sleep(0)
    await dispatcher.close()


@pytest.mark.asyncio
async def test_events_of_one_turn_are_sent_in_order() -> None:
    fake = _GatedTurns()
    sent: list[dict[str, object]] = []

    async def send(event: dict[str, object]) -> None:
        sent.append(event)

    dispatcher = _TurnDispatcher(fake.run, send)
    await dispatcher.submit(
        user_input="hello", conversation_id="c", request_id="r1", model=None
    )
    await asyncio.sleep(0)
    fake.gates[0].set()
    await asyncio.sleep(0)
    await dispatcher.close()
    assert sent == [{"type": "transcript", "text": "hello", "request_id": "r1"}]
