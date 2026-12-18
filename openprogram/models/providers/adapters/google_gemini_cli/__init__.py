"""Google Gemini CLI / Cloud Code Assist provider."""

# Each name loads its module on first use: registering the providers and signing in load no stream module (catalog/adapter_index.py).
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "stream_google_gemini_cli": ("google_gemini_cli", "stream_google_gemini_cli"),
    "stream_simple_google_gemini_cli": ("google_gemini_cli", "stream_simple_google_gemini_cli"),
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
    "stream_google_gemini_cli",
    "stream_simple_google_gemini_cli",
]
