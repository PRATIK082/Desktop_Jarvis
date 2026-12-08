"""Local bridge between JARVIS and Microsoft UFO (Windows computer-use agent).

Everything runs on this PC: UFO talks to the local Ollama endpoint configured
in ``ufo/config/ufo/agents.yaml`` and this server binds to 127.0.0.1 only.

Endpoints:
    GET  /health            -> readiness of the local UFO install
    POST /task              -> queue a UFO request, returns a task id
    GET  /task/{task_id}    -> status, timestamps and captured output
    GET  /tasks             -> recent task ids
"""

from __future__ import annotations

import collections
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Deque, Dict, Literal, Optional

import yaml
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
UFO_ROOT = Path(os.environ.get("UFO_ROOT", BASE_DIR / "ufo")).resolve()
VENV_PYTHON = Path(
    os.environ.get("UFO_PYTHON", BASE_DIR / ".venv" / "Scripts" / "python.exe")
).resolve()
AGENTS_YAML = UFO_ROOT / "config" / "ufo" / "agents.yaml"
DEFAULT_TIMEOUT_S = int(os.environ.get("UFO_TASK_TIMEOUT_S", "900"))
MAX_OUTPUT_LINES = 500
MAX_KEPT_TASKS = 50

TaskStatus = Literal["queued", "running", "succeeded", "failed", "timed_out"]


class TaskRequest(BaseModel):
    request: str = Field(min_length=1, max_length=8000)
    task: Optional[str] = Field(default=None, max_length=120)
    timeout_s: Optional[int] = Field(default=None, ge=30, le=3600)


class TaskRecord:
    def __init__(self, task_id: str, request: str) -> None:
        self.id = task_id
        self.request = request
        self.status: TaskStatus = "queued"
        self.output: Deque[str] = collections.deque(maxlen=MAX_OUTPUT_LINES)
        self.error: Optional[str] = None
        self.created_at = time.time()
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None


class Bridge:
    """Single-worker task queue; only one UFO task may touch the desktop."""

    def __init__(self) -> None:
        self._tasks: "collections.OrderedDict[str, TaskRecord]" = (
            collections.OrderedDict()
        )
        self._lock = threading.Lock()
        self._queue: "collections.deque[tuple[TaskRecord, int]]" = collections.deque()
        self._wake = threading.Condition(self._lock)
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()

    def submit(self, req: TaskRequest) -> str:
        task_id = uuid.uuid4().hex[:12]
        record = TaskRecord(task_id, req.request)
        name = req.task or f"jarvis-{task_id}"
        timeout_s = req.timeout_s or DEFAULT_TIMEOUT_S
        with self._lock:
            self._tasks[task_id] = record
            while len(self._tasks) > MAX_KEPT_TASKS:
                self._tasks.popitem(last=False)
            self._queue.append((record, timeout_s))
            self._wake.notify()
        record.output.append(f"queued task={name}")
        return task_id

    def get(self, task_id: str) -> Optional[TaskRecord]:
        with self._lock:
            return self._tasks.get(task_id)

    def recent(self) -> list[str]:
        with self._lock:
            return list(self._tasks.keys())[-10:]

    def _run(self) -> None:
        while True:
            with self._lock:
                while not self._queue:
                    self._wake.wait()
                record, timeout_s = self._queue.popleft()
                record.status = "running"
                record.started_at = time.time()
            try:
                self._execute(record, timeout_s)
            except Exception as exc:  # noqa: BLE001 - worker must never die
                with self._lock:
                    record.status = "failed"
                    record.error = f"{type(exc).__name__}: {exc}"
                    record.finished_at = time.time()

    def _execute(self, record: TaskRecord, timeout_s: int) -> None:
        if not VENV_PYTHON.exists():
            raise RuntimeError(f"UFO python not found: {VENV_PYTHON}")
        if not UFO_ROOT.exists():
            raise RuntimeError(f"UFO source not found: {UFO_ROOT}")
        name = f"jarvis-{record.id}"
        cmd = [
            str(VENV_PYTHON),
            "-m",
            "ufo",
            "--task",
            name,
            "--request",
            record.request,
            "--log-level",
            "INFO",
        ]
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            cmd,
            cwd=str(UFO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        timed_out = False
        reader = threading.Thread(target=self._drain, args=(record, proc), daemon=True)
        reader.start()
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        reader.join(timeout=10)
        with self._lock:
            record.finished_at = time.time()
            if timed_out:
                record.status = "timed_out"
                record.error = f"UFO task exceeded {timeout_s}s and was stopped."
            elif proc.returncode == 0:
                record.status = "succeeded"
            else:
                record.status = "failed"
                record.error = f"UFO exited with code {proc.returncode}."

    @staticmethod
    def _drain(record: TaskRecord, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            record.output.append(line.rstrip("\r\n"))


def _read_local_model() -> Optional[str]:
    try:
        with AGENTS_YAML.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        return (data.get("HOST_AGENT") or {}).get("API_MODEL")
    except (OSError, yaml.YAMLError):
        return None


app = FastAPI(title="JARVIS local computer-use bridge", version="0.1.0")
bridge = Bridge()
started_at = time.time()


@app.get("/health")
def health() -> Dict[str, object]:
    return {
        "ok": VENV_PYTHON.exists() and UFO_ROOT.exists() and AGENTS_YAML.exists(),
        "ufo_root": str(UFO_ROOT),
        "python": str(VENV_PYTHON),
        "python_ready": VENV_PYTHON.exists(),
        "config_ready": AGENTS_YAML.exists(),
        "model": _read_local_model(),
        "cloud": False,
        "uptime_s": round(time.time() - started_at, 1),
    }


@app.post("/task")
def create_task(req: TaskRequest) -> Dict[str, str]:
    return {"task_id": bridge.submit(req), "status": "queued"}


@app.get("/task/{task_id}")
def get_task(task_id: str) -> Dict[str, object]:
    record = bridge.get(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail="unknown task id")
    with bridge._lock:  # noqa: SLF001 - same-module state snapshot
        return {
            "task_id": record.id,
            "request": record.request,
            "status": record.status,
            "error": record.error,
            "created_at": record.created_at,
            "started_at": record.started_at,
            "finished_at": record.finished_at,
            "output": list(record.output),
        }


@app.get("/tasks")
def list_tasks() -> Dict[str, list[str]]:
    return {"tasks": bridge.recent()}


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("UFO_BRIDGE_HOST", "127.0.0.1")
    port = int(os.environ.get("UFO_BRIDGE_PORT", "8790"))
    uvicorn.run(app, host=host, port=port, log_level="info")
