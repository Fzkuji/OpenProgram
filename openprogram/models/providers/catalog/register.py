"""Register the built-in API providers and authentication adapters."""

from __future__ import annotations

import importlib
import threading

from openprogram.models.providers.catalog.adapter_index import AUTH, STREAMS, Stream
from openprogram.models.providers.catalog.api_registry import (
    ApiProviderSnapshot,
    _register_builtin_api_providers,
)
from openprogram.models.providers.structured_output import StructuredOutputCapabilities


class _StreamFnProvider:
    """A wire API's stream functions, loaded from their module on first use."""

    def __init__(self, entry: Stream):
        self._entry = entry
        self.supports_idempotency_key = entry.supports_idempotency_key
        self.supports_web_search = entry.supports_web_search
        self.bounds_own_stream_idle = entry.bounds_own_stream_idle

    def _function(self, name: str):
        return getattr(importlib.import_module(self._entry.module), name)

    def stream(self, model, context, options=None):
        return self._function(self._entry.stream)(model, context, options)

    def stream_simple(self, model, context, options=None):
        return self._function(self._entry.stream_simple)(model, context, options)


_lock = threading.RLock()
_registered = False
_auth_registered = False


def _load_builtin_providers() -> dict[str, _StreamFnProvider]:
    return {api: _StreamFnProvider(entry) for api, entry in STREAMS.items()}


def register_auth_adapters() -> None:
    """Register built-in auth callbacks without initializing provider runtime."""
    global _auth_registered
    with _lock:
        if _auth_registered:
            return
        for module, function in AUTH:
            getattr(importlib.import_module(module), function)()
        _auth_registered = True


_OPENAI_CHAT_CAPABILITIES = StructuredOutputCapabilities(
    native="supported",
    dialect="openai_chat",
    streaming=True,
    with_tools=True,
    strict_tool=True,
    schema_profile="openai_strict",
)
_OPENAI_RESPONSES_CAPABILITIES = StructuredOutputCapabilities(
    native="supported",
    dialect="openai_responses",
    streaming=True,
    with_tools=True,
    strict_tool=True,
    schema_profile="openai_strict",
)
_ANTHROPIC_CAPABILITIES = StructuredOutputCapabilities(
    native="supported",
    dialect="anthropic",
    streaming=True,
    with_tools=True,
    strict_tool=True,
    schema_profile="openai_strict",
)
_GOOGLE_CAPABILITIES = StructuredOutputCapabilities(
    native="supported",
    dialect="google",
    streaming=True,
    schema_profile="google_json_schema",
)
_BEDROCK_CAPABILITIES = StructuredOutputCapabilities(
    native="unknown",
    dialect="bedrock",
    streaming=True,
    schema_profile="none",
    native_model_opt_in=True,
)
_AZURE_RESPONSES_CAPABILITIES = StructuredOutputCapabilities(
    native="unknown",
    dialect="azure_openai_responses",
    streaming=True,
    strict_tool=True,
    schema_profile="openai_strict",
    native_model_opt_in=True,
)
_STRICT_TOOL_ONLY_CAPABILITIES = StructuredOutputCapabilities(
    strict_tool=True,
    schema_profile="openai_strict",
)
_UNKNOWN_CAPABILITIES = StructuredOutputCapabilities()


def register_builtins() -> None:
    """Register every built-in provider once; retry cleanly after failure."""
    global _registered
    from openprogram.models.auth.credential_provider import _load_provider_plugins

    _load_provider_plugins()
    with _lock:
        if _registered:
            return
        providers = _load_builtin_providers()
        capabilities = {
            "anthropic-messages": _ANTHROPIC_CAPABILITIES,
            "openai-completions": _OPENAI_CHAT_CAPABILITIES,
            "google-generative-ai": _GOOGLE_CAPABILITIES,
            "openai-responses": _OPENAI_RESPONSES_CAPABILITIES,
            "openai-codex": _STRICT_TOOL_ONLY_CAPABILITIES,
            "gemini-subscription": _UNKNOWN_CAPABILITIES,
            "bedrock-converse-stream": _BEDROCK_CAPABILITIES,
            "azure-openai-responses": _AZURE_RESPONSES_CAPABILITIES,
        }
        _register_builtin_api_providers(
            {
                api: (
                    ApiProviderSnapshot(
                        provider, capabilities[api],
                        bool(getattr(provider, "supports_idempotency_key", False)),
                        supports_web_search=bool(
                            getattr(provider, "supports_web_search", False)
                        ),
                    )
                    if api in capabilities
                    else provider
                )
                for api, provider in providers.items()
            }
        )
        _registered = True


__all__ = ["register_auth_adapters", "register_builtins"]
