"""FastAPI routes for desktop act control, user data, diagnostics and clocks.

Mounted by ``jarvis.api.app.create_app`` via ``configure_act_routes(app)``.
All routes require the same sidecar auth token as the rest of the API.
Sibling modules are imported lazily so app creation never depends on optional
subsystems being importable.
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI, HTTPException, status
from pydantic import BaseModel, Field


class ActModeRequest(BaseModel):
    mode: str


class ActRunRequest(BaseModel):
    script: str
    elements: list[dict[str, Any]] | None = None
    screen_bounds: dict[str, float] | None = None
    front_app: str | None = None
    compose_like: bool = False
    sensitive_field: bool = False
    danger_target: bool = False
    # Accepted for wire compatibility with older clients, but never honored:
    # only the user-driven confirmation pill (/v1/act/confirm) may approve a
    # gated step. A request cannot disable confirmations or self-confirm.
    confirm_enabled: bool = True
    confirmed: bool = False


class ActConfirmRequest(BaseModel):
    confirmation_id: str
    approve: bool


class UserDataRequest(BaseModel):
    action: str
    payload: dict[str, Any] = Field(default_factory=dict)


def _get_act_service() -> Any:
    from jarvis.act.service import get_act_service  # noqa: PLC0415

    return get_act_service()


def _get_user_data_store() -> Any:
    from jarvis.userdata.store import get_user_data_store  # noqa: PLC0415

    return get_user_data_store()


def _run_doctor() -> dict[str, Any]:
    from jarvis.diagnostics import run_doctor  # noqa: PLC0415

    report: dict[str, Any] = run_doctor()
    return report


def _make_clock_recorder() -> Any:
    from jarvis.telemetry.clocks import SixClockRecorder  # noqa: PLC0415

    return SixClockRecorder()


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def configure_act_routes(app: FastAPI) -> None:
    """Register act, user-data, doctor and clock telemetry routes."""
    from jarvis.api.app import _auth_token, _verify_token  # noqa: PLC0415

    @app.get("/v1/act/state")
    async def act_state(token: str | None = Depends(_auth_token)) -> dict[str, Any]:
        _verify_token(token)
        state: dict[str, Any] = _get_act_service().state()
        return state

    @app.post("/v1/act/mode")
    async def act_set_mode(
        body: ActModeRequest,
        token: str | None = Depends(_auth_token),
    ) -> dict[str, Any]:
        _verify_token(token)
        service = _get_act_service()
        try:
            service.set_mode(body.mode)
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        state: dict[str, Any] = service.state()
        return state

    @app.post("/v1/act/run")
    async def act_run(
        body: ActRunRequest,
        token: str | None = Depends(_auth_token),
    ) -> dict[str, Any]:
        _verify_token(token)
        service = _get_act_service()
        try:
            result = service.run_script(
                body.script,
                elements=body.elements,
                screen_bounds=body.screen_bounds,
                front_app=body.front_app,
                compose_like=body.compose_like,
                sensitive_field=body.sensitive_field,
                danger_target=body.danger_target,
                # Ignore client-supplied confirmation bypass fields.
                confirm_enabled=True,
                confirmed=False,
            )
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        payload: dict[str, Any] = result.to_dict()
        return payload

    @app.post("/v1/act/confirm")
    async def act_confirm(
        body: ActConfirmRequest,
        token: str | None = Depends(_auth_token),
    ) -> dict[str, Any]:
        _verify_token(token)
        service = _get_act_service()
        try:
            result = service.confirm(body.confirmation_id, body.approve)
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        payload: dict[str, Any] = result.to_dict()
        return payload

    @app.get("/v1/user-data")
    async def get_user_data(token: str | None = Depends(_auth_token)) -> dict[str, Any]:
        _verify_token(token)
        snapshot: dict[str, Any] = _get_user_data_store().snapshot()
        return snapshot

    @app.post("/v1/user-data")
    async def post_user_data(
        body: UserDataRequest,
        token: str | None = Depends(_auth_token),
    ) -> dict[str, Any]:
        _verify_token(token)
        store = _get_user_data_store()
        try:
            snapshot: dict[str, Any] = store.apply_action(body.action, body.payload)
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        return snapshot

    @app.get("/v1/doctor")
    async def doctor(token: str | None = Depends(_auth_token)) -> dict[str, Any]:
        _verify_token(token)
        return _run_doctor()

    @app.get("/v1/telemetry/clocks")
    async def telemetry_clocks(
        token: str | None = Depends(_auth_token),
        limit: int = 50,
    ) -> dict[str, object]:
        _verify_token(token)
        clamped = max(1, min(limit, 500))
        recorder = _make_clock_recorder()
        entries: list[dict[str, Any]] = recorder.recent(clamped)
        return {"entries": entries}
