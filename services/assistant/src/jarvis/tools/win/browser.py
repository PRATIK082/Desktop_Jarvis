"""Send an address to the browser window that is already open.

``OpenUrl`` in the registry hands every address to ``webbrowser.open(url,
new=2)``, which always makes a new tab and can spawn a whole new browser
window. So a second spoken search landed somewhere else and the page the user
was looking at was left behind. This module navigates the window that is
already on screen instead: focus it, Ctrl+L, paste the address, Enter.

The shape matches the rest of the Windows action layer:

* Every tool is one fixed PowerShell program. The URL and the window title are
  *values* that arrive as JSON on stdin, never script text.
* User32 is reached through ``Add-Type``/P/Invoke, the same way
  ``win.windows`` and ``win.input`` do it.
* Verification is honest. A keystroke is fire-and-forget, so the verdict is
  only ``done`` when the foreground window title proves the page loaded; if the
  title never changes the answer is ``unverified``, not success.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Sequence
from typing import Any, Literal
from urllib.parse import quote, unquote_plus, urlsplit

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult
from jarvis.tools.win.common import PowerShellError, ps_quote, run_powershell, run_powershell_json

_Verdict = Literal["done", "unverified", "failed", "ask", "started"]

# The tool budget is 30 s; the browse script needs a couple of seconds for the
# focus, the keystrokes and the page load, and verification gets a further 6 s.
_READ_TIMEOUT_S = 8.0
_LAUNCH_TIMEOUT_S = 15.0

# How long a page gets to show its title before we stop believing it loaded.
_VERIFY_TIMEOUT_S = 6.0
_VERIFY_POLL_S = 0.4

# A window title that contains one of these is a browser as far as we care.
_BROWSER_NAMES = ("chrome", "edge", "firefox", "brave", "opera", "vivaldi")

# A URL query can repeat a word forever; a handful of tokens is plenty.
_MAX_QUERY_TOKENS = 8

# Query words shorter than this ("in", "to") prove too little; host labels such
# as "x" in x.com are kept but must match a whole word.
_MIN_QUERY_TOKEN_LENGTH = 2
_SHORT_TOKEN_LENGTH = 2

# The script's own words for "there was no browser window to navigate".
_DETAIL_NO_WINDOW = "no_browser_window"
_DETAIL_FOCUS_FAILED = "focus_failed"

# The bridge can fail as PowerShellError, a subprocess timeout, or an OSError
# when the host refuses to start PowerShell at all.
_BRIDGE_ERRORS = (PowerShellError, subprocess.SubprocessError, OSError)


# ── fixed PowerShell programs (never model-provided code) ────────────────


# Enumerate visible windows exactly like win/windows.py, then pick a browser,
# focus it and drive the address bar through real key events.
_BROWSE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'

if (-not ('JarvisBrowserApi' -as [type])) {
Add-Type -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public class JarvisBrowserApi
{
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool IsIconic(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int cmdShow);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder text, int count);

    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    private static extern bool BringWindowToTop(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern IntPtr SetActiveWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);

    [DllImport("kernel32.dll")]
    private static extern uint GetCurrentThreadId();

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);

    [DllImport("user32.dll")]
    private static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);

    [DllImport("user32.dll")]
    private static extern uint MapVirtualKey(uint code, uint mapType);

    public static string TitleOf(IntPtr hWnd)
    {
        StringBuilder buffer = new StringBuilder(1024);
        GetWindowTextW(hWnd, buffer, buffer.Capacity);
        return buffer.ToString();
    }

    public static string ProcessNameOf(IntPtr hWnd)
    {
        try
        {
            uint processId;
            GetWindowThreadProcessId(hWnd, out processId);
            if (processId == 0) { return string.Empty; }
            return System.Diagnostics.Process.GetProcessById((int)processId).ProcessName;
        }
        catch
        {
            return string.Empty;
        }
    }

    public static bool FocusWindow(IntPtr hWnd)
    {
        if (hWnd == IntPtr.Zero) { return false; }
        if (IsIconic(hWnd)) { ShowWindow(hWnd, 9); }
        if (GetForegroundWindow() == hWnd) { return true; }
        uint ignored;
        uint fgThread = GetWindowThreadProcessId(GetForegroundWindow(), out ignored);
        uint targetThread = GetWindowThreadProcessId(hWnd, out ignored);
        uint currentThread = GetCurrentThreadId();
        bool attachedFg = false;
        bool attachedTarget = false;
        try
        {
            if (fgThread != 0 && fgThread != currentThread)
            {
                attachedFg = AttachThreadInput(currentThread, fgThread, true);
            }
            if (targetThread != 0 && targetThread != currentThread && targetThread != fgThread)
            {
                attachedTarget = AttachThreadInput(currentThread, targetThread, true);
            }
            ShowWindow(hWnd, 9);
            BringWindowToTop(hWnd);
            SetForegroundWindow(hWnd);
            SetActiveWindow(hWnd);
        }
        finally
        {
            if (attachedTarget) { AttachThreadInput(currentThread, targetThread, false); }
            if (attachedFg) { AttachThreadInput(currentThread, fgThread, false); }
        }
        return GetForegroundWindow() == hWnd;
    }

    public static IntPtr[] VisibleWindows()
    {
        List<IntPtr> handles = new List<IntPtr>();
        EnumWindows(delegate(IntPtr hWnd, IntPtr lParam)
        {
            if (IsWindowVisible(hWnd) && TitleOf(hWnd).Length > 0)
            {
                handles.Add(hWnd);
            }
            return true;
        }, IntPtr.Zero);
        return handles.ToArray();
    }

    public static void Down(int vk) { Press(vk, false); }

    public static void Up(int vk) { Press(vk, true); }

    private static void Press(int vk, bool up)
    {
        uint flags = up ? 0x0002u : 0u;
        keybd_event((byte)vk, (byte)MapVirtualKey((uint)vk, 0u), flags, UIntPtr.Zero);
    }
}
"@
}

$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$url = [string]$payload.url
$titleNeedle = ([string]$payload.title).Trim().ToLowerInvariant()
$hostNeedle = ([string]$payload.host).Trim().ToLowerInvariant()
$newTab = [bool]$payload.new_tab
$browserNeedles = @('chrome', 'edge', 'firefox', 'brave', 'opera', 'vivaldi')
$browserProcesses = @('chrome', 'msedge', 'firefox', 'brave', 'opera', 'vivaldi')

# A page title rarely shows the full host ("Inbox - Gmail" for a mail host),
# so match against the host, its un-prefixed form and its meaningful labels.
$hostNeedles = @()
$hostPatterns = @()
if ($hostNeedle.Length -gt 0) {
    $hostNeedles += $hostNeedle
    $displayHost = $hostNeedle
    if ($displayHost.StartsWith('www.')) { $displayHost = $displayHost.Substring(4) }
    if ($displayHost.Length -gt 0 -and ($hostNeedles -notcontains $displayHost)) {
        $hostNeedles += $displayHost
    }
    $labels = $displayHost.Split('.')
    if ($labels.Length -gt 1) {
        for ($i = 0; $i -lt ($labels.Length - 1); $i++) {
            $label = $labels[$i]
            if ($label.Length -eq 0) { continue }
            if ($label.Length -ge 3) {
                if ($hostNeedles -notcontains $label) { $hostNeedles += $label }
            } else {
                $pattern = '(^|[^a-z0-9])' + [regex]::Escape($label) + '([^a-z0-9]|$)'
                if ($hostPatterns -notcontains $pattern) { $hostPatterns += $pattern }
            }
        }
    }
}

function Test-HostMatch([string]$text) {
    $lower = $text.ToLowerInvariant()
    foreach ($needle in $hostNeedles) {
        if ($lower.Contains($needle)) { return $true }
    }
    foreach ($pattern in $hostPatterns) {
        if ($lower -match $pattern) { return $true }
    }
    return $false
}

function Get-BrowserName([string]$text) {
    $lower = $text.ToLowerInvariant()
    foreach ($needle in $browserNeedles) {
        $pattern = '(^|[^a-z0-9])' + [regex]::Escape($needle) + '([^a-z0-9]|$)'
        if ($lower -match $pattern) { return $needle }
    }
    return ''
}

function Get-BrowserProcessName([string]$name) {
    $lower = $name.Trim().ToLowerInvariant()
    if ($browserProcesses -contains $lower) { return $lower }
    return ''
}

# EnumWindows returns windows in z-order, so the first candidate is the topmost
# one: for a person that is the browser they used most recently. A window only
# counts as a browser when its process or title proves it, so a title filter
# can never send keystrokes to an unrelated app that happens to share a word.
$candidates = @()
foreach ($handle in [JarvisBrowserApi]::VisibleWindows()) {
    $windowTitle = [JarvisBrowserApi]::TitleOf($handle)
    $processName = [JarvisBrowserApi]::ProcessNameOf($handle)
    $name = Get-BrowserProcessName $processName
    if ($name.Length -eq 0) { $name = Get-BrowserName $windowTitle }
    if ($name.Length -eq 0) { continue }
    if ($titleNeedle.Length -gt 0) {
        if (-not $windowTitle.ToLowerInvariant().Contains($titleNeedle)) { continue }
    }
    $candidates += [pscustomobject]@{
        handle = $handle
        title = $windowTitle
        browser = $name
        process = $processName
    }
}

if ($candidates.Count -eq 0) {
    [ordered]@{
        ok = $false
        detail = 'no_browser_window'
        browser = ''
        before_title = ''
        after_title = ''
        url = $url
    } | ConvertTo-Json -Compress
    exit 0
}

# A window already showing the host is the one the user means; otherwise the
# topmost candidate wins.
$picked = $null
foreach ($candidate in $candidates) {
    if (Test-HostMatch ([string]$candidate.title)) {
        $picked = $candidate
        break
    }
}
if ($null -eq $picked) { $picked = $candidates[0] }

# The clipboard must hold the address before a single key is pressed: a paste
# of the previous address would be worse than doing nothing.
$clipboardOk = $false
for ($attempt = 0; $attempt -lt 3; $attempt++) {
    try {
        Set-Clipboard -Value $url
        $clipboardOk = $true
        break
    } catch {
        Start-Sleep -Milliseconds 100
    }
}
if (-not $clipboardOk) {
    [ordered]@{
        ok = $false
        detail = 'clipboard_unavailable'
        browser = [string]$picked.browser
        before_title = [string]$picked.title
        after_title = [string]$picked.title
        url = $url
    } | ConvertTo-Json -Compress
    exit 0
}

$beforeTitle = [string]$picked.title
$windowHandle = [IntPtr]$picked.handle
if ([JarvisBrowserApi]::IsIconic($windowHandle)) {
    # SW_RESTORE: a minimised window ignores keystrokes.
    [void][JarvisBrowserApi]::ShowWindow($windowHandle, 9)
}
$focused = [JarvisBrowserApi]::FocusWindow($windowHandle)
if (-not $focused) {
    Start-Sleep -Milliseconds 120
    $focused = [JarvisBrowserApi]::FocusWindow($windowHandle)
}
if (-not $focused) {
    # Never type into whatever happens to be in front: report the failure.
    [ordered]@{
        ok = $false
        detail = 'focus_failed'
        browser = [string]$picked.browser
        before_title = $beforeTitle
        after_title = [JarvisBrowserApi]::TitleOf($windowHandle)
        url = $url
    } | ConvertTo-Json -Compress
    exit 0
}
Start-Sleep -Milliseconds 250

# Ctrl+T first when a new tab was asked for: "open a new tab and search for X"
# must not throw away the page the user was reading.
if ($newTab) {
    [JarvisBrowserApi]::Down(0x11)
    [JarvisBrowserApi]::Down(0x54)
    [JarvisBrowserApi]::Up(0x54)
    [JarvisBrowserApi]::Up(0x11)
    Start-Sleep -Milliseconds 300
}

# Ctrl+L: focus the address bar of the window the user already has open.
[JarvisBrowserApi]::Down(0x11)
[JarvisBrowserApi]::Down(0x4C)
[JarvisBrowserApi]::Up(0x4C)
[JarvisBrowserApi]::Up(0x11)
Start-Sleep -Milliseconds 150

# Ctrl+V: paste the new address into this same tab.
[JarvisBrowserApi]::Down(0x11)
[JarvisBrowserApi]::Down(0x56)
[JarvisBrowserApi]::Up(0x56)
[JarvisBrowserApi]::Up(0x11)
Start-Sleep -Milliseconds 120

# Enter: go there.
[JarvisBrowserApi]::Down(0x0D)
[JarvisBrowserApi]::Up(0x0D)
Start-Sleep -Milliseconds 250

[ordered]@{
    ok = $true
    browser = [string]$picked.browser
    before_title = $beforeTitle
    after_title = [JarvisBrowserApi]::TitleOf($windowHandle)
    new_tab = $newTab
    url = $url
} | ConvertTo-Json -Compress
"""


# A read-only probe: the title of whatever is in front, used to check that the
# navigation really happened.
_FOREGROUND_SCRIPT = r"""
$ErrorActionPreference = 'Stop'

if (-not ('JarvisForegroundApi' -as [type])) {
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;

public class JarvisForegroundApi
{
    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder text, int count);

    public static string TitleOf(IntPtr hWnd)
    {
        StringBuilder buffer = new StringBuilder(1024);
        GetWindowTextW(hWnd, buffer, buffer.Capacity);
        return buffer.ToString();
    }
}
"@
}

$handle = [JarvisForegroundApi]::GetForegroundWindow()
$title = ''
if ($handle -ne [IntPtr]::Zero) {
    $title = [JarvisForegroundApi]::TitleOf($handle)
}
[ordered]@{
    title = $title
    handle = [string]$handle
} | ConvertTo-Json -Compress
"""


# ── validation and small helpers ────────────────────────────────────────


def _is_windows() -> bool:
    """A function, not a constant, so a test can pretend to be on another OS."""
    return os.name == "nt"


def _as_bool(value: Any, *, default: bool) -> bool:
    """Read a model-supplied flag without trusting its type."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"false", "no", "off", "0"}:
            return False
        if text in {"true", "yes", "on", "1"}:
            return True
    return default


_SCHEME_PREFIX = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_ANY_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_MAX_URL_LENGTH = 4096
_MAX_HOST_LENGTH = 253
_MAX_PORT_DIGITS = 5
_MAX_IPV4_OCTET = 255
_MIN_TLD_LENGTH = 2
_MIN_DOMAIN_LABELS = 2
_WRAPPER_LENGTH = 2
_CONTROL_LIMIT = 0x20
_DELETE_CODE = 0x7F
# Characters that are already valid inside a URL; anything else (spaces,
# non-ASCII, quotes) is percent-encoded so the browser receives one address.
_URL_SAFE_CHARS = "%:/?#[]@!$&'()*+,;=-._~"


def _looks_like_host(host: str) -> bool:
    """True when ``host`` looks like a DNS name, ``localhost`` or an IPv4 address."""
    if not host or len(host) > _MAX_HOST_LENGTH:
        return False
    if host.lower() == "localhost":
        return True
    if _IPV4_RE.match(host):
        octets = [int(octet) for octet in host.split(".")]
        return all(0 <= octet <= _MAX_IPV4_OCTET for octet in octets)
    labels = host.split(".")
    if len(labels) < _MIN_DOMAIN_LABELS:
        return False
    if not all(_LABEL_RE.match(label) for label in labels):
        return False
    tld = labels[-1]
    return len(tld) >= _MIN_TLD_LENGTH and tld.isalpha()


class _InvalidUrl(ValueError):
    """Raised for an address that is not a usable http or https URL."""


def _strip_url_wrappers(value: str) -> str:
    """Remove quotes or angle brackets a model wrapped around an address."""
    if len(value) >= _WRAPPER_LENGTH and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    if len(value) >= _WRAPPER_LENGTH and value[0] == "<" and value[-1] == ">":
        value = value[1:-1].strip()
    return value


def _bare_url_candidate(value: str) -> str:
    """Turn a scheme-less address such as ``gmail.com/x#y`` into an absolute URL."""
    if _ANY_SCHEME.match(value):
        host_head, _, port_tail = value.partition(":")
        if not host_head or not port_tail[:1].isdigit():
            raise _InvalidUrl
    authority = re.split(r"[/?#]", value, maxsplit=1)[0]
    if not authority or "@" in authority:
        raise _InvalidUrl
    host_part = authority
    if ":" in authority:
        host_head, port = authority.rsplit(":", 1)
        if not port.isdigit() or len(port) > _MAX_PORT_DIGITS:
            raise _InvalidUrl
        host_part = host_head
    if not _looks_like_host(host_part):
        raise _InvalidUrl
    if host_part.lower() == "localhost" or _IPV4_RE.match(host_part):
        return "http://" + value
    return "https://" + value


def _encode_url_tail(candidate: str) -> str:
    """Percent-encode only the path/query/fragment, refusing spaces in the authority."""
    marker = candidate.find("://")
    if marker < 0:
        raise _InvalidUrl
    prefix = candidate[: marker + 3]
    rest = candidate[marker + 3 :]
    cut = len(rest)
    for separator in "/?#":
        index = rest.find(separator)
        if 0 <= index < cut:
            cut = index
    authority = rest[:cut]
    tail = rest[cut:]
    if not authority or any(ch.isspace() for ch in authority):
        raise _InvalidUrl
    return prefix + authority + quote(tail, safe=_URL_SAFE_CHARS)


def _normalize_url(raw: str) -> tuple[str, str]:
    """Return ``(absolute_url, host)`` for a web address, or raise ``ValueError``.

    Bare domains such as ``gmail.com`` or ``mail.google.com/mail/u/0/#inbox``
    get an ``https://`` scheme. Query strings and fragments are kept intact,
    with spaces or other unsafe characters in the path/query/fragment
    percent-encoded so search URLs such as ``google.com/search?q=best tech``
    reach the browser as one valid address. Non-web schemes (``javascript:``,
    ``file://``, ``chrome://``, ``mailto:`` and friends) are refused instead of
    being guessed at.
    """
    value = _strip_url_wrappers(raw.strip())
    if not value or len(value) > _MAX_URL_LENGTH:
        raise _InvalidUrl
    if any(ord(ch) < _CONTROL_LIMIT or ord(ch) == _DELETE_CODE for ch in value):
        raise _InvalidUrl

    if _SCHEME_PREFIX.match(value):
        scheme, _, rest = value.partition("://")
        if scheme.lower() not in {"http", "https"} or not rest:
            raise _InvalidUrl
        candidate = f"{scheme.lower()}://{rest}"
    elif value.startswith("//"):
        candidate = "https:" + value
    else:
        candidate = _bare_url_candidate(value)
    candidate = _encode_url_tail(candidate)

    try:
        parts = urlsplit(candidate)
        host = parts.hostname or ""
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError as exc:
        raise _InvalidUrl from exc
    if parts.scheme not in {"http", "https"} or not host:
        raise _InvalidUrl
    if any(ch.isspace() for ch in host):
        raise _InvalidUrl
    return candidate, host.lower()


def _host_of(url: str) -> str:
    """The lower-cased host inside an absolute URL, or ``""`` when unreadable."""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host.lower()


def _display_host(host: str) -> str:
    """ "www.youtube.com" -> "youtube.com": what a person would say."""
    return host.removeprefix("www.")


def _host_tokens(url: str) -> list[str]:
    """The memorable part of the host: "www.youtube.com" -> ["youtube"]."""
    host = _host_of(url)
    if not host or _IPV4_RE.match(host):
        return []
    labels = [label for label in host.split(".") if label and label != "www"]
    if len(labels) > 1:
        labels = labels[:-1]  # the TLD says nothing about the page
    return labels


def _query_tokens(url: str) -> list[str]:
    """Words from the query string, proof that the search page loaded."""
    try:
        query = urlsplit(url).query
    except ValueError:
        return []
    if not query:
        return []
    tokens: list[str] = []
    for chunk in re.split(r"[&=+?#/\s]+", unquote_plus(query)):
        for part in re.split(r"[^0-9a-z]+", chunk.lower()):
            if len(part) >= _MIN_QUERY_TOKEN_LENGTH and part not in tokens:
                tokens.append(part)
                if len(tokens) >= _MAX_QUERY_TOKENS:
                    return tokens
    return tokens


def _verification_tokens(url: str) -> list[str]:
    """Host labels plus query words: either can prove a page is the right one."""
    tokens = _host_tokens(url)
    for token in _query_tokens(url):
        if token not in tokens:
            tokens.append(token)
    return tokens


def _page_title(title: str) -> str:
    """Drop the browser's own suffix: "Cats - YouTube - Google Chrome" -> "Cats - YouTube".

    Without this, every Chrome window matches a google.com search because the
    suffix "Google Chrome" contains the host name.
    """
    parts = re.split(r"\s+[-\u2013\u2014|]\s+", title)
    if len(parts) > 1 and any(name in parts[-1].lower() for name in _BROWSER_NAMES):
        parts = parts[:-1]
    return " ".join(parts)


def _title_matches(title: str, tokens: Sequence[str]) -> bool:
    lower = title.lower()
    for token in tokens:
        needle = token.lower()
        if not needle:
            continue
        if len(needle) <= _SHORT_TOKEN_LENGTH:
            pattern = rf"(?<![0-9a-z]){re.escape(needle)}(?![0-9a-z])"
            if re.search(pattern, lower):
                return True
        elif needle in lower:
            return True
    return False


# ── PowerShell bridges (each one is a fixed script) ─────────────────────


def _browse_to_window(
    url: str, title: str, host: str, *, timeout: float, new_tab: bool = False
) -> dict[str, Any]:
    """Run the fixed browse script; every user value travels as stdin JSON."""
    payload = json.dumps({"url": url, "title": title, "host": host, "new_tab": new_tab})
    return run_powershell_json(_BROWSE_SCRIPT, timeout=timeout, stdin_text=payload)


def _foreground_title(*, timeout: float) -> str:
    data = run_powershell_json(_FOREGROUND_SCRIPT, timeout=timeout)
    return str(data.get("title") or "")


def _launch_url(url: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """Open the address in the default browser; the URL is a quoted value, not code."""
    script = "$ErrorActionPreference = 'Stop'\n" + f"Start-Process -FilePath {ps_quote(url)}"
    return run_powershell(script, timeout=timeout)


# ── verification ────────────────────────────────────────────────────────


def _await_title(url: str, *, before_title: str = "") -> str | None:
    """Poll the foreground title until it proves the page loaded, or time out.

    A title equal to the page that was already showing is never proof: another
    Google page can contain the word "google" while a mail.google.com address
    is still loading, so the title has to change as well as match.
    """
    tokens = _verification_tokens(url)
    if not tokens:
        return None
    baseline = _page_title(before_title).strip().lower()
    deadline = time.monotonic() + _VERIFY_TIMEOUT_S
    while True:
        try:
            title = _foreground_title(timeout=_READ_TIMEOUT_S)
        except _BRIDGE_ERRORS:
            return None
        page = _page_title(title)
        if _title_matches(page, tokens) and page.strip().lower() != baseline:
            return title
        if time.monotonic() >= deadline:
            return None
        time.sleep(_VERIFY_POLL_S)


# ── result helpers ──────────────────────────────────────────────────────


def _build(
    tool_id: str,
    *,
    start: float,
    ok: bool,
    verdict: _Verdict,
    message: str,
    error_code: str | None = None,
    result: dict[str, Any] | None = None,
) -> ToolResult:
    return ToolResult(
        tool_id=tool_id,
        ok=ok,
        result=result or {},
        error_code=error_code,
        message=message,
        duration_ms=(time.perf_counter() - start) * 1000.0,
        verdict=verdict,
    )


# ── tool ────────────────────────────────────────────────────────────────


class BrowseTo(Tool):
    """Level 2: navigate the browser window the user already has open."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        try:
            return self._run(args, start)
        except Exception:  # noqa: BLE001 - a tool must return a result, never raise
            return _build(
                self.definition.id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="tool_error",
                message="I could not send that address to the browser.",
            )

    def _run(self, args: dict[str, Any], start: float) -> ToolResult:  # noqa: PLR0911
        """Each refusal names one exact reason; that is why there are many exits."""
        tool_id = self.definition.id
        raw_url = str(args.get("url") or "").strip()
        try:
            url, host = _normalize_url(raw_url)
        except ValueError:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code="invalid_url",
                message="I need a web address like example.com or https://example.com.",
            )
        if not _is_windows():
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="unsupported_platform",
                message="I can only reuse a browser window on Windows.",
            )

        title = str(args.get("title") or "").strip()
        new_tab = _as_bool(args.get("new_tab"), default=False)
        if not _as_bool(args.get("reuse"), default=True):
            return self._launch(url, host, start)

        try:
            data = _browse_to_window(
                url, title, host, timeout=self.definition.timeout_s, new_tab=new_tab
            )
        except _BRIDGE_ERRORS:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="browser_unavailable",
                message="I could not reach the browser on this computer.",
            )

        if not data.get("ok"):
            # No window to reuse, or a window Windows refused to bring forward,
            # means handing the address to the default browser instead. The
            # user is told it opened in a new window: claiming reuse that never
            # happened would be a lie.
            detail = str(data.get("detail") or "")
            if detail in {_DETAIL_NO_WINDOW, _DETAIL_FOCUS_FAILED}:
                return self._launch(url, host, start)
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="browser_unavailable",
                message="I could not send that address to the browser.",
            )

        return self._finish(url, host, data, start, new_tab=new_tab)

    def _launch(self, url: str, host: str, start: float) -> ToolResult:
        label = _display_host(host)
        try:
            completed = _launch_url(url, timeout=_LAUNCH_TIMEOUT_S)
        except _BRIDGE_ERRORS:
            return _build(
                self.definition.id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="launch_failed",
                message=f"I could not open {label}.",
            )
        if completed.returncode != 0:
            return _build(
                self.definition.id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="launch_failed",
                message=f"I could not open {label}.",
            )
        return _build(
            self.definition.id,
            start=start,
            ok=True,
            verdict="done",
            message=f"Opened {label} in a new window.",
            result={"url": url, "hostname": host, "reused": False, "new_window": True},
        )

    def _finish(
        self,
        url: str,
        host: str,
        data: dict[str, Any],
        start: float,
        *,
        new_tab: bool = False,
    ) -> ToolResult:
        label = _display_host(host)
        before_title = str(data.get("before_title") or "")
        seen = _await_title(url, before_title=before_title)
        fallback_title = str(data.get("after_title") or before_title)
        result: dict[str, Any] = {
            "url": url,
            "hostname": host,
            "browser": str(data.get("browser") or ""),
            "reused": True,
            "new_tab": bool(data.get("new_tab", new_tab)),
            "window_title": seen or fallback_title,
            "verified": seen is not None,
        }
        if seen is None:
            return _build(
                self.definition.id,
                start=start,
                ok=True,
                verdict="unverified",
                error_code="navigation_unverified",
                message=(f"I sent the address to {label} but could not confirm the page loaded."),
                result=result,
            )
        where = "in a new tab" if result["new_tab"] else "in the window you already had open"
        return _build(
            self.definition.id,
            start=start,
            ok=True,
            verdict="done",
            message=f"Searched {label} {where}.",
            result=result,
        )


def register(registry: ToolRegistry) -> None:
    """Register the browser-reuse tool."""
    registry.register(
        BrowseTo(
            ToolDefinition(
                id="browse_to",
                description=(
                    "Open a web address or search URL in the browser window the user "
                    "already has open, in the same tab unless new_tab is true, instead "
                    "of spawning another window. The foreground window title is checked "
                    "afterwards to confirm the page loaded."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": (
                                "Web address, including any search query the user asked "
                                "for. An http or https scheme is optional: both "
                                "https://www.google.com/search?q=cats and "
                                "google.com/search?q=cats are accepted; query strings "
                                "and fragments are preserved."
                            ),
                        },
                        "title": {
                            "type": "string",
                            "description": (
                                "Optional substring of the browser window title when the "
                                "user names a particular window."
                            ),
                        },
                        "reuse": {
                            "type": "boolean",
                            "default": True,
                            "description": (
                                "Reuse the open browser window (default). Pass false to "
                                "open the address in a new window."
                            ),
                        },
                        "new_tab": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Open the address in a NEW tab of that window instead of "
                                "replacing the page in the current tab. Use it whenever the "
                                "user says 'in a new tab'."
                            ),
                        },
                    },
                    "required": ["url"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="apps:launch",
                timeout_s=30.0,
            )
        )
    )
