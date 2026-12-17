"""Hermetic tests for the browser-reuse tool.

Nothing here touches the real clipboard, keyboard or browser: every PowerShell
call is replaced by a fake that returns the JSON the fixed script would have
printed. The tests pin the behaviour the complaint was about — a second search
must land in the window that is already open, a claim of reuse must be proved
by the foreground title, and an unprovable navigation is "unverified", never
"done".
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

import jarvis.tools.win.browser as browser_mod
from jarvis.tools.registry import RiskLevel, ToolRegistry

_TOOL_TIMEOUT_S = 30.0
_URL = "https://www.youtube.com/results?search_query=cats"

# Two reads: the old page title first, then the one the page really loaded.
_POLL_TITLES = ("New Tab - Google Chrome", "cats - YouTube - Google Chrome")


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    browser_mod.register(registry)
    return registry


class _FakeBridge:
    """Canned PowerShell answers, plus a note of what was asked for."""

    def __init__(self) -> None:
        self.browse_calls: list[dict[str, Any]] = []
        self.launch_calls: list[str] = []
        self.title_calls = 0
        self.browse_reply: dict[str, Any] = {
            "ok": True,
            "browser": "chrome",
            "before_title": "New Tab - Google Chrome",
            "after_title": "YouTube - Google Chrome",
            "url": _URL,
        }
        self.titles: list[str] = ["YouTube - Google Chrome"]

    def browse(
        self, url: str, title: str, host: str, *, timeout: float, new_tab: bool = False
    ) -> dict[str, Any]:
        self.browse_calls.append(
            {
                "url": url,
                "title": title,
                "host": host,
                "timeout": timeout,
                "new_tab": new_tab,
            }
        )
        return dict(self.browse_reply)

    def title(self, *, timeout: float) -> str:
        self.title_calls += 1
        if self.titles:
            return self.titles.pop(0)
        return ""

    def launch(self, url: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
        self.launch_calls.append(url)
        return subprocess.CompletedProcess(
            args=["Start-Process"], returncode=0, stdout="", stderr=""
        )


def _install(monkeypatch: pytest.MonkeyPatch, bridge: _FakeBridge) -> _FakeBridge:
    monkeypatch.setattr(browser_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(browser_mod, "_browse_to_window", bridge.browse)
    monkeypatch.setattr(browser_mod, "_foreground_title", bridge.title)
    monkeypatch.setattr(browser_mod, "_launch_url", bridge.launch)
    return bridge


@pytest.mark.parametrize(
    "url",
    [
        "chrome://settings",
        "file:///C:/notes.txt",
        "javascript:alert(1)",
        "mailto:me@example.com",
        "ftp://example.com/file",
        "not a url",
        "",
    ],
)
def test_an_address_that_is_not_a_web_page_is_refused(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())

    result = _registry().execute("browse_to", {"url": url})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_url"
    assert result.message
    # Nothing ran: no script, no launch, no keystroke.
    assert bridge.browse_calls == []
    assert bridge.launch_calls == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gmail.com", "https://gmail.com"),
        ("www.google.com/search?q=cats", "https://www.google.com/search?q=cats"),
        ("youtube.com/results?search_query=cats", "https://youtube.com/results?search_query=cats"),
        (
            "mail.google.com/mail/u/0/#inbox",
            "https://mail.google.com/mail/u/0/#inbox",
        ),
        (
            "https://mail.google.com/mail/u/0/#inbox",
            "https://mail.google.com/mail/u/0/#inbox",
        ),
        ("HTTPS://Example.COM/Path", "https://Example.COM/Path"),
        ("example.com:8443/x", "https://example.com:8443/x"),
        ("localhost:3000/demo", "http://localhost:3000/demo"),
    ],
)
def test_bare_domains_and_addresses_are_normalized(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: str
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    monkeypatch.setattr(browser_mod, "_VERIFY_TIMEOUT_S", 0.0)
    bridge.browse_reply["url"] = expected

    result = _registry().execute("browse_to", {"url": raw})

    assert result.ok is True
    assert bridge.browse_calls[0]["url"] == expected
    assert result.result["url"] == expected
    # The normalized address is what the browser is told to open, and the
    # fragment/query part survives untouched.
    if "#" in expected:
        assert bridge.browse_calls[0]["url"].endswith("#inbox")


@pytest.mark.parametrize(
    ("raw", "expected_url", "expected_host"),
    [
        (
            "google.com/search?q=best tech news",
            "https://google.com/search?q=best%20tech%20news",
            "google.com",
        ),
        (
            "bing.com/search?q=latest+ai&form=QBLH#results",
            "https://bing.com/search?q=latest+ai&form=QBLH#results",
            "bing.com",
        ),
        (
            "youtube.com/results?search_query=python tutorial",
            "https://youtube.com/results?search_query=python%20tutorial",
            "youtube.com",
        ),
        (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
            "www.youtube.com",
        ),
        ("youtube.com/@TechChannel", "https://youtube.com/@TechChannel", "youtube.com"),
        (
            "google.com/search?q=mail me@example.com",
            "https://google.com/search?q=mail%20me@example.com",
            "google.com",
        ),
        (
            'https://www.google.com/search?q="best laptops"',
            "https://www.google.com/search?q=%22best%20laptops%22",
            "www.google.com",
        ),
        (
            "https://www.instagram.com/p/abc/?igsh=xyz#comments",
            "https://www.instagram.com/p/abc/?igsh=xyz#comments",
            "www.instagram.com",
        ),
    ],
)
def test_search_and_social_addresses_are_normalized(
    raw: str, expected_url: str, expected_host: str
) -> None:
    url, host = browser_mod._normalize_url(raw)

    assert url == expected_url
    assert host == expected_host


def test_gmail_fragment_launches_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    bridge.browse_reply = {"ok": False, "detail": "no_browser_window"}

    result = _registry().execute("browse_to", {"url": "mail.google.com/mail/u/0/#inbox"})

    assert result.ok is True
    assert result.verdict == "done"
    assert bridge.launch_calls == ["https://mail.google.com/mail/u/0/#inbox"]


def test_a_focus_failure_falls_back_to_the_default_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    bridge.browse_reply = {"ok": False, "detail": "focus_failed"}

    result = _registry().execute("browse_to", {"url": _URL})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["reused"] is False
    assert bridge.launch_calls == [_URL]
    assert bridge.title_calls == 0


def test_a_google_page_that_was_already_open_does_not_verify_gmail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    monkeypatch.setattr(browser_mod, "_VERIFY_TIMEOUT_S", 0.0)
    url = "https://mail.google.com/mail/u/0/#inbox"
    bridge.browse_reply["before_title"] = "Google Docs - Google Chrome"
    bridge.titles = ["Google Docs - Google Chrome"]

    result = _registry().execute("browse_to", {"url": url})

    assert result.verdict == "unverified"
    assert result.error_code == "navigation_unverified"


def test_a_found_browser_is_navigated_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install(monkeypatch, _FakeBridge())

    result = _registry().execute("browse_to", {"url": _URL})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["reused"] is True
    assert result.result["verified"] is True
    assert result.result["window_title"] == "YouTube - Google Chrome"
    assert result.message == "Searched youtube.com in the window you already had open."
    assert len(bridge.browse_calls) == 1
    assert bridge.browse_calls[0]["url"] == _URL
    assert bridge.browse_calls[0]["timeout"] == _TOOL_TIMEOUT_S
    assert bridge.launch_calls == []


def test_the_address_travels_on_stdin_not_in_the_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_mod, "_is_windows", lambda: True)
    seen: list[dict[str, Any]] = []

    def fake(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        if script is browser_mod._BROWSE_SCRIPT:
            seen.append({"stdin": stdin_text, "timeout": timeout})
            return {
                "ok": True,
                "browser": "chrome",
                "before_title": "New Tab - Google Chrome",
                "after_title": "YouTube - Google Chrome",
                "url": _URL,
            }
        return {"title": "YouTube - Google Chrome"}

    monkeypatch.setattr(browser_mod, "run_powershell_json", fake)

    result = _registry().execute("browse_to", {"url": _URL, "title": "YouTube"})

    assert result.verdict == "done"
    assert len(seen) == 1
    assert seen[0]["timeout"] == _TOOL_TIMEOUT_S
    payload = json.loads(seen[0]["stdin"] or "{}")
    assert payload == {
        "url": _URL,
        "title": "YouTube",
        "host": "www.youtube.com",
        "new_tab": False,
    }
    # The fixed script never carries the address or the search term itself.
    script = browser_mod._BROWSE_SCRIPT.lower()
    assert _URL.lower() not in script
    assert "search_query" not in script
    assert "cats" not in script


def test_no_browser_window_is_opened_in_a_new_one_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    bridge.browse_reply = {"ok": False, "detail": "no_browser_window"}

    result = _registry().execute("browse_to", {"url": _URL})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["reused"] is False
    assert result.message == "Opened youtube.com in a new window."
    assert bridge.launch_calls == [_URL]
    # No reuse was claimed, so nothing polled a window title.
    assert bridge.title_calls == 0


def test_a_refused_browser_script_is_a_failure_not_a_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    bridge.browse_reply = {"ok": False, "detail": "clipboard_unavailable"}

    result = _registry().execute("browse_to", {"url": _URL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "browser_unavailable"
    assert result.message
    assert bridge.launch_calls == []


def test_reading_the_title_too_late_is_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    monkeypatch.setattr(browser_mod, "_VERIFY_TIMEOUT_S", 0.0)
    bridge.titles = [""]

    result = _registry().execute("browse_to", {"url": _URL})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.error_code == "navigation_unverified"
    assert result.result["reused"] is True
    assert result.message == (
        "I sent the address to youtube.com but could not confirm the page loaded."
    )


def test_the_browser_suffix_alone_never_proves_a_page_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    monkeypatch.setattr(browser_mod, "_VERIFY_TIMEOUT_S", 0.0)
    # "Google Chrome" contains "google"; the guard must ignore the suffix.
    bridge.titles = ["Some other page - Google Chrome"]

    result = _registry().execute("browse_to", {"url": "https://www.google.com/"})

    assert result.verdict == "unverified"
    assert result.error_code == "navigation_unverified"


def test_verification_keeps_polling_until_the_title_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    bridge.titles = list(_POLL_TITLES)

    result = _registry().execute("browse_to", {"url": _URL})

    assert result.verdict == "done"
    assert result.result["window_title"] == _POLL_TITLES[-1]
    assert bridge.title_calls == len(_POLL_TITLES)


def test_reuse_false_launches_without_any_script(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install(monkeypatch, _FakeBridge())

    result = _registry().execute("browse_to", {"url": _URL, "reuse": False})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["reused"] is False
    assert result.message == "Opened youtube.com in a new window."
    assert bridge.browse_calls == []
    assert bridge.launch_calls == [_URL]


def test_a_non_windows_host_is_refused_before_anything_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_mod, "_is_windows", lambda: False)

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        message = "no PowerShell may run off Windows"
        raise AssertionError(message)

    monkeypatch.setattr(browser_mod, "_browse_to_window", fail_if_called)
    monkeypatch.setattr(browser_mod, "_foreground_title", fail_if_called)
    monkeypatch.setattr(browser_mod, "_launch_url", fail_if_called)

    result = _registry().execute("browse_to", {"url": _URL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "unsupported_platform"
    assert result.message == "I can only reuse a browser window on Windows."


def test_an_unexpected_failure_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_mod, "_is_windows", lambda: True)

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        message = "boom"
        raise RuntimeError(message)

    monkeypatch.setattr(browser_mod, "_browse_to_window", explode)

    result = _registry().execute("browse_to", {"url": _URL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "tool_error"
    assert result.message


def test_a_search_url_with_spaces_is_encoded_before_navigation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    title = "best tech news - Google Search - Google Chrome"
    bridge.browse_reply.update({"before_title": "New Tab - Google Chrome", "after_title": title})
    bridge.titles = [title]

    result = _registry().execute("browse_to", {"url": "google.com/search?q=best tech news"})

    assert result.ok is True
    assert result.verdict == "done"
    assert bridge.browse_calls[0]["url"] == ("https://google.com/search?q=best%20tech%20news")
    assert bridge.browse_calls[0]["host"] == "google.com"


def test_a_youtube_handle_with_an_at_sign_is_navigated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    title = "Tech Channel - YouTube - Google Chrome"
    bridge.browse_reply.update({"before_title": "New Tab - Google Chrome", "after_title": title})
    bridge.titles = [title]

    result = _registry().execute("browse_to", {"url": "youtube.com/@TechChannel"})

    assert result.ok is True
    assert result.verdict == "done"
    assert bridge.browse_calls[0]["url"] == "https://youtube.com/@TechChannel"


@pytest.mark.parametrize(
    ("url", "title"),
    [
        (
            "https://www.google.com/search?q=best+tech+news",
            "best tech news - Google Search - Google Chrome",
        ),
        (
            "https://www.bing.com/search?q=best+tech+news",
            # Bing's title does not always contain the word "bing"; the query
            # words are what proves the results page arrived.
            "best tech news - Search - Google Chrome",
        ),
        (
            "https://www.youtube.com/results?search_query=python+tutorial",
            "python tutorial - YouTube - Google Chrome",
        ),
        (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "Rick Astley - Never Gonna Give You Up - YouTube - Google Chrome",
        ),
        ("https://x.com/example", "Home / X - Google Chrome"),
        ("https://www.instagram.com/example/", "Instagram - Google Chrome"),
    ],
)
def test_search_video_and_social_pages_verify_from_the_title(
    monkeypatch: pytest.MonkeyPatch, url: str, title: str
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    bridge.browse_reply.update({"before_title": "New Tab - Google Chrome", "after_title": title})
    bridge.titles = [title]

    result = _registry().execute("browse_to", {"url": url})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["verified"] is True
    assert result.result["window_title"] == title


def test_a_single_letter_host_only_matches_a_whole_word(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install(monkeypatch, _FakeBridge())
    monkeypatch.setattr(browser_mod, "_VERIFY_TIMEOUT_S", 0.0)
    bridge.browse_reply["before_title"] = "New Tab - Google Chrome"
    # "Next" contains an "x" but is not the X home page.
    bridge.titles = ["Next page - Google Chrome"]

    result = _registry().execute("browse_to", {"url": "https://x.com/example"})

    assert result.verdict == "unverified"
    assert result.error_code == "navigation_unverified"


def test_new_tab_is_forwarded_and_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install(monkeypatch, _FakeBridge())

    result = _registry().execute("browse_to", {"url": _URL, "new_tab": True})

    assert result.ok is True
    assert result.verdict == "done"
    assert bridge.browse_calls[0]["new_tab"] is True
    assert result.result["new_tab"] is True
    assert result.message == "Searched youtube.com in a new tab."


def test_new_tab_flag_accepts_a_string_boolean(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install(monkeypatch, _FakeBridge())

    result = _registry().execute("browse_to", {"url": _URL, "new_tab": "true"})

    assert result.ok is True
    assert bridge.browse_calls[0]["new_tab"] is True
    assert result.result["new_tab"] is True


def test_the_fixed_script_opens_a_new_tab_before_the_address_bar() -> None:
    script = browser_mod._BROWSE_SCRIPT

    new_tab_block = script.index("if ($newTab) {")
    ctrl_t = script.index("Down(0x54)", new_tab_block)
    ctrl_l = script.index("Down(0x4C)", ctrl_t)
    assert ctrl_t < ctrl_l


def test_the_fixed_script_keeps_host_matching_generic() -> None:
    script = browser_mod._BROWSE_SCRIPT

    lower = script.lower()
    assert "youtube.com" not in lower
    assert "google.com" not in lower
    assert "bing.com" not in lower
    # Browser names are matched as whole words, so "Operations" is not Opera.
    assert "Get-BrowserName" in script
    assert "$hostPatterns" in script
    assert "$hostLabel" not in script


def test_the_tool_declaration_matches_the_contract() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}

    assert set(definitions) == {"browse_to"}
    definition = definitions["browse_to"]
    assert definition.risk_level == RiskLevel.LEVEL_2
    assert definition.permission_category == "apps:launch"
    assert definition.timeout_s == _TOOL_TIMEOUT_S

    schema = definition.input_schema
    assert schema["required"] == ["url"]
    assert schema["additionalProperties"] is False
    properties = schema["properties"]
    assert properties["url"]["type"] == "string"
    assert properties["title"]["type"] == "string"
    assert properties["reuse"]["type"] == "boolean"
    assert properties["reuse"]["default"] is True
