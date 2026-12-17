"""Tests for six-clock JSONL telemetry (persistence, limits, resilience)."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

import pytest

from jarvis.telemetry.clocks import (
    ClockEntry,
    SixClockRecorder,
    read_clocks,
    record_clock,
)

_EXPECTED_TOTAL_MS = 23.0
_EXPECTED_INFERENCE_MS = 3.25
_CORRUPT_VALID_COUNT = 3
_CORRUPT_APPEND_DISPATCH_MS = 7.0
_SIX_MS = 6.0
_TWO_MS = 2.0
_TWO_ENTRIES = 2


def test_default_path_uses_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "nested" / "clocks.jsonl"
    monkeypatch.setenv("JARVIS_CLOCK_LOG", str(target))
    recorder = SixClockRecorder()
    assert recorder.path == target


def test_default_path_falls_back_to_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVIS_CLOCK_LOG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    recorder = SixClockRecorder()
    assert recorder.path == tmp_path / ".jarvis" / "telemetry" / "clocks.jsonl"


def test_explicit_path_wins_over_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_CLOCK_LOG", str(tmp_path / "env.jsonl"))
    explicit = tmp_path / "explicit.jsonl"
    assert SixClockRecorder(explicit).path == explicit
    assert SixClockRecorder(str(explicit)).path == explicit


def test_record_creates_parents_and_persists_entry(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "dir" / "clocks.jsonl"
    recorder = SixClockRecorder(path)
    entry = recorder.record(
        observation_ms=1.5,
        transport_ms=2.0,
        inference_ms=3.25,
        dispatch_ms=4.0,
        app_response_ms=5.5,
        feedback_ms=6.75,
        turn_id="turn-1",
        mode="drive",
        detail={"commands": 3},
    )

    assert entry.total_ms == _EXPECTED_TOTAL_MS
    assert entry.turn_id == "turn-1"
    assert entry.mode == "drive"
    assert entry.detail == {"commands": 3}
    assert entry.timestamp.endswith("+00:00")
    datetime.fromisoformat(entry.timestamp)

    assert path.exists()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    stored = json.loads(lines[0])
    assert stored["total_ms"] == _EXPECTED_TOTAL_MS
    assert stored["inference_ms"] == _EXPECTED_INFERENCE_MS
    assert stored["turn_id"] == "turn-1"
    assert stored["mode"] == "drive"
    assert stored["detail"] == {"commands": 3}

    entries = SixClockRecorder(path).recent()
    assert entries == [entry.to_dict()]


def test_record_defaults_are_zero(tmp_path: Path) -> None:
    path = tmp_path / "clocks.jsonl"
    entry = SixClockRecorder(path).record()
    assert entry.total_ms == 0.0
    assert entry.observation_ms == 0.0
    assert entry.turn_id is None
    assert entry.mode is None
    assert entry.detail == {}
    stored = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert stored["turn_id"] is None
    assert stored["mode"] is None
    assert stored["total_ms"] == 0.0


def test_recent_returns_last_n_chronologically(tmp_path: Path) -> None:
    path = tmp_path / "clocks.jsonl"
    recorder = SixClockRecorder(path)
    for index in range(1, 6):
        recorder.record(dispatch_ms=float(index), detail={"n": index})

    entries = recorder.recent(limit=3)
    assert [e["detail"]["n"] for e in entries] == [3, 4, 5]
    assert [e["dispatch_ms"] for e in entries] == [3.0, 4.0, 5.0]

    all_entries = recorder.recent(limit=50)
    assert [e["detail"]["n"] for e in all_entries] == [1, 2, 3, 4, 5]
    assert recorder.recent(limit=0) == []
    assert recorder.recent(limit=-5) == []


def test_recent_missing_file_returns_empty(tmp_path: Path) -> None:
    assert SixClockRecorder(tmp_path / "missing.jsonl").recent() == []


def test_recent_skips_corrupt_lines(tmp_path: Path) -> None:
    path = tmp_path / "clocks.jsonl"
    valid_one = ClockEntry.from_dict(
        {"timestamp": "2026-01-01T00:00:00+00:00", "observation_ms": 1.0}
    ).to_dict()
    valid_two = ClockEntry.from_dict(
        {"timestamp": "2026-01-01T00:00:01+00:00", "mode": "guide"}
    ).to_dict()
    contents = "\n".join(
        [
            json.dumps(valid_one),
            "{not valid json",
            "",
            "[1, 2, 3]",
            "   ",
            json.dumps(valid_two),
            json.dumps({"timestamp": 123, "observation_ms": "oops"}),
        ]
    )
    path.write_text(contents + "\n", encoding="utf-8")

    entries = SixClockRecorder(path).recent(limit=50)
    assert len(entries) == _CORRUPT_VALID_COUNT
    assert entries[0]["total_ms"] == 1.0
    assert entries[1]["mode"] == "guide"
    assert entries[2]["mode"] is None
    assert entries[2]["total_ms"] == 0.0
    assert isinstance(entries[2]["timestamp"], str)
    assert entries[2]["timestamp"]


def test_corrupt_lines_do_not_block_later_appends(tmp_path: Path) -> None:
    path = tmp_path / "clocks.jsonl"
    path.write_text('garbage\n{"broken": \n', encoding="utf-8")
    recorder = SixClockRecorder(path)
    recorder.record(dispatch_ms=7.0, mode="background")

    entries = recorder.recent(limit=10)
    assert len(entries) == 1
    assert entries[0]["dispatch_ms"] == _CORRUPT_APPEND_DISPATCH_MS
    assert entries[0]["mode"] == "background"


def test_io_errors_never_raise(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    recorder = SixClockRecorder(blocker / "clocks.jsonl")

    entry = recorder.record(dispatch_ms=1.0)
    assert entry.total_ms == 1.0
    assert recorder.recent() == []
    assert read_clocks(path=blocker / "clocks.jsonl") == []

    directory_recorder = SixClockRecorder(tmp_path)
    directory_entry = directory_recorder.record(dispatch_ms=2.0)
    assert isinstance(directory_entry, ClockEntry)
    assert directory_recorder.recent() == []


def test_record_entry_accepts_entry_and_dict(tmp_path: Path) -> None:
    path = tmp_path / "clocks.jsonl"
    recorder = SixClockRecorder(path)

    direct = ClockEntry(
        timestamp="2026-02-03T04:05:06+00:00",
        observation_ms=1.0,
        transport_ms=1.0,
        inference_ms=1.0,
        dispatch_ms=1.0,
        app_response_ms=1.0,
        feedback_ms=1.0,
        total_ms=999.0,
        mode="dry_run",
    )
    assert direct.total_ms == _SIX_MS
    returned = recorder.record_entry(direct)
    assert returned is direct

    from_dict = recorder.record_entry(
        {
            "timestamp": "2026-02-03T04:05:07+00:00",
            "observation_ms": 0.5,
            "feedback_ms": 1.5,
            "total_ms": 100.0,
            "turn_id": "t-2",
            "detail": {"source": "test"},
        }
    )
    assert from_dict.total_ms == _TWO_MS
    assert from_dict.turn_id == "t-2"
    assert from_dict.detail == {"source": "test"}

    entries = recorder.recent(limit=10)
    assert len(entries) == _TWO_ENTRIES
    assert entries[0]["total_ms"] == _SIX_MS
    assert entries[1]["total_ms"] == _TWO_MS
    assert entries[1]["turn_id"] == "t-2"


def test_round_trip_from_dict_to_dict() -> None:
    original = ClockEntry(
        timestamp="2026-03-04T05:06:07+00:00",
        observation_ms=0.1,
        transport_ms=0.2,
        inference_ms=0.3,
        dispatch_ms=0.4,
        app_response_ms=0.5,
        feedback_ms=0.6,
        total_ms=0.0,
        turn_id="server-turn",
        mode="drive",
        detail={"ok": True},
    )
    payload = original.to_dict()
    restored = ClockEntry.from_dict(payload)
    assert restored == original
    assert restored.to_dict() == payload


def test_module_helpers(tmp_path: Path) -> None:
    path = tmp_path / "helpers" / "clocks.jsonl"
    entry = record_clock(
        observation_ms=1.0,
        inference_ms=2.0,
        dispatch_ms=3.0,
        mode="drive",
        path=path,
    )
    assert entry.total_ms == _SIX_MS
    entries = read_clocks(limit=10, path=path)
    assert len(entries) == 1
    assert entries[0]["total_ms"] == _SIX_MS
    assert entries[0]["mode"] == "drive"
    assert read_clocks(limit=10, path=tmp_path / "nope.jsonl") == []


def test_concurrent_appends_are_whole_lines(tmp_path: Path) -> None:
    path = tmp_path / "clocks.jsonl"
    recorder = SixClockRecorder(path)
    errors: list[Exception] = []
    per_thread = 25
    thread_count = 8

    def worker(offset: int) -> None:
        try:
            for index in range(per_thread):
                recorder.record(dispatch_ms=float(offset + index), mode="drive")
        except Exception as exc:  # noqa: BLE001 - collect unexpected failures
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n * 100,)) for n in range(thread_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == thread_count * per_thread
    for line in raw_lines:
        parsed = json.loads(line)
        assert parsed["mode"] == "drive"
    entries = recorder.recent(limit=1000)
    assert len(entries) == thread_count * per_thread
    assert len({e["dispatch_ms"] for e in entries}) == thread_count * per_thread
