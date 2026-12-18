"""OpenAI Codex (ChatGPT subscription) provider.

Streams via OpenAI Responses API against chatgpt.com/backend-api/codex,
burning ChatGPT subscription credit. Auth reads ~/.codex/auth.json (the
same file codex CLI writes) and auto-refreshes the OAuth access_token.
"""

# Each name loads its module on first use: registering the providers and signing in load no stream module (catalog/adapter_index.py).
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "stream_openai_codex_responses": ("openai_codex", "stream_openai_codex_responses"),
    "stream_simple_openai_codex_responses": ("openai_codex", "stream_simple_openai_codex_responses"),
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
    "stream_openai_codex_responses",
    "stream_simple_openai_codex_responses",
]
