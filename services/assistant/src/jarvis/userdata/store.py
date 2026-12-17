"""User-managed data store: bookmarks, shortcuts, apps, app notes and preferences.

The store is a small JSON document with strict validation limits, atomic
writes and a re-entrant lock so concurrent callers cannot corrupt the file.
Missing or corrupt files fall back to empty defaults without crashing.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlparse

SECTIONS: tuple[str, ...] = (
    "bookmarks",
    "shortcuts",
    "apps",
    "app_notes",
    "preferences",
)

MAX_ENTRIES = 200  # per bookmarks / shortcuts / apps section
MAX_NAME_LEN = 120
MAX_ALIASES = 20
MAX_ALIAS_LEN = 80
MAX_SHORTCUT_KEYS_LEN = 80
MAX_DESCRIPTION_LEN = 500
MAX_TARGET_LEN = 500
MAX_URL_LEN = 2048
MAX_NOTE_APPS = 10
MAX_NOTES_PER_APP = 5
MAX_NOTE_LEN = 200
MAX_APP_NAME_LEN = 256
MAX_PREF_KEYS = 100
MAX_PREF_KEY_LEN = 80
MAX_PREF_VALUE_LEN = 500

_VALID_URL_SCHEMES = frozenset({"http", "https", "mailto"})

_ACTIONS = frozenset(
    {
        "add_bookmark",
        "remove_bookmark",
        "add_shortcut",
        "remove_shortcut",
        "add_app",
        "remove_app",
        "set_app_notes",
        "remove_app_notes",
        "set_preference",
        "remove_preference",
    }
)


# ── validation helpers ──────────────────────────────────────────────────


def _invalid(message: str) -> NoReturn:
    raise ValueError(message)


def _clean_text(value: object, label: str, max_len: int) -> str:
    if not isinstance(value, str):
        msg = f"{label} must be a string"
        _invalid(msg)
    text = value.strip()
    if not text:
        msg = f"{label} must not be empty"
        raise ValueError(msg)
    if len(text) > max_len:
        msg = f"{label} must be at most {max_len} characters"
        raise ValueError(msg)
    return text


def _clean_optional_text(value: object, label: str, max_len: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        msg = f"{label} must be a string"
        _invalid(msg)
    text = value.strip()
    if len(text) > max_len:
        msg = f"{label} must be at most {max_len} characters"
        raise ValueError(msg)
    return text


def _clean_url(value: object) -> str:
    url = _clean_text(value, "url", MAX_URL_LEN)
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in _VALID_URL_SCHEMES:
        msg = "url scheme must be http, https, or mailto"
        raise ValueError(msg)
    if scheme in {"http", "https"} and not parsed.netloc:
        msg = "url must include a host"
        raise ValueError(msg)
    if scheme == "mailto" and not parsed.path:
        msg = "mailto url must include an address"
        raise ValueError(msg)
    return url


def _clean_aliases(aliases: object) -> list[str]:
    if aliases is None:
        return []
    if not isinstance(aliases, (list, tuple)):
        msg = "aliases must be a list of strings"
        _invalid(msg)
    result: list[str] = []
    seen: set[str] = set()
    for item in aliases:
        if not isinstance(item, str):
            msg = "each alias must be a string"
            _invalid(msg)
        alias = item.strip()
        if not alias:
            continue
        if len(alias) > MAX_ALIAS_LEN:
            msg = f"each alias must be at most {MAX_ALIAS_LEN} characters"
            raise ValueError(msg)
        key = alias.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(alias)
    if len(result) > MAX_ALIASES:
        msg = f"aliases are limited to {MAX_ALIASES} per entry"
        raise ValueError(msg)
    return result


def _clean_notes(notes: object) -> list[str]:
    if not isinstance(notes, (list, tuple)):
        msg = "notes must be a list of strings"
        _invalid(msg)
    cleaned: list[str] = []
    for item in notes:
        if not isinstance(item, str):
            msg = "each note must be a string"
            _invalid(msg)
        note = item.strip()
        if not note:
            continue
        if len(note) > MAX_NOTE_LEN:
            msg = f"each note must be at most {MAX_NOTE_LEN} characters"
            raise ValueError(msg)
        cleaned.append(note)
    if len(cleaned) > MAX_NOTES_PER_APP:
        msg = f"each app may have at most {MAX_NOTES_PER_APP} notes"
        raise ValueError(msg)
    return cleaned


def _clean_pref_value(value: object) -> str:
    text = "" if value is None else str(value)
    text = text.strip()
    if len(text) > MAX_PREF_VALUE_LEN:
        msg = f"preference value must be at most {MAX_PREF_VALUE_LEN} characters"
        raise ValueError(msg)
    return text


def _normalize_bookmark(name: object, url: object, aliases: object) -> dict[str, Any]:
    return {
        "name": _clean_text(name, "bookmark name", MAX_NAME_LEN),
        "url": _clean_url(url),
        "aliases": _clean_aliases(aliases),
    }


def _normalize_shortcut(
    phrase: object, keys: object, description: object = ""
) -> dict[str, Any]:
    return {
        "phrase": _clean_text(phrase, "shortcut phrase", MAX_NAME_LEN),
        "keys": _clean_text(keys, "shortcut keys", MAX_SHORTCUT_KEYS_LEN),
        "description": _clean_optional_text(
            description, "shortcut description", MAX_DESCRIPTION_LEN
        ),
    }


def _normalize_app(name: object, target: object, aliases: object) -> dict[str, Any]:
    return {
        "name": _clean_text(name, "app name", MAX_NAME_LEN),
        "target": _clean_text(target, "app target", MAX_TARGET_LEN),
        "aliases": _clean_aliases(aliases),
    }


# ── load-time sanitizers ────────────────────────────────────────────────


def _sanitize_bookmarks(raw: object) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return result
    for item in raw:
        if len(result) >= MAX_ENTRIES:
            break
        if not isinstance(item, dict):
            continue
        try:
            entry = _normalize_bookmark(item.get("name"), item.get("url"), item.get("aliases"))
        except ValueError:
            continue
        if any(existing["name"].lower() == entry["name"].lower() for existing in result):
            continue
        result.append(entry)
    return result


def _sanitize_shortcuts(raw: object) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return result
    for item in raw:
        if len(result) >= MAX_ENTRIES:
            break
        if not isinstance(item, dict):
            continue
        try:
            entry = _normalize_shortcut(
                item.get("phrase"), item.get("keys"), item.get("description", "")
            )
        except ValueError:
            continue
        if any(existing["phrase"].lower() == entry["phrase"].lower() for existing in result):
            continue
        result.append(entry)
    return result


def _sanitize_apps(raw: object) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return result
    for item in raw:
        if len(result) >= MAX_ENTRIES:
            break
        if not isinstance(item, dict):
            continue
        try:
            entry = _normalize_app(item.get("name"), item.get("target"), item.get("aliases"))
        except ValueError:
            continue
        if any(existing["name"].lower() == entry["name"].lower() for existing in result):
            continue
        result.append(entry)
    return result


def _sanitize_app_notes(raw: object) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    if not isinstance(raw, dict):
        return result
    seen: set[str] = set()
    for app, notes in raw.items():
        if len(result) >= MAX_NOTE_APPS:
            break
        try:
            clean_app = _clean_text(app, "app name", MAX_APP_NAME_LEN)
            clean_notes = _clean_notes(notes)
        except ValueError:
            continue
        key = clean_app.lower()
        if key in seen:
            continue
        seen.add(key)
        result[clean_app] = clean_notes
    return result


def _sanitize_preferences(raw: object) -> dict[str, str]:
    result: dict[str, str] = {}
    if not isinstance(raw, dict):
        return result
    for key, value in raw.items():
        if len(result) >= MAX_PREF_KEYS:
            break
        try:
            clean_key = _clean_text(key, "preference key", MAX_PREF_KEY_LEN)
            clean_value = _clean_pref_value(value)
        except ValueError:
            continue
        if clean_key in result:
            continue
        result[clean_key] = clean_value
    return result


def _one_line(text: str) -> str:
    return " ".join(text.split())


# ── store ───────────────────────────────────────────────────────────────


class UserDataStore:
    """Thread-safe, atomically persisted store for user-managed data."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        self._path = self._resolve_path(path)
        self._bookmarks: list[dict[str, Any]] = []
        self._shortcuts: list[dict[str, Any]] = []
        self._apps: list[dict[str, Any]] = []
        self._app_notes: dict[str, list[str]] = {}
        self._preferences: dict[str, str] = {}
        self._load()

    @staticmethod
    def _resolve_path(path: str | Path | None) -> Path:
        if path is not None:
            return Path(path).expanduser()
        env_path = os.environ.get("JARVIS_USERDATA_PATH", "").strip()
        if env_path:
            return Path(env_path).expanduser()
        return Path.home() / ".jarvis" / "userdata.json"

    @property
    def path(self) -> Path:
        return self._path

    # ── persistence ─────────────────────────────────────────────────────

    def _load(self) -> None:
        try:
            if not self._path.is_file():
                return
            raw_text = self._path.read_text(encoding="utf-8")
            raw: object = json.loads(raw_text)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        self._bookmarks = _sanitize_bookmarks(raw.get("bookmarks"))
        self._shortcuts = _sanitize_shortcuts(raw.get("shortcuts"))
        self._apps = _sanitize_apps(raw.get("apps"))
        self._app_notes = _sanitize_app_notes(raw.get("app_notes"))
        self._preferences = _sanitize_preferences(raw.get("preferences"))

    def _payload(self) -> dict[str, Any]:
        return {
            "bookmarks": copy.deepcopy(self._bookmarks),
            "shortcuts": copy.deepcopy(self._shortcuts),
            "apps": copy.deepcopy(self._apps),
            "app_notes": {key: list(notes) for key, notes in self._app_notes.items()},
            "preferences": dict(self._preferences),
        }

    def _save(self) -> None:
        """Atomically write the current state; callers hold ``_lock``."""
        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(self._payload(), ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix=".userdata_", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._path)
        except BaseException:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise

    # ── reads ───────────────────────────────────────────────────────────

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._payload()

    def list_section(self, section: str) -> list[Any] | dict[str, Any]:
        if not isinstance(section, str):
            msg = "section must be a string"
            _invalid(msg)
        key = section.strip().lower()
        with self._lock:
            if key == "bookmarks":
                return copy.deepcopy(self._bookmarks)
            if key == "shortcuts":
                return copy.deepcopy(self._shortcuts)
            if key == "apps":
                return copy.deepcopy(self._apps)
            if key == "app_notes":
                return {name: list(notes) for name, notes in self._app_notes.items()}
            if key == "preferences":
                return dict(self._preferences)
        msg = f"unknown section '{section}'; expected one of {', '.join(SECTIONS)}"
        raise ValueError(msg)

    # ── bookmarks ───────────────────────────────────────────────────────

    def add_bookmark(
        self, name: str, url: str, aliases: list[str] | None = None
    ) -> dict[str, Any]:
        entry = _normalize_bookmark(name, url, aliases)
        with self._lock:
            existing = self._find_entry(self._bookmarks, "name", entry["name"])
            if existing is not None:
                existing.update(entry)
                saved = existing
            else:
                if len(self._bookmarks) >= MAX_ENTRIES:
                    msg = f"bookmarks are limited to {MAX_ENTRIES} entries"
                    raise ValueError(msg)
                self._bookmarks.append(entry)
                saved = entry
            self._save()
            return copy.deepcopy(saved)

    def remove_bookmark(self, name: str) -> bool:
        clean_name = _clean_text(name, "bookmark name", MAX_NAME_LEN)
        with self._lock:
            return self._remove_entry(self._bookmarks, "name", clean_name)

    def resolve_bookmark(self, name: str) -> dict[str, Any] | None:
        return self._resolve(self._bookmarks, "name", name)

    # ── shortcuts ───────────────────────────────────────────────────────

    def add_shortcut(
        self, phrase: str, keys: str, description: str = ""
    ) -> dict[str, Any]:
        entry = _normalize_shortcut(phrase, keys, description)
        with self._lock:
            existing = self._find_entry(self._shortcuts, "phrase", entry["phrase"])
            if existing is not None:
                existing.update(entry)
                saved = existing
            else:
                if len(self._shortcuts) >= MAX_ENTRIES:
                    msg = f"shortcuts are limited to {MAX_ENTRIES} entries"
                    raise ValueError(msg)
                self._shortcuts.append(entry)
                saved = entry
            self._save()
            return copy.deepcopy(saved)

    def remove_shortcut(self, phrase: str) -> bool:
        clean_phrase = _clean_text(phrase, "shortcut phrase", MAX_NAME_LEN)
        with self._lock:
            return self._remove_entry(self._shortcuts, "phrase", clean_phrase)

    def resolve_shortcut(self, phrase: str) -> dict[str, Any] | None:
        return self._resolve(self._shortcuts, "phrase", phrase, aliases_field=None)

    # ── apps ────────────────────────────────────────────────────────────

    def add_app(
        self, name: str, target: str, aliases: list[str] | None = None
    ) -> dict[str, Any]:
        entry = _normalize_app(name, target, aliases)
        with self._lock:
            existing = self._find_entry(self._apps, "name", entry["name"])
            if existing is not None:
                existing.update(entry)
                saved = existing
            else:
                if len(self._apps) >= MAX_ENTRIES:
                    msg = f"apps are limited to {MAX_ENTRIES} entries"
                    raise ValueError(msg)
                self._apps.append(entry)
                saved = entry
            self._save()
            return copy.deepcopy(saved)

    def remove_app(self, name: str) -> bool:
        clean_name = _clean_text(name, "app name", MAX_NAME_LEN)
        with self._lock:
            return self._remove_entry(self._apps, "name", clean_name)

    def resolve_app(self, name: str) -> dict[str, Any] | None:
        return self._resolve(self._apps, "name", name)

    # ── app notes ───────────────────────────────────────────────────────

    def _find_note_key(self, app: str) -> str | None:
        """Find the stored app-notes key case-insensitively (lock held)."""
        query = app.strip().lower()
        if not query:
            return None
        candidates = [query]
        stem = Path(query).stem
        if stem and stem != query:
            candidates.append(stem)
        for existing in self._app_notes:
            if existing.lower() in candidates:
                return existing
        resolved = self._resolve(self._apps, "name", app)
        if resolved is not None:
            resolved_name = str(resolved.get("name", "")).lower()
            for existing in self._app_notes:
                if existing.lower() == resolved_name:
                    return existing
        return None

    def set_app_notes(self, app: str, notes: list[str]) -> list[str]:
        clean_app = _clean_text(app, "app name", MAX_APP_NAME_LEN)
        clean_notes = _clean_notes(notes)
        with self._lock:
            key = self._find_note_key(clean_app) or clean_app
            if key not in self._app_notes and len(self._app_notes) >= MAX_NOTE_APPS:
                msg = f"app notes are limited to {MAX_NOTE_APPS} apps"
                raise ValueError(msg)
            self._app_notes[key] = clean_notes
            self._save()
            return list(clean_notes)

    def remove_app_notes(self, app: str) -> bool:
        clean_app = _clean_text(app, "app name", MAX_APP_NAME_LEN)
        with self._lock:
            key = self._find_note_key(clean_app)
            if key is None:
                return False
            del self._app_notes[key]
            self._save()
            return True

    def app_notes_for(self, app: str | None) -> list[str]:
        if not isinstance(app, str) or not app.strip():
            return []
        with self._lock:
            key = self._find_note_key(app)
            if key is None:
                return []
            return list(self._app_notes[key])

    # ── preferences ─────────────────────────────────────────────────────

    def set_preference(self, key: str, value: object) -> str:
        clean_key = _clean_text(key, "preference key", MAX_PREF_KEY_LEN)
        clean_value = _clean_pref_value(value)
        with self._lock:
            if clean_key not in self._preferences and len(self._preferences) >= MAX_PREF_KEYS:
                msg = f"preferences are limited to {MAX_PREF_KEYS} keys"
                raise ValueError(msg)
            self._preferences[clean_key] = clean_value
            self._save()
            return clean_value

    def remove_preference(self, key: str) -> bool:
        clean_key = _clean_text(key, "preference key", MAX_PREF_KEY_LEN)
        with self._lock:
            if clean_key not in self._preferences:
                return False
            del self._preferences[clean_key]
            self._save()
            return True

    # ── shared entry helpers ────────────────────────────────────────────

    @staticmethod
    def _find_entry(
        entries: list[dict[str, Any]], field: str, value: str
    ) -> dict[str, Any] | None:
        needle = value.lower()
        for entry in entries:
            if str(entry.get(field, "")).lower() == needle:
                return entry
        return None

    def _remove_entry(self, entries: list[dict[str, Any]], field: str, value: str) -> bool:
        needle = value.lower()
        for index, entry in enumerate(entries):
            if str(entry.get(field, "")).lower() == needle:
                entries.pop(index)
                self._save()
                return True
        return False

    def _resolve(
        self,
        entries: list[dict[str, Any]],
        field: str,
        value: str,
        *,
        aliases_field: str | None = "aliases",
    ) -> dict[str, Any] | None:
        if not isinstance(value, str):
            return None
        query = value.strip().lower()
        if not query:
            return None
        with self._lock:
            for entry in entries:
                if str(entry.get(field, "")).lower() == query:
                    return copy.deepcopy(entry)
                if aliases_field is not None:
                    aliases = entry.get(aliases_field) or []
                    if any(str(alias).lower() == query for alias in aliases):
                        return copy.deepcopy(entry)
        return None

    # ── actions ─────────────────────────────────────────────────────────

    def apply_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(action, str):
            msg = "action must be a string"
            _invalid(msg)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            msg = "payload must be an object"
            _invalid(msg)
        name = action.strip().lower()
        if name not in _ACTIONS:
            msg = f"unknown action '{action}'"
            raise ValueError(msg)
        self._apply_action(name, payload)
        return self.snapshot()

    @staticmethod
    def _field(payload: dict[str, Any], key: str, default: object = None) -> Any:
        return payload.get(key, default)

    def _apply_action(self, name: str, payload: dict[str, Any]) -> None:
        if name == "add_bookmark":
            self.add_bookmark(
                self._field(payload, "name"),
                self._field(payload, "url"),
                self._field(payload, "aliases"),
            )
        elif name == "remove_bookmark":
            self._require_removed(
                self.remove_bookmark(self._field(payload, "name")),
                "bookmark",
                self._field(payload, "name"),
            )
        elif name == "add_shortcut":
            self.add_shortcut(
                self._field(payload, "phrase"),
                self._field(payload, "keys"),
                self._field(payload, "description", ""),
            )
        elif name == "remove_shortcut":
            self._require_removed(
                self.remove_shortcut(self._field(payload, "phrase")),
                "shortcut",
                self._field(payload, "phrase"),
            )
        elif name == "add_app":
            self.add_app(
                self._field(payload, "name"),
                self._field(payload, "target"),
                self._field(payload, "aliases"),
            )
        elif name == "remove_app":
            self._require_removed(
                self.remove_app(self._field(payload, "name")),
                "app",
                self._field(payload, "name"),
            )
        elif name == "set_app_notes":
            self.set_app_notes(self._field(payload, "app"), self._field(payload, "notes"))
        elif name == "remove_app_notes":
            self._require_removed(
                self.remove_app_notes(self._field(payload, "app")),
                "app",
                self._field(payload, "app"),
            )
        elif name == "set_preference":
            self.set_preference(self._field(payload, "key"), self._field(payload, "value"))
        elif name == "remove_preference":
            self._require_removed(
                self.remove_preference(self._field(payload, "key")),
                "preference",
                self._field(payload, "key"),
            )

    @staticmethod
    def _require_removed(removed: bool, label: str, target: object) -> None:
        if not removed:
            msg = f"no {label} named '{target}' is saved"
            raise ValueError(msg)

    # ── prompt context ──────────────────────────────────────────────────

    def context_for_prompt(self, front_app: str | None = None, *, max_chars: int = 4000) -> str:
        if max_chars <= 0:
            return ""
        with self._lock:
            lines: list[str] = ["User data (saved by the user; never invent entries):"]
            if self._bookmarks:
                rendered = [
                    self._render_bookmark(entry) for entry in self._bookmarks[:20]
                ]
                lines.append("Bookmarks: " + "; ".join(rendered) + self._more(
                    len(self._bookmarks), 20
                ))
            if self._shortcuts:
                rendered = [
                    self._render_shortcut(entry) for entry in self._shortcuts[:20]
                ]
                lines.append("Shortcuts: " + "; ".join(rendered) + self._more(
                    len(self._shortcuts), 20
                ))
            if self._apps:
                rendered = [self._render_app(entry) for entry in self._apps[:20]]
                lines.append("Apps: " + "; ".join(rendered) + self._more(len(self._apps), 20))
            if self._preferences:
                rendered = [
                    f"{_one_line(key)}={_one_line(value)}"
                    for key, value in list(self._preferences.items())[:20]
                ]
                lines.append("Preferences: " + "; ".join(rendered) + self._more(
                    len(self._preferences), 20
                ))
            if isinstance(front_app, str) and front_app.strip():
                key = self._find_note_key(front_app)
                if key is not None and self._app_notes[key]:
                    notes = "; ".join(_one_line(note) for note in self._app_notes[key])
                    lines.append(f"Notes for {_one_line(key)}: {notes}")
        if len(lines) == 1:
            text = "User data: none saved."
        else:
            text = "\n".join(lines)
        if len(text) <= max_chars:
            return text
        if max_chars == 1:
            return text[:1]
        return text[: max_chars - 1].rstrip() + "…"

    @staticmethod
    def _render_bookmark(entry: dict[str, Any]) -> str:
        aliases = ", ".join(_one_line(a) for a in entry.get("aliases", []))
        suffix = f" (aka {aliases})" if aliases else ""
        name = _one_line(str(entry.get("name", "")))
        url = _one_line(str(entry.get("url", "")))
        return f"{name} <{url}>{suffix}"

    @staticmethod
    def _render_shortcut(entry: dict[str, Any]) -> str:
        description = _one_line(str(entry.get("description", "")))
        suffix = f" ({description})" if description else ""
        return (
            f"\"{_one_line(str(entry.get('phrase', '')))}\" -> "
            f"{_one_line(str(entry.get('keys', '')))}{suffix}"
        )

    @staticmethod
    def _render_app(entry: dict[str, Any]) -> str:
        aliases = ", ".join(_one_line(a) for a in entry.get("aliases", []))
        suffix = f" (aka {aliases})" if aliases else ""
        return (
            f"{_one_line(str(entry.get('name', '')))} -> "
            f"{_one_line(str(entry.get('target', '')))}{suffix}"
        )

    @staticmethod
    def _more(total: int, shown: int) -> str:
        return f"; +{total - shown} more" if total > shown else ""


# ── singleton ───────────────────────────────────────────────────────────

_SINGLETON_LOCK = threading.Lock()
_SINGLETON: dict[str, UserDataStore | None] = {"store": None}


def get_user_data_store() -> UserDataStore:
    """Return the process-wide store (created lazily from env/default path)."""
    store = _SINGLETON["store"]
    if store is None:
        with _SINGLETON_LOCK:
            store = _SINGLETON["store"]
            if store is None:
                store = UserDataStore()
                _SINGLETON["store"] = store
    return store


def reset_user_data_store() -> None:
    """Drop the cached singleton so tests can pick up a new path."""
    with _SINGLETON_LOCK:
        _SINGLETON["store"] = None
