"""In-memory lifecycle manager for native-authorized cloud providers."""

from __future__ import annotations

from jarvis.providers.openai_compatible import OpenAICompatibleProvider


class CloudProviderManager:
    """Own provider instances without exposing credentials to the UI or disk."""

    def __init__(self) -> None:
        self._providers: dict[str, OpenAICompatibleProvider] = {}

    async def configure(
        self,
        provider_id: str,
        api_key: str,
        base_url: str | None = None,
    ) -> dict[str, object]:
        if provider_id == "openai":
            if base_url is not None:
                msg = "the OpenAI provider uses its fixed official endpoint"
                raise ValueError(msg)
            resolved_url = "https://api.openai.com/v1"
        elif provider_id == "openai_compatible":
            if not base_url:
                msg = "a base URL is required for compatible providers"
                raise ValueError(msg)
            resolved_url = base_url
        else:
            msg = "provider is not supported by this adapter"
            raise ValueError(msg)

        provider = OpenAICompatibleProvider(api_key=api_key, base_url=resolved_url)
        previous = self._providers.get(provider_id)
        self._providers[provider_id] = provider
        if previous is not None:
            await previous.close()
        return {"provider_id": provider_id, "configured": True}

    def get(self, provider_id: str) -> OpenAICompatibleProvider | None:
        return self._providers.get(provider_id)

    async def remove(self, provider_id: str) -> bool:
        provider = self._providers.pop(provider_id, None)
        if provider is None:
            return False
        await provider.close()
        return True

    async def close(self) -> None:
        providers = list(self._providers.values())
        self._providers.clear()
        for provider in providers:
            await provider.close()
