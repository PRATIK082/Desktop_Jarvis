"""`user_data` tool: expose the user-managed store to the model."""

from __future__ import annotations

from typing import Any, NoReturn

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolResult
from jarvis.userdata.store import (
    SECTIONS,
    UserDataStore,
    get_user_data_store,
    reset_user_data_store,
)

__all__ = [
    "UserDataTool",
    "get_user_data_store",
    "reset_user_data_store",
]

_ACTIONS = ("list", "add", "remove", "update")
_SECTION_SET = frozenset(SECTIONS)
_REMOVE_KEYS = {
    "bookmarks": "name",
    "shortcuts": "phrase",
    "apps": "name",
    "app_notes": "app",
    "preferences": "key",
}


def _invalid(message: str) -> NoReturn:
    raise ValueError(message)


class UserDataTool(Tool):
    """Read and edit the user's saved bookmarks, shortcuts, apps and notes."""

    def __init__(self) -> None:
        super().__init__(
            ToolDefinition(
                id="user_data",
                description=(
                    "Manage the user's own saved data: bookmarks (name, url, aliases), "
                    "keyboard shortcuts (phrase, keys, description), apps (name, target, "
                    "aliases), per-app notes, and preferences. Use it to list data, or "
                    "to add, update, or remove entries when the user asks to remember, "
                    "change, or forget something. Never invent stored data."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(_ACTIONS),
                            "description": "Operation to perform.",
                        },
                        "section": {
                            "type": "string",
                            "enum": list(SECTIONS),
                            "description": "Which user-data section to read or change.",
                        },
                        "name": {
                            "type": "string",
                            "description": (
                                "Entry name for remove (bookmark/app name, shortcut phrase, "
                                "app-notes app, or preference key)."
                            ),
                        },
                        "data": {
                            "type": "object",
                            "description": (
                                "Entry payload: bookmarks {name,url,aliases}; shortcuts "
                                "{phrase,keys,description}; apps {name,target,aliases}; "
                                "app_notes {app,notes:[str]}; preferences {key,value}."
                            ),
                        },
                    },
                    "required": ["action"],
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="user_data",
                timeout_s=10.0,
            )
        )

    def execute(self, args: dict[str, Any]) -> ToolResult:
        try:
            return self._run(args)
        except ValueError as exc:
            return self._fail("user_data_error", str(exc))
        except OSError as exc:
            return self._fail("storage_error", str(exc))

    def _run(self, args: dict[str, Any]) -> ToolResult:
        raw_action = args.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            return self._fail("invalid_arguments", "action is required")
        action = raw_action.strip().lower()
        if action not in _ACTIONS:
            return self._fail(
                "invalid_arguments",
                f"unknown action '{raw_action}'; expected one of {', '.join(_ACTIONS)}",
            )
        section = self._parse_section(args.get("section"))
        store = get_user_data_store()
        if action == "list":
            if section is None:
                return self._list_all(store)
            return self._list_section(store, section)
        return self._mutate(store, action, section, args)

    def _mutate(
        self,
        store: UserDataStore,
        action: str,
        section: str | None,
        args: dict[str, Any],
    ) -> ToolResult:
        if section is None:
            return self._fail("invalid_arguments", f"section is required for '{action}'")
        data = args.get("data")
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return self._fail("invalid_arguments", "data must be an object")
        if action in {"add", "update"}:
            return self._add_or_update(store, section, data, args.get("name"))
        return self._remove(store, section, data, args.get("name"))

    @staticmethod
    def _parse_section(raw: object) -> str | None:
        if raw is None:
            return None
        if not isinstance(raw, str):
            msg = "section must be a string"
            _invalid(msg)
        section = raw.strip().lower()
        if not section:
            return None
        if section not in _SECTION_SET:
            msg = f"unknown section '{raw}'; expected one of {', '.join(SECTIONS)}"
            _invalid(msg)
        return section

    def _list_all(self, store: UserDataStore) -> ToolResult:
        snapshot = store.snapshot()
        message = (
            "User data: "
            f"{len(snapshot['bookmarks'])} bookmarks, "
            f"{len(snapshot['shortcuts'])} shortcuts, "
            f"{len(snapshot['apps'])} apps, "
            f"{len(snapshot['app_notes'])} app-notes entries, "
            f"{len(snapshot['preferences'])} preferences."
        )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=snapshot,
            message=message,
            verdict="done",
        )

    def _list_section(self, store: UserDataStore, section: str) -> ToolResult:
        section_data = store.list_section(section)
        count = len(section_data)
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={section: section_data},
            message=f"{section}: {count} entries.",
            verdict="done",
        )

    def _add_or_update(
        self, store: UserDataStore, section: str, data: dict[str, Any], name: object
    ) -> ToolResult:
        if section == "bookmarks":
            store.add_bookmark(
                self._pick(data, "name", name),
                self._field(data, "url"),
                self._field(data, "aliases"),
            )
            message = "Saved bookmark."
        elif section == "shortcuts":
            store.add_shortcut(
                self._pick(data, "phrase", name),
                self._field(data, "keys"),
                self._field(data, "description", ""),
            )
            message = "Saved shortcut."
        elif section == "apps":
            store.add_app(
                self._pick(data, "name", name),
                self._field(data, "target"),
                self._field(data, "aliases"),
            )
            message = "Saved app."
        elif section == "app_notes":
            store.set_app_notes(
                self._pick(data, "app", name),
                self._field(data, "notes"),
            )
            message = "Saved app notes."
        else:
            store.set_preference(
                self._pick(data, "key", name),
                self._field(data, "value"),
            )
            message = "Saved preference."
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=store.snapshot(),
            message=message,
            verdict="done",
        )

    def _remove(
        self, store: UserDataStore, section: str, data: dict[str, Any], name: object
    ) -> ToolResult:
        key_field = _REMOVE_KEYS[section]
        target = self._pick(data, key_field, name)
        if not isinstance(target, str) or not target.strip():
            return self._fail(
                "invalid_arguments",
                f"{key_field} is required to remove from {section}",
            )
        removed = self._remove_from_section(store, section, target)
        if not removed:
            return self._fail(
                "not_found",
                f"no {section} entry matching '{target.strip()}' is saved",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=store.snapshot(),
            message=f"Removed from {section}: {target.strip()}.",
            verdict="done",
        )

    @staticmethod
    def _remove_from_section(store: UserDataStore, section: str, target: str) -> bool:
        if section == "bookmarks":
            return store.remove_bookmark(target)
        if section == "shortcuts":
            return store.remove_shortcut(target)
        if section == "apps":
            return store.remove_app(target)
        if section == "app_notes":
            return store.remove_app_notes(target)
        return store.remove_preference(target)

    @staticmethod
    def _pick(data: dict[str, Any], preferred: str, fallback: object) -> Any:
        value = data.get(preferred)
        if value is None and fallback is not None:
            return fallback
        return value

    @staticmethod
    def _field(data: dict[str, Any], key: str, default: object = None) -> Any:
        return data.get(key, default)

    def _fail(self, error_code: str, message: str) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=False,
            error_code=error_code,
            message=message,
            verdict="failed",
        )
