# JARVIS Desktop

```text
┌─────────────────────────────────────────────────┐
│   J A R V I S   //   C O M M A N D   O S        │
│   local-first  ·  voice-driven  ·  offline STT  │
└─────────────────────────────────────────────────┘
```

**Privacy-first local desktop voice assistant.** Speak or type in plain
language: JARVIS answers, remembers what matters, and can drive your PC when
you ask. Everything runs on your machine - no cloud, no telemetry, no paid
APIs for core features.

## ⬡ Demo

![JARVIS Desktop demo](assets/demo.gif)

_Voice-driven: speak to JARVIS, then open and close an app by voice alone._

## ⬡ Highlights

- **Speak, don't type** - offline push-to-talk speech-to-text, dictation mode
  for turning speech into copyable text, and optional hands-free listening.
- **A real command center** - a sci-fi split-view HUD with live act state,
  running tasks, pending confirmations and telemetry, synced from backend
  events.
- **Control the whole PC** - open apps, browse, click, type, drag, scroll,
  read the screen and drive on-screen controls by name, in four modes:
  **Drive** (default), **Background**, **Guide** and **Dry run**.
- **Safety you can see** - a risk-leveled policy engine, approval cards and
  an on-screen countdown pill for risky steps. The model can never approve
  on your behalf.
- **Local brain** - local chat models, memory with embeddings, search over
  your own documents, scheduler and reminders.
- **Small models welcome** - tolerant tool-call parsing keeps compact 3B-8B
  local models reliable.

## ⬡ Prerequisites

- Node.js 20+ and npm 10+
- Rust stable + cargo
- Python 3.11+
- Ollama (local) with at least one chat model, e.g. `ollama pull qwen2.5:3b`
- (optional) `ollama pull nomic-embed-text` for memory search
- (optional) `pip install faster-whisper av` for offline transcription
- (optional, Windows) reserved extras validated informationally by the
  Doctor: `pip install -r services/assistant/requirements-windows-optional.txt`
  - not required for built-in desktop control
- Recommended chat models: `qwen2.5:7b` for the best speed/accuracy balance,
  `qwen2.5:14b` for the most reliable multi-step PC control, `llama3.1:8b` as
  a strong alternative, and `qwen2.5:3b` for low-RAM machines.

## ⬡ Quick start

```bash
# 1. Install dependencies
npm run bootstrap

# 2. Verify your environment
npm run doctor

# 3. Run in dev mode (starts the desktop app + Python sidecar)
npm run dev:tauri
```

Or on Windows, double-click `start.bat` (auto-cleans stale processes first).

If the app is already running, or a stale sidecar is keeping old settings,
double-click `restart.bat`. It stops every JARVIS window and orphan sidecar -
including a bare `python main.py` the built-in cleanup can miss - then launches
a fresh instance. Other Python apps and MCP servers are never touched. Preview
without killing anything:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\restart-jarvis.ps1 -DryRun
```

Use `-KillOnly` to stop stale processes without launching the app.

## ⬡ How to use

1. Launch the app (`start.bat`, or `npm run dev:tauri` for dev mode).
2. Click (or hold) the **mic button** and speak - or type in the input box.
3. JARVIS answers, and can act on your PC when you ask: open apps, browse,
   click, type, scroll, run multi-step tasks.
4. Everything it does is shown live in the command center; risky steps wait
   for your approval.

### ▸ Voice-to-text converter (dictation)

1. Open **Settings → Voice** and enable **Dictation mode**.
2. (Optional) **Settings → Microphone** - grant access and pick your mic.
3. On the home screen click the **mic button**, speak, click again (or wait
   for auto-stop).
4. The transcript appears in the input box and the Conversations screen.
   Click the **⎘** button on any message to copy it to the clipboard.
5. Paste anywhere.

> Hands-free (HF) listening uses browser speech recognition and requires
> internet. In offline mode it is intentionally disabled; use push-to-talk
> for fully offline transcription.

### ▸ Settings overview

- **Voice**: speech on/off, browser STT toggle (internet), dictation mode.
- **Microphone**: device selection, permission status.
- **Layout**: resizable panels, transparency, compact mode, accent theme.
- **Desktop actions**: action mode (Drive / Background / Guide / Dry run -
  **Drive** is the default), safety confirmations, user data and diagnostics.
- **Models**: chat model selection.
- **Activity**: action steps and six-clock timing history.

## ⬡ PC control

JARVIS can drive Windows end-to-end from a spoken or typed request: open apps
and URLs, focus windows, click/double-click/right-click/drag/scroll, type and
press keys, read on-screen text, list and click/focus/type on-screen controls
by name, and run multi-step scripts. Benign steps are auto-allowed;
destructive actions are denied by policy, non-allowlisted ones need an
approval card, and risky steps pause for an on-screen countdown confirmation
that only you can approve.

Example voice workflow:

1. Say or type: "Open Notepad and type a short note, then save it to my
   Documents folder as note.txt."
2. JARVIS plans the steps and runs them in **Drive** mode (the default) - no
   mode switch needed.
3. If a step is risky, the confirmation pill appears. Say **"confirm"** to
   approve or **"cancel"** to abort.
4. Want it to only point things out? Say **"guide mode"**. Prefer no cursor
   movement? **"background mode"**. Want a plan without touching anything?
   **"dry run"**.

### ▸ Voice and text mode commands

Speak or type these in chat at any time:

| You say / type | Effect |
| --- | --- |
| "take control", "drive mode", "full control mode" | Switch to **Drive** (full mouse/keyboard control) |
| "background mode", "background", "quiet mode" | Switch to **Background** (no pointer movement) |
| "guide mode", "guide me", "show me", "point me" | Switch to **Guide** (annotations only, never acts) |
| "dry run", "plan only", "safe mode", "don't touch" | Switch to **Dry run** (plan without acting) |
| "what mode", "which mode", "current mode" | Report the current mode and any pending confirmation |

While a confirmation is pending, **"confirm"** (also "yes", "go ahead", "do
it") approves it and **"cancel"** (also "no", "stop", "deny") cancels it.

## ⬡ Models

Tool selection and multi-step PC control depend heavily on model size. Tested
local picks: `qwen2.5:7b` (best all-round), `qwen2.5:14b` (most reliable
planning), `llama3.1:8b` (strong chat alternative), `qwen2.5:3b` (fast,
low-RAM). Pull with `ollama pull <name>`.

## ⬡ Security & privacy

- Loopback only (`127.0.0.1`); no telemetry; raw audio not retained by
  default. See `SECURITY.md` and `PRIVACY.md`.
- No arbitrary shell/eval for the LLM; tool calls are allow-listed and
  policy-gated.

## ⬡ License

MIT (see LICENSE).
