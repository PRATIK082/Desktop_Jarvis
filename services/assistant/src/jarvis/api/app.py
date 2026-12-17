"""FastAPI application factory.

Exposes:
- GET /health            (authenticated) — sidecar + Ollama health, uptime
- WebSocket /events      (authenticated) — streamed assistant events to UI
- POST /v1/chat          (authenticated) — typed chat entry point (Phase 3)
- GET /v1/conversations  (authenticated) — persisted conversation sessions
- GET /v1/conversations/{id} (authenticated) — ordered messages for one session
- POST /v1/shutdown      (authenticated) — graceful shutdown
- POST /v1/restart       (authenticated) — restart sidecar + re-check deps
- GET /v1/logs           (authenticated) — recent sanitized logs
- Act/user-data/diagnostics/clocks routes (authenticated) — see act_routes.py

All routes require the per-launch ephemeral auth token.
Sidecar binds to 127.0.0.1 only; never exposes an unauthenticated network service.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from fastapi import (
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, SecretStr

from jarvis.api.act_routes import configure_act_routes
from jarvis.api.ollama import OllamaClient
from jarvis.api.security import (
    PayloadSizeMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from jarvis.audio.providers import get_audio_status
from jarvis.config import settings
from jarvis.conversations import get_conversation, list_conversations
from jarvis.engines import get_engine_status
from jarvis.lifecycle import lifecycle
from jarvis.orchestration import Orchestrator, event_to_dict
from jarvis.orchestration.events import AssistantErrorEvent, AssistantEvent
from jarvis.orchestration.orchestrator import is_chat_capable_model
from jarvis.policy.engine import PolicyEngine
from jarvis.providers.manager import CloudProviderManager
from jarvis.telemetry.logger import get_logger, log_event
from jarvis.tools.registry import ToolRegistry, build_default_registry

logger = get_logger("jarvis.api")

_ollama_client: OllamaClient | None = None  # noqa: PLW0603 — module-level singleton
_registry: ToolRegistry | None = None  # noqa: PLW0603 — module-level singleton
_policy: PolicyEngine | None = None  # noqa: PLW0603 — module-level singleton
_orchestrator: Orchestrator | None = None  # noqa: PLW0603 — module-level singleton
_stt_provider: object | None = None  # noqa: PLW0603 — module-level singleton
_cloud_provider_manager: CloudProviderManager | None = None  # noqa: PLW0603 — module-level singleton

# Startup warm-up: load chat/STT models before the first turn so the cold-load
# cost never lands on a live request. Bounded so a wedged server cannot keep
# the daemon task alive forever.
WARMUP_KEEP_ALIVE = "30m"
WARMUP_TIMEOUT_S = 90.0


async def _warm_once(
    name: str,
    model: str,
    call: Callable[[], Awaitable[object]],
) -> bool:
    """Run one warm-up call, log elapsed ms, and never raise."""
    started = time.monotonic()
    try:
        ready = bool(await asyncio.wait_for(call(), timeout=WARMUP_TIMEOUT_S))
    except Exception as exc:  # noqa: BLE001 — warm-up is best-effort
        log_event(
            "jarvis.api",
            "warmup_failed",
            level="warning",
            duration_ms=(time.monotonic() - started) * 1000.0,
            details={"provider": name, "model": model, "error": str(exc)},
        )
        return False
    log_event(
        "jarvis.api",
        "warmup_complete" if ready else "warmup_failed",
        level="info" if ready else "warning",
        duration_ms=(time.monotonic() - started) * 1000.0,
        details={"provider": name, "model": model},
    )
    return ready


def _chat_warmup_call(ollama: object, model: str) -> Callable[[], Awaitable[object]]:
    warm = getattr(ollama, "warm_up", None)
    if not callable(warm):
        async def _unsupported() -> object:
            _msg = "chat provider does not support warm-up"
            raise RuntimeError(_msg)

        return _unsupported

    async def _call() -> object:
        return await warm(model, keep_alive=WARMUP_KEEP_ALIVE)

    return _call


def _stt_warmup_call(stt: object | None) -> Callable[[], Awaitable[object]] | None:
    if stt is None:
        return None
    warm = getattr(stt, "warm_up", None)
    if not callable(warm):
        return None

    async def _call() -> object:
        return await warm()

    return _call


async def preload_models(ollama: object, stt: object | None) -> dict[str, bool]:
    """Warm the chat and STT models off the request path. Never raises.

    Each provider is attempted exactly once (concurrently); failures are
    logged and reported as ``False`` so a missing Ollama server cannot break
    startup.
    """
    model = settings.ollama_chat_model.strip() or settings.ollama_audio_model
    jobs: list[tuple[str, str, Callable[[], Awaitable[object]]]] = [
        ("chat", model, _chat_warmup_call(ollama, model)),
    ]
    stt_call = _stt_warmup_call(stt)
    if stt_call is not None:
        # Label the job with the provider that is actually warmed. The old
        # label was settings.ollama_audio_model, so the log claimed lfm3-audio
        # was preloaded even when OpenWhispr was serving every transcript.
        stt_label = type(stt).__name__ if stt is not None else "stt"
        jobs.append(("stt", stt_label, stt_call))
    outcomes = await asyncio.gather(*(_warm_once(name, m, call) for name, m, call in jobs))
    results = {
        name: ok
        for (name, _model, _call), ok in zip(jobs, outcomes, strict=True)
    }
    results.setdefault("stt", False)
    return results


async def _warm_tts() -> None:
    """Preserve the previous voice-pipeline TTS warm-up (best-effort)."""
    if settings.tts_provider != "piper":
        return
    from jarvis.audio.providers import PiperTTS  # noqa: PLC0415

    await PiperTTS(model_path=settings.tts_voice).warm_up()


async def _startup_warmup() -> None:
    try:
        await preload_models(_get_ollama(), _get_stt())
    except Exception as exc:  # noqa: BLE001 — startup must never fail on warm-up
        log_event(
            "jarvis.api",
            "warmup_failed",
            level="warning",
            details={"error": str(exc)},
        )
    try:
        await _warm_tts()
    except Exception as exc:  # noqa: BLE001 — TTS warm-up is best-effort
        log_event(
            "jarvis.api",
            "audio_warmup_skipped",
            level="debug",
            details={"error": str(exc)},
        )


def _schedule_startup_warmup(app: FastAPI) -> None:
    """Start warm-up once per app instance without blocking startup."""
    if getattr(app.state, "warmup_started", False):
        return
    app.state.warmup_started = True
    app.state.warmup_task = asyncio.create_task(_startup_warmup())


async def _cancel_startup_warmup(app: FastAPI) -> None:
    task = getattr(app.state, "warmup_task", None)
    if isinstance(task, asyncio.Task) and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class ChatRequest(BaseModel):
    user_input: str
    conversation_id: str
    request_id: str
    model: str | None = None


class SelectModelRequest(BaseModel):
    model: str


class NativeCloudProviderConfig(BaseModel):
    provider_id: str
    api_key: SecretStr
    base_url: str | None = None


def _get_ollama() -> OllamaClient:
    global _ollama_client  # noqa: PLW0603 — module-level singleton
    if _ollama_client is None:
        _ollama_client = OllamaClient(
            base_url=settings.ollama_base_url,
            timeout_s=settings.ollama_timeout_s,
        )
    return _ollama_client


def _get_registry() -> ToolRegistry:
    global _registry  # noqa: PLW0603 — module-level singleton
    if _registry is None:
        _registry = build_default_registry()
    return _registry


def _get_policy() -> PolicyEngine:
    global _policy  # noqa: PLW0603 — module-level singleton
    if _policy is None:
        _policy = PolicyEngine()
    return _policy


def _get_cloud_provider_manager() -> CloudProviderManager:
    global _cloud_provider_manager  # noqa: PLW0603 — module-level singleton
    if _cloud_provider_manager is None:
        _cloud_provider_manager = CloudProviderManager()
    return _cloud_provider_manager


def _verify_internal_token(token: str | None) -> None:
    expected = settings.internal_auth_token
    if not expected or token is None or not secrets.compare_digest(token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid native sidecar token",
        )


def _get_orchestrator() -> Orchestrator:
    global _orchestrator  # noqa: PLW0603 — module-level singleton
    if _orchestrator is None:
        _orchestrator = Orchestrator(
            ollama=_get_ollama(),
            registry=_get_registry(),
            policy=_get_policy(),
            max_tool_iterations=3,
        )
    return _orchestrator


def _get_stt() -> object | None:
    global _stt_provider  # noqa: PLW0603 — module-level singleton
    if _stt_provider is None:
        try:
            from jarvis.audio.providers import build_stt  # noqa: PLC0415

            _stt_provider = build_stt()
        except Exception:  # noqa: BLE001 — STT is optional
            _stt_provider = None
    return _stt_provider


def _verify_token(authorization: str | None) -> None:
    token = _bearer(authorization)
    if token != settings.auth_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing sidecar auth token",
        )


def _bearer(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[len("bearer ") :]
    return authorization


def _auth_token(
    authorization: str | None = None,
    header: str | None = Header(default=None, alias="Authorization"),
) -> str | None:
    """Resolve the sidecar token from the Authorization header or ?authorization=.

    The UI sends `Authorization: Bearer <token>` on every REST fetch; older
    callers pass ?authorization= in the query string. Header wins when both
    are present. WebSocket /events keeps its own ?token= param (untouched).
    """
    return header if header is not None else authorization


def create_app() -> FastAPI:
    app = FastAPI(
        title="JARVIS AI Sidecar",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
    )

    _configure_cors(app)
    _configure_security(app)
    _configure_startup(app)
    _configure_health(app)
    _configure_events(app)
    _configure_chat(app)
    _configure_conversations(app)
    _configure_models(app)
    _configure_internal_cloud_provider(app)
    app.state.cloud_provider_manager = _get_cloud_provider_manager()
    _configure_transcribe(app)
    _configure_shutdown(app)
    _configure_restart(app)
    _configure_logs(app)
    configure_act_routes(app)

    return app


def _configure_cors(app: FastAPI) -> None:
    # CORS restricted to loopback dev origins + Tauri webview schemes only.
    # The Vite dev server runs on 127.0.0.1:5173, so the bare "http://127.0.0.1"
    # origin alone never matches and every fetch (/health, /v1/models, /v1/chat)
    # fails CORS while the WebSocket (no preflight) connects fine.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:5173",
            "http://localhost:5173",
            "tauri://localhost",
            "https://tauri.localhost",
        ],
        allow_origin_regex=r"https?://(127\.0\.0\.1|localhost)(:\d+)?",
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["authorization", "content-type"],
    )


def _configure_security(app: FastAPI) -> None:
    # Security middleware: rate limiting, payload size limits, security headers (CSP).
    # Order matters: PayloadSizeMiddleware first (reject large bodies early),
    # then RateLimitMiddleware, then SecurityHeadersMiddleware last.
    app.add_middleware(PayloadSizeMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)


def _configure_startup(app: FastAPI) -> None:
    @app.on_event("startup")
    async def _startup() -> None:
        result = lifecycle.check_dependencies()
        if not result.ok:
            log_event(
                "jarvis.api",
                "startup_degraded",
                level="warn",
                details={"to": result.to_state, "error": result.error_code},
            )

        # Preload chat/STT/TTS models in the background so startup never waits
        # on a cold model (and never fails when Ollama is down).
        _schedule_startup_warmup(app)

    @app.on_event("shutdown")
    async def _shutdown_warmup() -> None:
        await _cancel_startup_warmup(app)


def _configure_health(app: FastAPI) -> None:
    @app.get("/health")
    async def health(token: str | None = Depends(_auth_token)) -> dict[str, object]:
        _verify_token(token)
        summary = lifecycle.health_summary()
        # Refresh Ollama health on each request.
        try:
            ollama_ok = await _get_ollama().health_check()
            summary["ollama_healthy"] = ollama_ok
        except Exception:  # noqa: BLE001 — health check is best-effort
            summary["ollama_healthy"] = False
        summary["engine"] = get_engine_status()
        try:
            summary["audio"] = get_audio_status()
        except Exception:  # noqa: BLE001 — audio status is best-effort
            summary["audio"] = {
                "stt_provider": settings.stt_provider,
                "tts_provider": settings.tts_provider,
            }
        return summary


_EventT = TypeVar("_EventT")


TURN_MODE_INTERRUPT = "interrupt"
TURN_MODE_QUEUED = "queued"


@dataclass(frozen=True)
class _PendingTurn:
    user_input: str
    conversation_id: str
    request_id: str
    model: str | None


class _TurnDispatcher(Generic[_EventT]):
    """Dispatch socket turns in one of two runtime modes.

    ``interrupt`` (default): the newest user turn wins — a turn still in
    flight is cancelled. A phantom/stalled turn must never block typed input.

    ``queued``: strict request→reply. A turn arriving while one is in flight
    waits its turn; events of different turns never interleave.

    Sends are serialised in both modes so frames never overlap.
    """

    def __init__(
        self,
        run_turn: Callable[..., AsyncIterator[_EventT]],
        send: Callable[[_EventT], Awaitable[None]],
    ) -> None:
        self._run_turn = run_turn
        self._send = send
        self._send_lock = asyncio.Lock()
        self.active: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[_PendingTurn] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None

    async def submit(
        self,
        *,
        user_input: str,
        conversation_id: str,
        request_id: str,
        model: str | None,
        mode: str = TURN_MODE_INTERRUPT,
    ) -> None:
        pending = _PendingTurn(
            user_input=user_input,
            conversation_id=conversation_id,
            request_id=request_id,
            model=model,
        )
        if mode == TURN_MODE_QUEUED:
            await self._queue.put(pending)
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._drain_queue())
            return
        if self.active is not None and not self.active.done():
            self.active.cancel()
        self.active = asyncio.create_task(
            self._drive(pending, clear_active=True)
        )

    async def _drain_queue(self) -> None:
        try:
            while True:
                try:
                    pending = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                # Awaited inline: the next turn cannot start until this one's
                # events have all been sent.
                await self._drive(pending)
        finally:
            if self._worker is asyncio.current_task():
                self._worker = None

    async def _drive(
        self,
        pending: _PendingTurn,
        *,
        clear_active: bool = False,
    ) -> None:
        try:
            async for event in self._run_turn(
                user_input=pending.user_input,
                conversation_id=pending.conversation_id,
                request_id=pending.request_id,
                model=pending.model,
            ):
                async with self._send_lock:
                    await self._send(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — per-turn safety net, logged below
            logger.exception("ws_turn_failed")
        finally:
            if clear_active and self.active is asyncio.current_task():
                self.active = None

    async def close(self) -> None:
        """Cancel in-flight work and drain it on socket teardown."""
        tasks = [
            task
            for task in (self.active, self._worker)
            if task is not None and not task.done()
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.active = None
        self._worker = None


def _configure_events(app: FastAPI) -> None:
    @app.websocket("/events")
    async def events(websocket: WebSocket, token: str | None = None) -> None:
        _verify_token(token)
        await websocket.accept()
        orchestrator = _get_orchestrator()

        async def send_event(event: AssistantEvent) -> None:
            await websocket.send_text(json.dumps(event_to_dict(event)))

        dispatcher = _TurnDispatcher(orchestrator.run_turn, send_event)
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg: Any = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "user_input":
                    text = str(msg.get("text", ""))
                    conversation_id = str(msg.get("conversation_id", "web-turn"))
                    request_id = str(msg.get("request_id", ""))
                    if not text.strip() or not request_id:
                        continue
                    ws_model = msg.get("model")
                    # A client may request strict sequential turns. Never let
                    # arbitrary strings reach the dispatcher: unknown values
                    # fall back to the current interrupt behaviour.
                    ws_mode = msg.get("mode")
                    mode = (
                        TURN_MODE_QUEUED
                        if ws_mode == TURN_MODE_QUEUED
                        else TURN_MODE_INTERRUPT
                    )
                    await dispatcher.submit(
                        user_input=text,
                        conversation_id=conversation_id,
                        request_id=request_id,
                        model=str(ws_model) if ws_model else None,
                        mode=mode,
                    )
                elif mtype == "approval":
                    try:
                        orchestrator.set_approval(
                            str(msg.get("request_id", "")),
                            str(msg.get("decision", "")),
                        )
                    except (ValueError, TypeError, AttributeError):
                        continue
        except WebSocketDisconnect:
            return
        finally:
            await dispatcher.close()


def _configure_chat(app: FastAPI) -> None:
    @app.post("/v1/chat")
    async def chat(
        token: str | None = Depends(_auth_token),
        body: ChatRequest | None = None,
    ) -> dict[str, object]:
        _verify_token(token)
        if body is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="request body required",
            )
        orchestrator = _get_orchestrator()
        try:
            events = [
                event_to_dict(event)
                async for event in orchestrator.run_turn(
                    user_input=body.user_input,
                    conversation_id=body.conversation_id,
                    request_id=body.request_id,
                    model=body.model,
                )
            ]
        except Exception as exc:  # noqa: BLE001 — chat-level safety net
            logger.exception(
                "chat_turn_failed",
                extra={"request_id": body.request_id, "error": str(exc)},
            )
            events = [
                event_to_dict(
                    AssistantErrorEvent(
                        code="internal_error",
                        message="An internal error occurred while processing your request.",
                        recoverable=True,
                        retry_available=True,
                        request_id=body.request_id,
                        conversation_id=body.conversation_id,
                    )
                )
            ]
        return {
            "status": "ok",
            "request_id": body.request_id,
            "events": events,
            "count": len(events),
        }


def _configure_conversations(app: FastAPI) -> None:
    """Expose the persisted JSONL turn history so the UI can resume sessions."""

    @app.get("/v1/conversations")
    async def conversations(
        token: str | None = Depends(_auth_token),
    ) -> dict[str, object]:
        _verify_token(token)
        summaries = list_conversations()
        return {
            "conversations": [
                {
                    "id": summary.id,
                    "title": summary.title,
                    "updated_at": summary.updated_at,
                    "message_count": summary.message_count,
                }
                for summary in summaries
            ],
            "count": len(summaries),
        }

    @app.get("/v1/conversations/{conversation_id}")
    async def conversation(
        conversation_id: str,
        token: str | None = Depends(_auth_token),
    ) -> dict[str, object]:
        _verify_token(token)
        detail = get_conversation(conversation_id)
        if detail is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="conversation not found",
            )
        return {
            "conversation_id": detail.id,
            "title": detail.title,
            "updated_at": detail.updated_at,
            "messages": [
                {
                    "id": message.id,
                    "role": message.role,
                    "text": message.text,
                    "timestamp": message.timestamp,
                }
                for message in detail.messages
            ],
            "count": len(detail.messages),
        }


def _configure_models(app: FastAPI) -> None:
    @app.get("/v1/models")
    async def models(token: str | None = Depends(_auth_token)) -> dict[str, object]:
        _verify_token(token)
        try:
            installed = await _get_ollama().list_models()
            healthy = True
        except Exception:  # noqa: BLE001 — models listing is best-effort
            installed = []
            healthy = False
        return {
            "models": installed,
            "selected": settings.ollama_chat_model or "",
            "healthy": healthy,
        }

    @app.post("/v1/models/select")
    async def select_model(
        token: str | None = Depends(_auth_token),
        body: SelectModelRequest | None = None,
    ) -> dict[str, object]:
        _verify_token(token)
        if body is None or not body.model.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="model name required",
            )
        name = body.model.strip()
        try:
            installed = await _get_ollama().list_models()
        except Exception:  # noqa: BLE001 — selection proceeds best-effort
            installed = []
        if installed and name not in installed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"model not installed: {name}",
            )
        if not is_chat_capable_model(name):
            # Selecting lfm3-audio/lfm3-omni/*-vl as the chat model made every
            # reply a planning trace or a bare verdict word.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"{name} is not a text chat model. Choose a chat model such "
                    "as qwen2.5:3b — audio, vision and embedding models cannot "
                    "hold a conversation."
                ),
            )
        settings.ollama_chat_model = name
        return {"status": "ok", "selected": name}


def _configure_internal_cloud_provider(app: FastAPI) -> None:
    @app.post("/internal/providers/configure")
    async def configure_cloud_provider(
        body: NativeCloudProviderConfig,
        native_token: str | None = Header(default=None, alias="X-Jarvis-Internal-Token"),
    ) -> dict[str, object]:
        _verify_internal_token(native_token)
        try:
            return await _get_cloud_provider_manager().configure(
                provider_id=body.provider_id,
                api_key=body.api_key.get_secret_value(),
                base_url=body.base_url,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="invalid cloud provider configuration",
            ) from exc


    @app.delete("/internal/providers/{provider_id}")
    async def deactivate_cloud_provider(
        provider_id: str,
        native_token: str | None = Header(default=None, alias="X-Jarvis-Internal-Token"),
    ) -> dict[str, object]:
        _verify_internal_token(native_token)
        if provider_id not in {"openai", "openai_compatible"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="unsupported cloud provider",
            )
        removed = await _get_cloud_provider_manager().remove(provider_id)
        return {"provider_id": provider_id, "deactivated": removed}

    @app.on_event("shutdown")
    async def _close_cloud_providers() -> None:
        await _get_cloud_provider_manager().close()


def _configure_transcribe(app: FastAPI) -> None:
    @app.post("/v1/transcribe")
    async def transcribe(
        token: str | None = Depends(_auth_token),
        file: UploadFile = File(...),
    ) -> dict[str, object]:
        _verify_token(token)
        stt = _get_stt()
        if stt is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="STT provider not available",
            )
        try:
            audio = await file.read()
        except Exception as exc:  # noqa: BLE001 — read failure is non-fatal
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"could not read audio: {exc}",
            ) from exc
        if not audio:
            return {"text": "", "ok": False, "error": "empty audio"}
        suffix = os.path.splitext(file.filename or "")[1] or ".webm"
        text = await stt.transcribe_audio(audio, suffix=suffix)  # type: ignore[attr-defined]
        if not text.strip():
            return {
                "text": "",
                "ok": False,
                "error": "no_speech",
            }
        return {"text": text.strip(), "ok": True, "error": None}


def _configure_shutdown(app: FastAPI) -> None:
    @app.post("/v1/shutdown")
    async def shutdown(token: str | None = Depends(_auth_token)) -> dict[str, object]:
        _verify_token(token)
        lifecycle.request_shutdown()
        result = lifecycle.shutdown()
        return {
            "status": "shutting_down" if result.ok else "shutdown_failed",
            "ok": result.ok,
        }


def _configure_restart(app: FastAPI) -> None:
    @app.post("/v1/restart")
    async def restart(token: str | None = Depends(_auth_token)) -> dict[str, object]:
        _verify_token(token)
        result = lifecycle.restart()
        if result.ok:
            result = lifecycle.check_dependencies()
        return {
            "status": "restarting" if result.ok else "restart_failed",
            "ok": result.ok,
            "state": lifecycle.state_machine.state,
        }


def _configure_logs(app: FastAPI) -> None:
    @app.get("/v1/logs")
    async def logs(
        token: str | None = Depends(_auth_token),
        lines: int = 50,
    ) -> dict[str, object]:
        _verify_token(token)
        # Read the rotating log file tail (sanitized by the logger already).
        log_path = os.path.join("logs", "jarvis.log")
        result: list[str] = []
        try:
            with open(log_path, encoding="utf-8") as fh:
                all_lines = fh.readlines()
                result = all_lines[-max(1, min(lines, 500)) :]
        except FileNotFoundError:
            result = ["no log file yet"]
        except OSError:
            result = ["could not read logs"]
        return {"lines": result, "count": len(result)}
