"""Internal-only cloud credential handoff endpoint tests."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import jarvis.api.app as app_module
from jarvis.api.app import create_app
from jarvis.config import settings


@pytest.fixture()
def internal_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "internal_auth_token", "native-only-secret")
    monkeypatch.setattr(settings, "auth_token", "ui-token")
    app_module._cloud_provider_manager = None
    return TestClient(create_app())


def test_native_credential_handoff_requires_internal_token(internal_client: TestClient) -> None:
    response = internal_client.post(
        "/internal/providers/configure",
        json={
            "provider_id": "openai_compatible",
            "api_key": "sk-test-secret",
            "base_url": "https://provider.example/v1",
        },
    )
    assert response.status_code == 401  # noqa: PLR2004 - HTTP status assertion


def test_ui_token_cannot_configure_cloud_credentials(internal_client: TestClient) -> None:
    response = internal_client.post(
        "/internal/providers/configure",
        headers={"X-Jarvis-Internal-Token": "ui-token"},
        json={
            "provider_id": "openai_compatible",
            "api_key": "sk-test-secret",
            "base_url": "https://provider.example/v1",
        },
    )
    assert response.status_code == 401  # noqa: PLR2004 - HTTP status assertion


def test_native_handoff_configures_provider_without_returning_secret(
    internal_client: TestClient,
) -> None:
    response = internal_client.post(
        "/internal/providers/configure",
        headers={"X-Jarvis-Internal-Token": "native-only-secret"},
        json={
            "provider_id": "openai_compatible",
            "api_key": "sk-test-secret",
            "base_url": "https://provider.example/v1",
        },
    )
    assert response.status_code == 200, response.text  # noqa: PLR2004 - HTTP status
    assert response.json() == {"provider_id": "openai_compatible", "configured": True}
    assert "sk-test-secret" not in response.text
    provider = internal_client.app.state.cloud_provider_manager.get("openai_compatible")
    assert provider is not None
    assert provider._api_key == "sk-test-secret"


def test_native_handoff_rejects_unsupported_provider(internal_client: TestClient) -> None:
    response = internal_client.post(
        "/internal/providers/configure",
        headers={"X-Jarvis-Internal-Token": "native-only-secret"},
        json={"provider_id": "anthropic", "api_key": "sk-test-secret"},
    )
    assert response.status_code == 400  # noqa: PLR2004 - HTTP status assertion



def test_native_handoff_can_deactivate_provider(internal_client: TestClient) -> None:
    configured = internal_client.post(
        "/internal/providers/configure",
        headers={"X-Jarvis-Internal-Token": "native-only-secret"},
        json={
            "provider_id": "openai_compatible",
            "api_key": "sk-test-secret",
            "base_url": "https://provider.example/v1",
        },
    )
    assert configured.status_code == 200  # noqa: PLR2004 - HTTP status assertion
    response = internal_client.delete(
        "/internal/providers/openai_compatible",
        headers={"X-Jarvis-Internal-Token": "native-only-secret"},
    )
    assert response.status_code == 200  # noqa: PLR2004 - HTTP status assertion
    assert response.json() == {
        "provider_id": "openai_compatible",
        "deactivated": True,
    }
    assert internal_client.app.state.cloud_provider_manager.get("openai_compatible") is None
