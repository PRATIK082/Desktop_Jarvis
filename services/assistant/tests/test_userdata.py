"""Tests for the user-managed data store (validation, persistence, prompt context)."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from jarvis.userdata.store import (
    MAX_ALIAS_LEN,
    MAX_ALIASES,
    MAX_APP_NAME_LEN,
    MAX_ENTRIES,
    MAX_NAME_LEN,
    MAX_NOTE_APPS,
    MAX_NOTE_LEN,
    MAX_NOTES_PER_APP,
    MAX_PREF_KEY_LEN,
    MAX_PREF_KEYS,
    MAX_PREF_VALUE_LEN,
    MAX_SHORTCUT_KEYS_LEN,
    SECTIONS,
    UserDataStore,
    get_user_data_store,
    reset_user_data_store,
)

DEFAULT_SNAPSHOT: dict[str, Any] = {
    "bookmarks": [],
    "shortcuts": [],
    "apps": [],
    "app_notes": {},
    "preferences": {},
}


@pytest.fixture
def store(tmp_path: Path) -> UserDataStore:
    return UserDataStore(tmp_path / "userdata.json")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _bookmark(index: int) -> dict[str, Any]:
    return {
        "name": f"Bookmark {index}",
        "url": f"https://example.com/{index}",
        "aliases": [],
    }


# ── basics ──────────────────────────────────────────────────────────────


def test_defaults_and_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "userdata.json"
    store = UserDataStore(path)
    assert store.path == path
    assert store.snapshot() == DEFAULT_SNAPSHOT
    assert not path.exists()


def test_env_path_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "env" / "custom.json"
    monkeypatch.setenv("JARVIS_USERDATA_PATH", str(target))
    store = UserDataStore()
    assert store.path == target
    store.add_bookmark("Docs", "https://docs.example.com")
    assert target.is_file()
    assert "Docs" in target.read_text(encoding="utf-8")


def test_snapshot_is_isolated_copy(store: UserDataStore) -> None:
    store.add_bookmark("Docs", "https://docs.example.com", ["documentation"])
    snap = store.snapshot()
    snap["bookmarks"][0]["name"] = "Hacked"
    snap["bookmarks"].append({"name": "x"})
    assert store.snapshot()["bookmarks"][0]["name"] == "Docs"
    assert len(store.snapshot()["bookmarks"]) == 1


# ── bookmarks ───────────────────────────────────────────────────────────


def test_bookmark_crud_trim_upsert(store: UserDataStore) -> None:
    entry = store.add_bookmark(
        "  Gmail  ",
        "  https://mail.google.com  ",
        ["  Mail ", "email", "EMAIL", "  "],
    )
    assert entry == {
        "name": "Gmail",
        "url": "https://mail.google.com",
        "aliases": ["Mail", "email"],
    }
    updated = store.add_bookmark("gmail", "https://mail.google.com/inbox", ["Inbox"])
    assert updated["name"] == "gmail"
    assert updated["url"] == "https://mail.google.com/inbox"
    assert updated["aliases"] == ["Inbox"]
    assert len(store.snapshot()["bookmarks"]) == 1

    assert store.remove_bookmark("GMAIL") is True
    assert store.remove_bookmark("gmail") is False
    assert store.snapshot()["bookmarks"] == []


def test_persistence_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    store = UserDataStore(path)
    store.add_bookmark("Docs", "https://docs.example.com", ["manual"])
    store.add_shortcut("open docs", "ctrl+alt+d", "Opens docs")
    store.add_app("Notepad", "notepad.exe", ["np"])
    store.set_app_notes("Notepad", ["Scratch pad"])
    store.set_preference("theme", "dark")

    reloaded = UserDataStore(path)
    assert reloaded.snapshot() == store.snapshot()
    assert not list(tmp_path.glob("*.tmp"))
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert set(raw) == set(SECTIONS)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "http://example.com/path?q=1",
        "mailto:someone@example.com",
    ],
)
def test_url_schemes_allowed(store: UserDataStore, url: str) -> None:
    store.add_bookmark("ok", url)
    assert store.snapshot()["bookmarks"][0]["url"] == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "ftp://example.com",
        "javascript:alert(1)",
        "data:text/html,hi",
        "file:///etc/passwd",
        "https://",
        "mailto:",
        "example.com",
    ],
)
def test_url_schemes_rejected(store: UserDataStore, url: str) -> None:
    with pytest.raises(ValueError):
        store.add_bookmark("bad", url)


def test_bookmark_limits(store: UserDataStore) -> None:
    with pytest.raises(ValueError):
        store.add_bookmark("", "https://example.com")
    with pytest.raises(ValueError):
        store.add_bookmark("x" * (MAX_NAME_LEN + 1), "https://example.com")
    with pytest.raises(ValueError):
        store.add_bookmark(123, "https://example.com")  # type: ignore[arg-type]
    store.add_bookmark("x" * MAX_NAME_LEN, "https://example.com")
    assert len(store.snapshot()["bookmarks"]) == 1


def test_bookmark_count_limit(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    _write_json(path, {"bookmarks": [_bookmark(i) for i in range(MAX_ENTRIES)]})
    store = UserDataStore(path)
    assert len(store.snapshot()["bookmarks"]) == MAX_ENTRIES
    with pytest.raises(ValueError):
        store.add_bookmark("overflow", "https://example.com")
    # Updating an existing entry is still allowed at the cap.
    store.add_bookmark("Bookmark 0", "https://updated.example.com")
    assert store.snapshot()["bookmarks"][0]["url"] == "https://updated.example.com"


def test_alias_limits(store: UserDataStore) -> None:
    aliases = [f"alias {i}" for i in range(MAX_ALIASES)]
    store.add_bookmark("Many", "https://example.com", aliases)
    assert len(store.snapshot()["bookmarks"][0]["aliases"]) == MAX_ALIASES
    with pytest.raises(ValueError):
        store.add_bookmark("TooMany", "https://example.com", [*aliases, "extra"])
    with pytest.raises(ValueError):
        store.add_bookmark("Long", "https://example.com", ["a" * (MAX_ALIAS_LEN + 1)])
    with pytest.raises(ValueError):
        store.add_bookmark("Bad", "https://example.com", "not-a-list")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.add_bookmark("BadItem", "https://example.com", [1])  # type: ignore[list-item]


# ── shortcuts ───────────────────────────────────────────────────────────


def test_shortcut_crud_limits(store: UserDataStore) -> None:
    entry = store.add_shortcut("  Calc  ", "  ctrl+alt+c  ", "  Opens calculator  ")
    assert entry == {
        "phrase": "Calc",
        "keys": "ctrl+alt+c",
        "description": "Opens calculator",
    }
    default_desc = store.add_shortcut("Search", "win+s")
    assert default_desc["description"] == ""
    store.add_shortcut("CALC", "ctrl+alt+shift+c")
    shortcuts = store.snapshot()["shortcuts"]
    assert len(shortcuts) == 2  # noqa: PLR2004 - two distinct shortcuts
    assert shortcuts[0]["keys"] == "ctrl+alt+shift+c"

    with pytest.raises(ValueError):
        store.add_shortcut("Empty keys", "")
    with pytest.raises(ValueError):
        store.add_shortcut("Long keys", "k" * (MAX_SHORTCUT_KEYS_LEN + 1))
    with pytest.raises(ValueError):
        store.add_shortcut("", "ctrl+c")

    assert store.remove_shortcut("calc") is True
    assert store.remove_shortcut("calc") is False


def test_shortcut_count_limit(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    _write_json(
        path,
        {
            "shortcuts": [
                {"phrase": f"phrase {i}", "keys": "ctrl+k", "description": ""}
                for i in range(MAX_ENTRIES)
            ]
        },
    )
    store = UserDataStore(path)
    with pytest.raises(ValueError):
        store.add_shortcut("overflow", "ctrl+o")
    store.add_shortcut("phrase 0", "ctrl+0")
    assert store.snapshot()["shortcuts"][0]["keys"] == "ctrl+0"


# ── apps ────────────────────────────────────────────────────────────────


def test_app_crud_limits(store: UserDataStore) -> None:
    entry = store.add_app("Notepad", "  notepad.exe  ", ["  np ", "notepad"])
    assert entry == {
        "name": "Notepad",
        "target": "notepad.exe",
        "aliases": ["np", "notepad"],
    }
    store.add_app("notepad", "C:\\Windows\\notepad.exe", ["np"])
    apps = store.snapshot()["apps"]
    assert len(apps) == 1
    assert apps[0]["target"] == "C:\\Windows\\notepad.exe"
    with pytest.raises(ValueError):
        store.add_app("Empty target", "  ")
    with pytest.raises(ValueError):
        store.add_app("x" * (MAX_NAME_LEN + 1), "x.exe")
    with pytest.raises(ValueError):
        store.add_app("TooMany", "x.exe", [f"a{i}" for i in range(MAX_ALIASES + 1)])
    assert store.remove_app("NOTEPAD") is True
    assert store.remove_app("Notepad") is False


def test_app_count_limit(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    _write_json(
        path,
        {
            "apps": [
                {"name": f"App {i}", "target": f"app{i}.exe", "aliases": []}
                for i in range(MAX_ENTRIES)
            ]
        },
    )
    store = UserDataStore(path)
    with pytest.raises(ValueError):
        store.add_app("overflow", "overflow.exe")


# ── app notes ───────────────────────────────────────────────────────────


def test_app_notes_crud_and_limits(store: UserDataStore) -> None:
    notes = store.set_app_notes("  Notepad  ", ["  first note  ", "", "second"])
    assert notes == ["first note", "second"]
    assert store.app_notes_for("notepad") == ["first note", "second"]
    assert store.app_notes_for("NOTEPAD.EXE") == ["first note", "second"]
    assert store.app_notes_for("unknown") == []
    assert store.app_notes_for(None) == []

    # Case-insensitive overwrite keeps one entry.
    store.set_app_notes("NOTEPAD", ["replacement"])
    assert list(store.snapshot()["app_notes"]) == ["Notepad"]
    assert store.app_notes_for("Notepad") == ["replacement"]

    with pytest.raises(ValueError):
        store.set_app_notes("a" * (MAX_APP_NAME_LEN + 1), ["note"])
    with pytest.raises(ValueError):
        store.set_app_notes("Notepad", [f"n{i}" for i in range(MAX_NOTES_PER_APP + 1)] + [""])
    with pytest.raises(ValueError):
        store.set_app_notes("Notepad", ["x" * (MAX_NOTE_LEN + 1)])
    with pytest.raises(ValueError):
        store.set_app_notes("Notepad", "not-a-list")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.set_app_notes("Notepad", [1])  # type: ignore[list-item]

    store.set_app_notes("Notepad", ["ok", "x" * MAX_NOTE_LEN])
    assert len(store.snapshot()["app_notes"]["Notepad"]) == 2  # noqa: PLR2004 - two notes
    assert store.remove_app_notes("notepad") is True
    assert store.remove_app_notes("notepad") is False


def test_app_notes_app_limit(store: UserDataStore) -> None:
    for i in range(MAX_NOTE_APPS):
        store.set_app_notes(f"App {i}", [f"note {i}"])
    assert len(store.snapshot()["app_notes"]) == MAX_NOTE_APPS
    with pytest.raises(ValueError):
        store.set_app_notes("Overflow", ["nope"])
    # Updating an existing app still works at the cap.
    store.set_app_notes("app 0", ["updated"])
    assert store.app_notes_for("APP 0") == ["updated"]


def test_app_notes_aliases_resolution(store: UserDataStore) -> None:
    store.add_app("Visual Studio Code", "code", ["vscode", "vs code"])
    store.set_app_notes("Visual Studio Code", ["Use workspace settings"])
    assert store.app_notes_for("vscode") == ["Use workspace settings"]
    assert store.app_notes_for("VS CODE") == ["Use workspace settings"]
    assert store.remove_app_notes("vscode") is True
    assert store.snapshot()["app_notes"] == {}


# ── preferences ─────────────────────────────────────────────────────────


def test_preference_crud_coercion_limits(store: UserDataStore) -> None:
    assert store.set_preference("  theme  ", "  dark  ") == "dark"
    assert store.set_preference("font_size", 14) == "14"
    assert store.set_preference("enabled", True) == "True"
    assert store.set_preference("empty", None) == ""
    store.set_preference("THEME", "light")
    prefs = store.snapshot()["preferences"]
    assert prefs == {
        "theme": "dark",
        "font_size": "14",
        "enabled": "True",
        "empty": "",
        "THEME": "light",
    }
    with pytest.raises(ValueError):
        store.set_preference("", "x")
    with pytest.raises(ValueError):
        store.set_preference("k" * (MAX_PREF_KEY_LEN + 1), "x")
    with pytest.raises(ValueError):
        store.set_preference("long", "v" * (MAX_PREF_VALUE_LEN + 1))
    store.set_preference("max", "v" * MAX_PREF_VALUE_LEN)
    assert len(store.snapshot()["preferences"]["max"]) == MAX_PREF_VALUE_LEN
    assert store.remove_preference("theme") is True
    assert store.remove_preference("theme") is False


def test_preference_key_limit(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    _write_json(path, {"preferences": {f"k{i}": f"v{i}" for i in range(MAX_PREF_KEYS)}})
    store = UserDataStore(path)
    assert len(store.snapshot()["preferences"]) == MAX_PREF_KEYS
    with pytest.raises(ValueError):
        store.set_preference("overflow", "x")
    store.set_preference("k0", "updated")
    assert store.snapshot()["preferences"]["k0"] == "updated"


# ── resolution & sections ───────────────────────────────────────────────


def _found(entry: dict[str, Any] | None) -> dict[str, Any]:
    assert entry is not None
    return entry


def test_resolve_case_insensitive_aliases(store: UserDataStore) -> None:
    store.add_bookmark("Mail", "https://mail.example.com", ["Email", "Inbox"])
    store.add_app("Chrome", "chrome.exe", ["Google Chrome", "browser"])
    store.add_shortcut("Workspace", "ctrl+shift+w", "Open workspace")

    assert _found(store.resolve_bookmark("mail"))["url"] == "https://mail.example.com"
    assert _found(store.resolve_bookmark("email"))["name"] == "Mail"
    assert _found(store.resolve_bookmark("INBOX"))["name"] == "Mail"
    assert store.resolve_bookmark("missing") is None
    assert store.resolve_bookmark("  ") is None

    assert _found(store.resolve_app("chrome"))["target"] == "chrome.exe"
    assert _found(store.resolve_app("google chrome"))["name"] == "Chrome"
    assert _found(store.resolve_app("Browser"))["name"] == "Chrome"
    assert store.resolve_app("firefox") is None

    assert _found(store.resolve_shortcut("workspace"))["keys"] == "ctrl+shift+w"
    assert _found(store.resolve_shortcut("WORKSPACE"))["phrase"] == "Workspace"
    assert store.resolve_shortcut("nope") is None

    resolved = _found(store.resolve_bookmark("mail"))
    resolved["name"] = "Changed"
    assert _found(store.resolve_bookmark("mail"))["name"] == "Mail"


def test_list_section_and_unknown(store: UserDataStore) -> None:
    store.add_bookmark("Docs", "https://docs.example.com")
    store.add_shortcut("Calc", "ctrl+c")
    store.add_app("Notepad", "notepad.exe")
    store.set_app_notes("Notepad", ["n1"])
    store.set_preference("theme", "dark")

    assert store.list_section("bookmarks") == store.snapshot()["bookmarks"]
    assert store.list_section("shortcuts") == store.snapshot()["shortcuts"]
    assert store.list_section("apps") == store.snapshot()["apps"]
    assert store.list_section("app_notes") == {"Notepad": ["n1"]}
    assert store.list_section("preferences") == {"theme": "dark"}

    section = store.list_section("bookmarks")
    assert isinstance(section, list)
    section[0]["name"] = "Mutated"
    fresh = store.list_section("bookmarks")
    assert isinstance(fresh, list)
    assert fresh[0]["name"] == "Docs"

    with pytest.raises(ValueError):
        store.list_section("unknown")
    with pytest.raises(ValueError):
        store.list_section(123)  # type: ignore[arg-type]


# ── apply_action ────────────────────────────────────────────────────────


def test_apply_action_all_sections(store: UserDataStore) -> None:
    snap = store.apply_action(
        "add_bookmark",
        {"name": "Docs", "url": "https://docs.example.com", "aliases": ["manual"]},
    )
    assert snap["bookmarks"][0]["name"] == "Docs"

    snap = store.apply_action(
        "add_shortcut", {"phrase": "Calc", "keys": "ctrl+c", "description": "calc"}
    )
    assert snap["shortcuts"][0]["keys"] == "ctrl+c"

    snap = store.apply_action(
        "add_app", {"name": "Notepad", "target": "notepad.exe", "aliases": ["np"]}
    )
    assert snap["apps"][0]["target"] == "notepad.exe"

    snap = store.apply_action("set_app_notes", {"app": "Notepad", "notes": ["a", "b"]})
    assert snap["app_notes"] == {"Notepad": ["a", "b"]}

    snap = store.apply_action("set_preference", {"key": "theme", "value": "dark"})
    assert snap["preferences"] == {"theme": "dark"}

    snap = store.apply_action("remove_bookmark", {"name": "docs"})
    assert snap["bookmarks"] == []
    snap = store.apply_action("remove_shortcut", {"phrase": "CALC"})
    assert snap["shortcuts"] == []
    snap = store.apply_action("remove_app", {"name": "notepad"})
    assert snap["apps"] == []
    snap = store.apply_action("remove_app_notes", {"app": "notepad"})
    assert snap["app_notes"] == {}
    snap = store.apply_action("remove_preference", {"key": "theme"})
    assert snap["preferences"] == {}


def test_apply_action_errors(store: UserDataStore) -> None:
    with pytest.raises(ValueError):
        store.apply_action("nope", {})
    with pytest.raises(ValueError):
        store.apply_action("add_bookmark", {"name": "x", "url": "ftp://x"})
    with pytest.raises(ValueError):
        store.apply_action("add_bookmark", {})
    with pytest.raises(ValueError):
        store.apply_action("remove_bookmark", {"name": "missing"})
    with pytest.raises(ValueError):
        store.apply_action("add_shortcut", {"phrase": "x", "keys": ""})
    with pytest.raises(ValueError):
        store.apply_action("set_app_notes", {"app": "x", "notes": "bad"})  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        store.apply_action(123, {})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.apply_action("add_bookmark", ["not", "a", "dict"])  # type: ignore[arg-type]
    assert store.snapshot() == DEFAULT_SNAPSHOT


# ── prompt context ──────────────────────────────────────────────────────


def test_context_for_prompt_empty(store: UserDataStore) -> None:
    assert store.context_for_prompt() == "User data: none saved."
    assert store.context_for_prompt("Notepad") == "User data: none saved."


def test_context_for_prompt_scoping(store: UserDataStore) -> None:
    store.add_bookmark("Docs", "https://docs.example.com", ["manual"])
    store.add_shortcut("Calc", "ctrl+alt+c", "Opens calculator")
    store.add_app("Notepad", "notepad.exe", ["np"])
    store.set_preference("theme", "dark")
    store.set_app_notes("Notepad", ["Scratch pad", "Line\nbreak"])
    store.set_app_notes("Chrome", ["Secret chrome note"])

    text = store.context_for_prompt("Notepad")
    assert "Docs <https://docs.example.com> (aka manual)" in text
    assert '"Calc" -> ctrl+alt+c (Opens calculator)' in text
    assert "Notepad -> notepad.exe (aka np)" in text
    assert "theme=dark" in text
    assert "Notes for Notepad: Scratch pad; Line break" in text
    assert "Secret chrome note" not in text

    # Old/process-style front app names resolve to the same notes.
    alias_text = store.context_for_prompt("np")
    assert "Scratch pad" in alias_text
    assert store.context_for_prompt("notepad.exe").count("Scratch pad") == 1
    # No front app -> no app notes at all.
    none_text = store.context_for_prompt()
    assert "Scratch pad" not in none_text
    assert "Secret chrome note" not in none_text


def test_context_for_prompt_summarizes_large_sections(store: UserDataStore) -> None:
    for i in range(25):
        store.add_bookmark(f"B{i}", f"https://example.com/{i}")
    text = store.context_for_prompt()
    assert "+5 more" in text


def test_context_for_prompt_truncation(store: UserDataStore) -> None:
    for i in range(30):
        store.add_bookmark(
            f"Bookmark number {i}",
            f"https://example.com/very/long/path/{i}",
            [f"alias-{i}"],
        )
    store.set_app_notes("Notepad", ["A note that should only appear when scoped"])
    max_chars = 4000
    full = store.context_for_prompt("Notepad", max_chars=max_chars)
    assert "Bookmark number 0" in full
    assert len(full) <= max_chars

    for limit in (40, 100, 250):
        truncated = store.context_for_prompt("Notepad", max_chars=limit)
        assert len(truncated) <= limit
        assert truncated.endswith("…")

    assert store.context_for_prompt(max_chars=0) == ""
    one = store.context_for_prompt(max_chars=1)
    assert len(one) == 1


# ── corrupt / partial files ─────────────────────────────────────────────


def test_corrupt_file_resets_to_defaults(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    for content in ("{not json", "", "null", "[]", '"string"', "123"):
        path.write_text(content, encoding="utf-8")
        store = UserDataStore(path)
        assert store.snapshot() == DEFAULT_SNAPSHOT
    # A mutation after corruption writes a clean file again.
    store.add_bookmark("Docs", "https://docs.example.com")
    assert json.loads(path.read_text(encoding="utf-8"))["bookmarks"][0]["name"] == "Docs"


def test_invalid_entries_are_dropped_on_load(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    _write_json(
        path,
        {
            "bookmarks": [
                {"name": "Good", "url": "https://good.example.com", "aliases": ["g"]},
                {"name": "BadUrl", "url": "ftp://bad.example.com", "aliases": []},
                {"name": "good", "url": "https://dupe.example.com", "aliases": []},
                "not-a-dict",
                {"name": "", "url": "https://empty.example.com"},
            ],
            "shortcuts": [
                {"phrase": "Good", "keys": "ctrl+g", "description": "d"},
                {"phrase": "BadKeys", "keys": ""},
                {"phrase": "  ", "keys": "ctrl+x"},
            ],
            "apps": [
                {"name": "App", "target": "app.exe", "aliases": ["a"]},
                {"name": "NoTarget"},
            ],
            "app_notes": {
                "Notepad": ["ok", ""],
                "BadNote": ["x" * (MAX_NOTE_LEN + 1)],
                "": ["bad key"],
                "Chrome": "not-a-list",
                "Apps": [f"n{i}" for i in range(MAX_NOTES_PER_APP + 3)],
            },
            "preferences": {
                "good": "value",
                "": "bad key",
                "long": "x" * (MAX_PREF_VALUE_LEN + 1),
                "num": 42,
            },
        },
    )
    store = UserDataStore(path)
    snap = store.snapshot()
    assert [b["name"] for b in snap["bookmarks"]] == ["Good"]
    assert [s["phrase"] for s in snap["shortcuts"]] == ["Good"]
    assert [a["name"] for a in snap["apps"]] == ["App"]
    assert snap["app_notes"] == {"Notepad": ["ok"]}
    assert snap["preferences"] == {"good": "value", "num": "42"}


def test_loaded_sections_enforce_limits(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    _write_json(
        path,
        {
            "bookmarks": [_bookmark(i) for i in range(MAX_ENTRIES + 25)],
            "preferences": {f"k{i}": "v" for i in range(MAX_PREF_KEYS + 5)},
        },
    )
    store = UserDataStore(path)
    assert len(store.snapshot()["bookmarks"]) == MAX_ENTRIES
    assert len(store.snapshot()["preferences"]) == MAX_PREF_KEYS


# ── concurrency & singleton ─────────────────────────────────────────────


def test_threaded_writes_persist_all_entries(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    store = UserDataStore(path)
    barrier = threading.Barrier(4)

    def worker(worker_id: int) -> None:
        barrier.wait()
        for i in range(10):
            store.add_bookmark(
                f"Worker {worker_id} Item {i}", f"https://example.com/{worker_id}/{i}"
            )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(4)))

    total = 4 * 10
    reloaded = UserDataStore(path)
    assert len(reloaded.snapshot()["bookmarks"]) == total
    assert not list(tmp_path.glob("*.tmp"))


def test_singleton_env_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first_path = tmp_path / "first.json"
    monkeypatch.setenv("JARVIS_USERDATA_PATH", str(first_path))
    reset_user_data_store()
    try:
        a = get_user_data_store()
        b = get_user_data_store()
        assert a is b
        assert a.path == first_path
        a.add_bookmark("Docs", "https://docs.example.com")
        second_path = tmp_path / "second.json"
        monkeypatch.setenv("JARVIS_USERDATA_PATH", str(second_path))
        reset_user_data_store()
        c = get_user_data_store()
        assert c is not a
        assert c.path == second_path
        assert c.snapshot()["bookmarks"] == []
    finally:
        reset_user_data_store()
