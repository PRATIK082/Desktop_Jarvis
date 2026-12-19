# JARVIS Desktop

Privacy-first local desktop voice assistant. Runs entirely on your machine
(Tauri 2 desktop shell + React frontend + Python AI sidecar + Ollama).
No cloud, no telemetry, no paid APIs for core features.

## Features

- **Typed chat** with a local Ollama model (model selectable in Settings).
- **Natural, human-like replies**: concise conversational answers with
  human-friendly dates and times (e.g. "It's Thursday, 17 December 2026,
  9:34 PM."), no repeated "please confirm" loops after you say "yes" or
  "go ahead", and no raw tool-call wrappers or tool-shaped JSON in chat,
  transcript or speech.
- **Excel continuity (`office_document`)**: editing actions stay on the active
  workbook and sheet until you say otherwise; can create, list, select and
  close workbooks, add/select/delete sheets, write `values` or `rows`, clear
  ranges, delete rows and format ranges. Continuity actions never create a new
  workbook implicitly.
- **Browser and web control (`browser_control`)**: tab management, back/
  forward/reload, scrolling, link clicks, page reading, search and URL opening
  through generic keyboard/UI Automation input — enough for everyday web,
  social and video sites without hardcoded site tables.
- **Offline voice-to-text (push-to-talk)** via MediaRecorder → sidecar
  `/v1/transcribe` (faster-whisper). Works without internet.
- **Voice-to-text converter mode** (Settings → Voice → Dictation mode):
  transcribed speech fills the input box instead of being sent to the
  assistant; copy any message with the ⎘ button.
- **Microphone selection** (Settings → Microphone) with live audio meter
  during push-to-talk.
- **Hands-free (HF) listening** (browser SpeechRecognition) — opt-in via
  Settings → Voice (requires internet).
- **Adaptive UI**: resizable panels, transparency, compact mode, accent
  theming, layout preferences persisted locally.
- **Tool verdicts**: every tool result carries `done` / `unverified` /
  `failed` / `ask` / `started` and the assistant speaks them honestly.
- **Policy engine**: risk levels 0–3, approval cards, remembered permissions.
- **Local memory** (SQLite + embeddings) and RAG over indexed documents.
- **Scheduler** (reminders, timers), clipboard, file tools, notifications.
- **Auto-cleanup** of stale processes/artifacts on every start (`start.bat`).
- **ErrorBoundary** safety net so crashes show cause + reload instead of a
  blank screen.
- **Enhanced desktop actions** (`act`): one-command-per-line scripts with four
  modes — **Dry run** (plan only), **Background** (no pointer movement),
  **Drive** (full mouse/keyboard, the default), and **Guide** (annotate,
  never act).
- **Full voice/PC control (mouse-free, keyboard-free)**: ask JARVIS in plain
  speech or text to open apps, browse URLs, click, type, drag, scroll, inspect
  and copy on-screen text via Windows OCR, and list/click/focus/type UI
  Automation elements by name; `act` defaults to **Drive** mode so it executes
  for real, with the safety gate pausing only risky steps.
- **Voice/text control commands**: switch modes hands-free ("take control",
  "drive mode", "background mode", "guide mode", "dry run", "what mode") and
  answer pending confirmations by voice ("confirm" / "cancel").
- **Small-model friendly tool calling**: tolerant JSON extraction and
  pseudo-tool-call recovery let compact local models (3B–8B) select and invoke
  tools reliably, with shorter proposal timeouts for lower latency.
- **Sci-fi split-view command center UI**: a multi-panel layout (chat/voice,
  live act state, tasks and pending confirmations) synced from backend events.
- **Safety gate + confirmation pill**: risky steps — risky shortcuts (Alt+F4,
  Win+L, Win+R, Ctrl+Shift+Esc, Win+X) and held keys, risky Enter (in a
  compose context or after typing) and dangerous-target clicks — pause for an
  on-screen countdown confirmation approved only by the user; password/secure
  field contexts block type/inspect/copy; unsafe targets (`javascript:`,
  `data:`, Ctrl+Alt+Del) are denied.
- **Annotations & companion**: in-app companion orb states and a Guide overlay
  that draws points, boxes, highlights, circles, arrows, steps and labels.
- **User-defined data, no hardcoded tables**: bookmarks, shortcuts, apps,
  preferred aliases, per-app notes and preferences are managed from the app,
  the `user_data` tool, or the API — the model queries and updates them
  instead of relying on built-in site/app/feed lists.
- **Doctor & six-clock telemetry**: one-click environment diagnostics and
  per-run observation/transport/inference/dispatch/app-response/feedback
  timings.
- **Interactive onboarding**: first-run guide with modes, privacy, safety and a
  safe annotation demo (reopen any time from **Guide**).

## Demo

![JARVIS Desktop demo](assets/demo.gif)

_Local desktop UI: chat, voice-to-text dictation, settings, and adaptive layout._

## Architecture

```
apps/desktop            React + Tauri 2 (Rust shell)
  src/                  UI, stores (Zustand), hooks
  src-tauri/            sidecar spawn, health, loopback only
packages/contracts      shared TS schemas (events, tools, state)
packages/ui             shared UI primitives
services/assistant      Python FastAPI sidecar
  src/jarvis/           config, lifecycle, api, orchestration, tools,
                        policy, act (command scripts, safety gate, modes,
                        annotations, companion backend), userdata (user
                        bookmarks/shortcuts/apps/notes), audio, memory,
                        scheduler, diagnostics, telemetry (six-clock log)
  tests/                pytest (2,248 passing)
```

## Prerequisites

- Node.js 20+ and npm 10+
- Rust stable + cargo
- Python 3.11+
- Ollama (local) with at least one chat model, e.g. `ollama pull qwen2.5:3b`
- (optional) `ollama pull nomic-embed-text` for memory search
- (optional) `pip install faster-whisper av` for offline transcription
- (optional, Windows) reserved extras validated informationally by the
  Doctor: `pip install -r services/assistant/requirements-windows-optional.txt`
  — not required for built-in desktop control (see
  [Optional Windows Python modules](#optional-windows-python-modules))
- Recommended chat models (see [Recommended Ollama models](#recommended-ollama-models)):
  `qwen2.5:7b` for the best speed/accuracy balance, `qwen2.5:14b` for the most
  reliable multi-step PC control, `llama3.1:8b` as a strong alternative, and
  `qwen2.5:3b` for low-RAM machines.

## Quick start

```bash
# 1. Install dependencies
npm run bootstrap

# 2. Verify your environment
npm run doctor

# 3. Run in dev mode (starts Tauri + Python sidecar)
npm run dev:tauri
```

Or on Windows, double-click `start.bat` (auto-cleans stale processes first).

If the app is already running, or a stale sidecar is keeping old settings,
double-click `restart.bat`. It stops every JARVIS window and orphan sidecar —
including a bare `python main.py` the built-in cleanup can miss — then launches
a fresh instance. Other Python apps and MCP servers are never touched. Preview
without killing anything:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\restart-jarvis.ps1 -DryRun
```

Use `-KillOnly` to stop stale processes without launching the app.

## Using as a voice-to-text converter

1. Open **Settings → Voice** and enable **Dictation mode**.
2. (Optional) **Settings → Microphone** — grant access and pick your mic.
3. On the home screen click the **mic button**, speak, click again (or wait
   for auto-stop).
4. The transcript appears in the input box and the Conversations screen.
   Click the **⎘** button on any message to copy it to the clipboard.
5. Paste anywhere.

> Hands-free (HF) listening uses browser SpeechRecognition and requires
> internet. In offline mode it is intentionally disabled; use push-to-talk
> for fully offline transcription.

## Settings overview

- **Voice**: speech on/off, browser STT toggle (internet), dictation mode.
- **Microphone**: device selection, permission status.
- **Layout**: resizable panels, transparency, compact mode, accent theme.
- **Desktop actions**: action mode (Drive / Background / Guide / Dry run —
  **Drive** is the default), safety confirmations, user data (bookmarks,
  shortcuts, apps, app notes, preferences) and diagnostics.
- **Models**: chat model selection (Ollama).
- **Activity**: action steps and six-clock timing history.

### Desktop actions (act)

The `act` tool runs short line-oriented command scripts, e.g.:

```text
open "notepad"
wait 400
type "Hello from JARVIS"
press ctrl+s
point 320 180 "Save button"
```

Actions respect the current mode: **Drive** (default) allows full mouse and
keyboard input, **Background** uses accessibility/element references without
moving the pointer, **Guide** only draws annotations, and **Dry run** plans
without touching the desktop. Set the startup default with the
`JARVIS_ACT_MODE` environment variable (`drive`, `background`, `guide` or
`dry_run`); the default is `drive`. Risky shortcuts and held keys, risky Enter
(in a compose context or after typing) and dangerous-target clicks require
confirmation in the countdown pill; sensitive fields block type/inspect/copy;
confirmations are approved only by the user, never by the model or script. The
`/v1/act/*`, `/v1/user-data`, `/v1/doctor` and `/v1/telemetry/clocks`
endpoints expose the same state to the app and to local tooling.

## Full PC control (voice, mouse-free, keyboard-free)

JARVIS can drive Windows end-to-end from a spoken or typed request: open apps
and URLs, focus windows, click/double-click/right-click/drag/scroll, type and
press keys, inspect and copy on-screen text through Windows OCR, list and
click/focus/type UI Automation elements by name, and run multi-step `act`
scripts. Benign desktop steps are auto-allowed. Level 3 destructive tools
(`delete_path`, `move_path`, `rename_path`, `sleep_pc`, `empty_recycle_bin`,
`run_coding_agent`) are denied by policy; non-allowlisted Level 2 actions
(such as `close_application`) require an approval card; and the safety gate
pauses risky steps for an explicit on-screen countdown confirmation.

Editor/IDE control: the `editor_control` tool runs `open_file`, `quick_open`,
`find_text`, `switch_tab`, `save`, `new_file`, `close_tab` and `run_command`
actions against the active editor window (VS Code by default). It is
auto-allowed input control (`input:control`): every shortcut comes from fixed
module constants, typed values are passed as data rather than script text, and
file paths and launch arguments are validated/resolved before anything is sent
or opened.

Browser and web control: the `browser_control` tool drives the active browser
window generically via keyboard, UI Automation and existing browser helpers.
It covers tabs (`new_tab`, `close_tab`, `next_tab`, `prev_tab`, `reopen_tab`,
`select_tab`), navigation (`open_url`, `back`, `forward`, `reload`, `search`),
scrolling (`scroll` with `direction` up/down and `amount`), `click_link` and
`read_page`. It is auto-allowed input control (`input:control`) on Windows and
returns honest errors (including `unsupported_platform` off Windows). Because
it types, clicks, scrolls and reads the page like a person, the same generic
actions work for ordinary browsing, web apps, social feeds and video sites
without a built-in site list. The existing `browse_to` URL/search tool keeps its
behavior and schema.

Example voice workflow:

1. Say or type: "Open Notepad and type a short note, then save it to my
   Documents folder as note.txt."
2. JARVIS plans the steps and runs `act` in **Drive** mode (the default) — no
   mode switch needed.
3. If a step is risky (for example pressing Enter in a compose context or
   after typing, a risky shortcut or held key, or a dangerous-target click),
   the confirmation pill appears. Say **"confirm"** to approve or **"cancel"**
   to abort; the model can never approve on your behalf.
4. If you want JARVIS to only point things out, say **"guide mode"**; to
   operate in the background without moving your cursor, say
   **"background mode"**; to preview a plan without touching anything, say
   **"dry run"**.

### Voice and text mode commands

Speak or type these in chat at any time (they are handled before normal tool
planning, so they never steal ordinary requests like "open C drive"):

| You say / type | Effect |
| --- | --- |
| "take control", "take over", "drive mode", "full control mode" | Switch to **Drive** (full mouse/keyboard control) |
| "background mode", "background", "quiet mode" | Switch to **Background** (no pointer movement) |
| "guide mode", "guide me", "show me", "point me" | Switch to **Guide** (annotations only, never acts) |
| "dry run", "plan only", "safe mode", "don't touch" | Switch to **Dry run** (plan without acting) |
| "what mode", "which mode", "current mode", "control status" | Report the current mode and any pending confirmation |

While a confirmation is pending, **"confirm"** (also "yes", "approve",
"go ahead", "do it", "proceed", "allow") approves it and **"cancel"** (also
"no", "stop", "deny", "don't") cancels it. Mode switches, confirmations and
status queries are echoed to the UI through `act_state` events so the mode
indicator, task list and pending pill stay in sync.

## Natural, human-like replies

JARVIS speaks and writes like a helpful person rather than a template:

- **No confirmation loops**: benign desktop, office and browser actions run
  directly. When a safety gate or policy approval really needs your answer, a
  single clear question is asked; once you reply "yes", "yeah", "sure",
  "go ahead", "do it" or "proceed", JARVIS performs the action immediately
  instead of asking "please confirm" again.
- **Human dates and times**: direct date/time questions and the
  `get_current_datetime` tool respond in natural language such as "It's
  Thursday, 17 December 2026, 9:34 PM." — never a raw ISO timestamp.
- **Clean transcript and speech**: stray model wrappers such as
  `(tool_calls=[],"text":"...")`, `tool_calls=[]` and tool-shaped JSON are
  stripped before display, history, speech and TTS. If a wrapper carries
  natural text, that inner text is shown instead; ordinary prose and non-JSON
  code fences are preserved (JSON and tool-shaped fences are removed).
- **Honest, concise summaries**: tool results report what actually happened
  (for example the workbook and sheet an action touched) without inventing
  success or reading raw JSON aloud.

## Excel and Word documents (office_document)

The `office_document` tool automates real Excel and Word documents through a
fixed PowerShell/COM script (`office_control.ps1`). The model supplies data
only — never script code — and calls pass a JSON payload on stdin. It is
auto-allowed Level 2 document control on Windows.

**Active-workbook continuity (Excel):** editing actions operate on the active
workbook and either the named sheet or the active sheet until you tell JARVIS
to switch. `new_workbook`, `list_workbooks`, `select_workbook` and
`close_other_workbooks` intentionally work across workbooks, and `sample_chart`
opens a new workbook when none is open. `add_sheet`, `write_cells`, `add_chart`,
`format_range`, `clear_range`, `delete_rows` and `delete_sheet` never create a
new workbook implicitly. If no workbook is open, those actions honestly report
`no_workbook_open` instead of silently starting one. Results include the
workbook and sheet names so summaries stay accurate.

| Action | What it does |
| --- | --- |
| `new_workbook`, `new_document` | Create a new Excel workbook or Word document |
| `list_workbooks` | List open workbooks with sheets and active sheet (never creates one) |
| `select_workbook` | Activate an open workbook by full path, filename or title fragment |
| `list_sheets`, `select_sheet` | List sheets in the active workbook or activate a named sheet |
| `add_sheet` | Add a named sheet to the active workbook and activate it |
| `write_cells` | Write `rows` or `values` (2D arrays) verbatim from `cell`/`range` (conventionally the first row is a header) |
| `clear_range` | Clear contents and formats for a `range` or `cell` |
| `delete_rows` | Delete `count` rows (default 1) starting at 1-based `row` |
| `delete_sheet` | Delete a sheet from the active workbook (refuses to delete the last visible sheet) |
| `format_range` | Apply `bold`, `number_format`, `fill_color` and/or `font_color` to a range |
| `add_chart`, `sample_chart` | Insert a chart from a range on the active workbook/sheet; `sample_chart` remains a demo and creates a new workbook only when none is open |
| `close_workbook`, `close_other_workbooks` | Close the named/active workbook, or close all others while keeping the active one (or `keep`/`name`); `save` defaults to false |
| `write_text` | Write text into a Word document |

Missing workbooks or sheets return honest `not_found` errors, and closing never
touches the JARVIS process itself.

## Recommended Ollama models

Tool selection and multi-step PC control depend heavily on model size. These
local models are tested targets; pull with `ollama pull <name>`:

| Model | Pull command | Strengths | Trade-offs |
| --- | --- | --- | --- |
| `qwen2.5:7b` | `ollama pull qwen2.5:7b` | Best all-round default: reliable tool calls, good PC-control plans, responsive on 8–12 GB GPUs | Needs ~5–6 GB VRAM/RAM; slower than 3B on CPU |
| `qwen2.5:14b` | `ollama pull qwen2.5:14b` | Most reliable reasoning and multi-step desktop scripts; fewer retries | Needs ~10–12 GB VRAM/RAM; noticeably slower on CPU |
| `llama3.1:8b` | `ollama pull llama3.1:8b` | Strong instruction following and chat quality; solid JSON tool output | Slightly weaker at long UI scripts than qwen2.5:7b/14b; ~6 GB VRAM/RAM |
| `qwen2.5:3b` | `ollama pull qwen2.5:3b` | Fast and low-RAM; fine for chat, simple tools and dictation | More likely to need proposal recovery or retries on complex PC tasks |

Small-model reliability: JARVIS extracts the first JSON object from fenced,
prose-wrapped or slightly malformed model output, recovers pseudo-tool text
(such as `act "open gmail" "click #1"`) into a valid proposal, and falls back
to a short plain-text JSON prompt when structured output fails. Larger models
still reduce retries and latency.

## Latency tips

Built-in latency improvements:

- **Bounded waits**: speech-to-text and provider timeouts, retries and
  fallbacks are bounded and logged with per-stage timing, helping prevent the
  30–40 second stalls caused by unbounded calls.
- **Fewer redundant calls**: warm provider connections/keep-alive, tighter
  token limits and fewer extra tool/fallback rounds cut time to first useful
  response while preserving correctness.
- **Responsive voice UI**: interim listening/thinking status appears
  immediately and speech/TTS handling avoids blocking or echo loops.

Environment tips:

- Prefer a model that fits fully in GPU VRAM (`qwen2.5:7b` on 8 GB, `14b` on
  12 GB+); partial CPU offload is the biggest source of slow turns.
- Keep only the model you use loaded (`OLLAMA_KEEP_ALIVE=30m` or similar) so
  the first token does not wait for a cold load.
- Use `qwen2.5:3b` for quick chat/dictation sessions and switch to 7B/14B for
  PC-control work.
- Keep the conversation focused; long histories increase prompt processing
  time on every turn.
- Enable dictation mode or offline push-to-talk (faster-whisper) to avoid
  browser SpeechRecognition round-trips.
- Watch **Activity** (six-clock timings) to see whether time is spent in
  observation, inference, dispatch or app response.

## Optional Windows Python modules

Built-in Windows desktop control — mouse and keyboard input, app/URL launch,
window management and UI Automation element control — already works without
these packages, using Windows PowerShell plus Win32 `SendInput` (including
Unicode typing) and UI Automation via `ctypes`/PowerShell. The
packages below are **optional/reserved extras** that JARVIS does not currently
import; they are listed for future integrations and are only checked
informationally by the Doctor. Installing them is not required for normal use:

```bash
pip install -r services/assistant/requirements-windows-optional.txt
```

| Package | Purpose |
| --- | --- |
| `pywin32` | Native Windows API access (windows, shell, clipboard, input helpers) |
| `uiautomation` | UI Automation element inspection: list, click, type and focus controls by name |
| `pyautogui` | Mouse and keyboard automation library |
| `pyperclip` | Clipboard copy and paste helpers |
| `Pillow` | Screenshot and image helpers |
| `pygetwindow` | Window enumeration and focus helpers |
| `comtypes` | COM interop for Windows applications and shell integration |

The Doctor (in-app or `npm run doctor`) checks whether each module is
installed and reports the `pip install` command for anything missing. These
checks are informational only: missing extras do not break or disable any
built-in desktop-control feature.

## Sci-fi split-view command center UI

The desktop app uses a sci-fi split-view command center layout: conversation
and voice controls sit alongside live panels for act mode, running tasks,
pending confirmations and telemetry, styled with an accent-themed, translucent
HUD look. Panels are resizable and support compact mode, and the act state
panels update directly from backend `act_state` events without a page reload.

## Tests & quality

```bash
npm test             # frontend + backend tests
npm run lint         # eslint + ruff
npm run format       # prettier + ruff format
npm run doctor       # environment check
```

Backend tests:

```bash
cd services/assistant && python -m pytest -q
```

Current suites after this wave: **backend 2,248 tests** (up from 950+),
including new human-reply, Excel continuity, browser-control and latency
regression coverage (all hermetic — no real UI, COM or network actions); and
**frontend 242 tests** covering transcript/speech sanitization, voice pipeline
and UI behavior.

## Package for release

```bash
npm run package:desktop
```

Produces an MSI/NSIS installer in
`apps/desktop/src-tauri/target/release/bundle/`.

## Environment

Copy `.env.example` to `.env` and adjust. See `.env.example` for all keys
(Ollama URL/model, sidecar host/port, audio, wake word, privacy).

## Security & privacy

- Loopback only (`127.0.0.1`); no telemetry; raw audio not retained by
  default. See `SECURITY.md`, `PRIVACY.md`, `docs/security/`.
- No arbitrary shell/eval for the LLM; tool calls are allow-listed and
  policy-gated.

## License

MIT (see LICENSE).
## Development roadmap

The staged implementation backlog, including local/cloud model routing, memory evolution, privacy-controlled activity awareness, plugins/MCP, computer use and multi-agent execution, is maintained in [`docs/IMPLEMENTATION_BACKLOG.md`](docs/IMPLEMENTATION_BACKLOG.md). The broader product and architecture vision is documented in [`docs/PRODUCTION_GLOBAL_PLAN.md`](docs/PRODUCTION_GLOBAL_PLAN.md).
