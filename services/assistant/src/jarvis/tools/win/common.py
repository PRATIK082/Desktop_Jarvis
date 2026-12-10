"""Shared plumbing for the Windows action layer.

Only three things live here, because everything else is module-specific:

* ``run_powershell`` — run a FIXED script we wrote, never model-provided code.
* ``run_powershell_json`` — same, but the script prints one JSON object.
* ``windowless_popen`` — start a detached GUI process with no console flash.

The rule that keeps this safe: model text only ever becomes a *value* inside a
script (quoted and passed through an environment-free argv/stdin channel), never
a script fragment. Callers that need to pass user data should serialize it to
JSON and read it from stdin inside the script.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

# CreateProcess flag: a GUI app started from the sidecar must not flash a
# console window over whatever the user is doing.
NO_WINDOW = 0x08000000

# .cmd/.bat shims (code.cmd, opencode.cmd) need the shell host. The command
# itself is always fixed by us, so this is not a command-injection seam.
COMSPEC = os.environ.get("COMSPEC", "cmd.exe")

POWERSHELL = "powershell.exe"

# Windows PowerShell 5.1 needs a real file for -File and rejects -Command on
# stdin, so every script here is passed inline as one -Command argument.
_POWERSHELL_ARGS = ("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command")


class PowerShellError(RuntimeError):
    """A fixed PowerShell script failed or printed something unparsable."""


def run_powershell(
    script: str,
    *,
    timeout: float = 20.0,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a fixed PowerShell script and return the completed process.

    ``check`` is False on purpose: the caller decides what a non-zero exit
    means, and a tool must always return a ToolResult rather than raise.
    """
    return subprocess.run(  # noqa: S603 - fixed script, never model-provided code
        [POWERSHELL, *_POWERSHELL_ARGS, script],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=NO_WINDOW,
        check=False,
    )


def run_powershell_json(
    script: str,
    *,
    timeout: float = 20.0,
    stdin_text: str | None = None,
) -> dict[str, Any]:
    """Run a fixed script that prints one JSON object and parse it.

    COM and WinRT both write warnings to the same stream as the payload, so the
    last non-empty line is the contract: everything after it is our data.
    """
    completed = run_powershell(script, timeout=timeout, stdin_text=stdin_text)
    text = (completed.stdout or "").strip()
    if not text:
        detail = (completed.stderr or "").strip().splitlines()
        tail = detail[-1] if detail else "no output"
        message = f"PowerShell produced no output: {tail}"
        raise PowerShellError(message)
    last = text.splitlines()[-1]
    try:
        data = json.loads(last)
    except json.JSONDecodeError as exc:
        message = f"PowerShell did not return JSON: {last[:200]}"
        raise PowerShellError(message) from exc
    if not isinstance(data, dict):
        message = "PowerShell returned JSON that is not an object"
        raise PowerShellError(message)
    return data


def windowless_popen(
    command: list[str],
    *,
    cwd: str | None = None,
    stdout: Any = subprocess.DEVNULL,
    stderr: Any = subprocess.DEVNULL,
    stdin: Any = subprocess.DEVNULL,
) -> subprocess.Popen[bytes]:
    """Start a detached GUI process with no console window."""
    return subprocess.Popen(  # noqa: S603 - fixed command built by us
        command,
        cwd=cwd,
        stdout=stdout,
        stderr=stderr,
        stdin=stdin,
        creationflags=NO_WINDOW,
    )


def ps_quote(value: str) -> str:
    """Quote a value for a single-quoted PowerShell string literal.

    Model text may reach a script only through this or through stdin; both keep
    it a value. Single quotes are the escape-free form in PowerShell, so only
    the quote itself needs doubling.
    """
    return "'" + value.replace("'", "''") + "'"
