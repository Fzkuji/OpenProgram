"""OpenAI Responses API provider.

The ``openai`` provider is served by the base ``Runtime`` via
``create_runtime(provider="openai")`` (which resolves the API key and
builds ``Runtime("openai:<id>")``) — no dedicated class.
"""

# Each name loads its module on first use: registering the providers and signing in load no stream module (catalog/adapter_index.py).
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ResponsesCompactionResult": ("openai_responses", "ResponsesCompactionResult"),
    "build_responses_compact_payload": ("openai_responses", "build_responses_compact_payload"),
    "compact_via_responses_api": ("openai_responses", "compact_via_responses_api"),
    "parse_responses_compact_output": ("openai_responses", "parse_responses_compact_output"),
    "reset_responses_compact_fallback": ("openai_responses", "reset_responses_compact_fallback"),
    "stream_openai_responses": ("openai_responses", "stream_openai_responses"),
    "stream_simple_openai_responses": ("openai_responses", "stream_simple_openai_responses"),
    "supports_responses_compact": ("openai_responses", "supports_responses_compact"),
}


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(f".{target[0]}", __name__), target[1])
    globals()[name] = value
    return value


__all__ = [
    "ResponsesCompactionResult",
    "build_responses_compact_payload",
    "compact_via_responses_api",
    "parse_responses_compact_output",
    "reset_responses_compact_fallback",
    "stream_openai_responses",
    "stream_simple_openai_responses",
    "supports_responses_compact",
]
