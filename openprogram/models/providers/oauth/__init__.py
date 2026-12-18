"""
OAuth credential management for AI providers.

Central registry and utilities for OAuth-based authentication.

Mirrors utils/oauth/index.ts
"""

from __future__ import annotations

import time

from openprogram.models.providers.oauth.types import (
    OAuthAuthInfo,
    OAuthCredentials,
    OAuthLoginCallbacks,
    OAuthPrompt,
    OAuthProviderInterface,
    OAuthProviderId,
)

__all__ = [
    "OAuthCredentials",
    "OAuthProviderId",
    "OAuthPrompt",
    "OAuthAuthInfo",
    "OAuthLoginCallbacks",
    "OAuthProviderInterface",
    "get_oauth_provider",
    "register_oauth_provider",
    "get_oauth_providers",
    "get_oauth_api_key",
    "refresh_oauth_token",
    "github_copilot_oauth_provider",
    "gemini_cli_oauth_provider",
    "openai_codex_oauth_provider",
]

# ---------------------------------------------------------------------------
# Provider Registry
# ---------------------------------------------------------------------------

# The built-in providers, each imported on first use: their logins load the
# HTTP client, and importing this package must not.
_BUILTIN_PROVIDERS = (
    ("openprogram.models.providers.oauth.github_copilot", "github_copilot_oauth_provider"),
    ("openprogram.models.providers.oauth.google_gemini_cli", "gemini_cli_oauth_provider"),
    ("openprogram.models.providers.adapters.openai_codex.oauth", "openai_codex_oauth_provider"),
)

_oauth_provider_registry: dict[str, OAuthProviderInterface] = {}


def _builtin(module: str, name: str) -> OAuthProviderInterface:
    from importlib import import_module

    return getattr(import_module(module), name)


_builtins_registered = False


def _ensure_builtins_registered() -> None:
    """Put the built-in providers first; one registered earlier under the same id replaces it."""
    global _builtins_registered
    if _builtins_registered:
        return
    ordered = {provider.id: provider for provider in (_builtin(*entry) for entry in _BUILTIN_PROVIDERS)}
    ordered.update(_oauth_provider_registry)
    _oauth_provider_registry.clear()
    _oauth_provider_registry.update(ordered)
    _builtins_registered = True


def __getattr__(name: str):
    for module, provider in _BUILTIN_PROVIDERS:
        if name == provider:
            return _builtin(module, name)
    if name in ("login_openai_codex", "refresh_openai_codex_token"):
        from openprogram.models.providers.adapters.openai_codex import oauth as _oc
        return getattr(_oc, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_oauth_provider(id_: OAuthProviderId) -> OAuthProviderInterface | None:
    """Get an OAuth provider by ID."""
    _ensure_builtins_registered()
    return _oauth_provider_registry.get(id_)


def register_oauth_provider(provider: OAuthProviderInterface) -> None:
    """Register a custom OAuth provider."""
    _oauth_provider_registry[provider.id] = provider


def get_oauth_providers() -> list[OAuthProviderInterface]:
    """Get all registered OAuth providers."""
    _ensure_builtins_registered()
    return list(_oauth_provider_registry.values())


# ---------------------------------------------------------------------------
# High-level API
# ---------------------------------------------------------------------------

async def refresh_oauth_token(
    provider_id: OAuthProviderId,
    credentials: OAuthCredentials,
) -> OAuthCredentials:
    """Refresh token for any OAuth provider."""
    provider = get_oauth_provider(provider_id)
    if not provider:
        raise ValueError(f"Unknown OAuth provider: {provider_id}")
    return await provider.refresh_token(credentials)


async def get_oauth_api_key(
    provider_id: OAuthProviderId,
    credentials_map: dict[str, dict],
) -> dict[str, OAuthCredentials | str] | None:
    """Get API key from stored OAuth credentials, refreshing if expired.

    Returns:
        Dict with 'new_credentials' and 'api_key', or None if no credentials.
    """
    provider = get_oauth_provider(provider_id)
    if not provider:
        raise ValueError(f"Unknown OAuth provider: {provider_id}")

    raw = credentials_map.get(provider_id)
    if not raw:
        return None

    creds = OAuthCredentials.from_dict(raw) if isinstance(raw, dict) else raw

    if time.time() * 1000 >= creds.expires:
        try:
            creds = await provider.refresh_token(creds)
        except Exception:
            raise RuntimeError(f"Failed to refresh OAuth token for {provider_id}")

    api_key = provider.get_api_key(creds)
    return {"new_credentials": creds, "api_key": api_key}
