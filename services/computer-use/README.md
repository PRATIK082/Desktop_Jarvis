# Computer-use service (Microsoft UFO)

Local Windows computer-use agent for JARVIS, powered by
[Microsoft UFO](https://github.com/microsoft/UFO) (MIT). Everything runs on this
PC: UFO talks to the local Ollama endpoint (`qwen3-vl:8b` by default) configured
in `ufo/config/ufo/agents.yaml` — no cloud credentials or cloud calls.

## Layout

| Path | Purpose |
| --- | --- |
| `ufo/` | Vendored UFO source (gitignored; clone from microsoft/UFO) |
| `.venv/` | Isolated Python 3.11 environment (gitignored) |
| `requirements-ufo.txt` | UFO pins with `pandas` relaxed (Excel client only) |
| `server.py` | Local FastAPI bridge on `127.0.0.1:8790` |
| `setup.ps1` | Reproducible install + fully local agent config |

## Setup

```powershell
git clone --depth 1 https://github.com/microsoft/UFO ufo   # if missing
.\setup.ps1
```

## Run

```powershell
.venv\Scripts\python.exe server.py
```

The JARVIS `windows_agent` tool starts the bridge on demand.

## API

- `GET /health` — readiness, local model, `cloud: false`
- `POST /task` — `{"request": "...", "timeout_s": 900}` → `{"task_id": "..."}`
- `GET /task/{task_id}` — status (`queued|running|succeeded|failed|timed_out`),
  error and captured output
- `GET /tasks` — recent task ids

Only one UFO task runs at a time, because it controls the shared desktop.

## Notes

- UFO needs a real interactive Windows desktop session; it cannot run as a
  headless service.
- The legacy `ufo/config/config.yaml` warning on startup is harmless; the new
  `config/ufo/*.yaml` files are authoritative.
- `qwen3-vl:8b` is vision-capable and is the recommended local model. Override
  with `$env:UFO_LOCAL_MODEL` before running `setup.ps1`.
