"""Tests for the in-memory cloud provider lifecycle manager."""

from __future__ import annotations

import pytest

from jarvis.providers.manager import CloudProviderManager


@pytest.mark.asyncio
async def test_configures_supported_openai_compatible_provider() -> None:
    manager = CloudProviderManager()
    result = await manager.configure(
        "openai_compatible", "test-secret", "https://provider.example/v1"
    )
    provider = manager.get("openai_compatible")
    assert result == {"provider_id": "openai_compatible", "configured": True}
    assert provider is not None
    assert provider.base_url == "https://provider.example/v1"
    await manager.close()


@pytest.mark.asyncio
async def test_rejects_unsupported_provider_without_creating_instance() -> None:
    manager = CloudProviderManager()
    with pytest.raises(ValueError):
        await manager.configure("anthropic", "test-secret")
    assert manager.get("anthropic") is None


@pytest.mark.asyncio
async def test_requires_base_url_for_compatible_provider() -> None:
    manager = CloudProviderManager()
    with pytest.raises(ValueError):
        await manager.configure("openai_compatible", "test-secret")
    assert manager.get("openai_compatible") is None


@pytest.mark.asyncio
async def test_replaces_and_closes_previous_provider() -> None:
    manager = CloudProviderManager()
    await manager.configure("openai_compatible", "first-secret", "https://one.example/v1")
    first = manager.get("openai_compatible")
    await manager.configure("openai_compatible", "second-secret", "https://two.example/v1")
    second = manager.get("openai_compatible")
    assert first is not None and second is not None
    assert second.base_url == "https://two.example/v1"
    assert first._api_key == ""
    assert "Authorization" not in first._client.headers
    await manager.close()


@pytest.mark.asyncio
async def test_remove_and_close_release_provider_credentials() -> None:
    manager = CloudProviderManager()
    await manager.configure("openai", "test-secret")
    provider = manager.get("openai")
    assert provider is not None
    assert await manager.remove("openai") is True
    assert provider._api_key == ""
    assert "Authorization" not in provider._client.headers
    assert await manager.remove("openai") is False
