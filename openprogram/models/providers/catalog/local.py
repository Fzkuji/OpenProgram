"""Explicit local-server identity; unrelated cloud providers retain auth requirements."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from openprogram.host._platform.language import explained

LOCAL_PROVIDERS = {
    "ollama": ("Ollama", 11434),
    "lmstudio": ("LM Studio", 1234),
    "vllm": ("vLLM", 8000),
    "llamacpp": ("llama.cpp", 8080),
    "local": ("Local OpenAI-compatible server", 8000),
}


#: The configured local providers one synchronous catalog read settled on (see
#: :func:`local_provider_snapshot`); ``None`` outside one.
_pinned: ContextVar[list[frozenset[str]] | None] = ContextVar("local_provider_snapshot", default=None)


@contextmanager
def local_provider_snapshot() -> Iterator[None]:
    """Settle which configured providers are local once for one synchronous catalog read.

    Such a read asks about each of several hundred providers up to five
    times, and every ask checks the configuration file. Never crosses requests."""
    token = _pinned.set([])
    try:
        yield
    finally:
        _pinned.reset(token)


def _configured_local() -> frozenset[str]:
    from ..settings.config_read import read_providers_config
    return frozenset(provider_id for provider_id, config in read_providers_config().items()
                     if _marked_local(config))


def _marked_local(config: object) -> bool:
    return isinstance(config, dict) and config.get("source") == "custom" and config.get("local") is True


def is_local_provider(provider_id: str) -> bool:
    if provider_id in LOCAL_PROVIDERS:
        return True
    pinned = _pinned.get()
    if pinned is None:
        from ..settings.config_read import read_providers_config
        return _marked_local(read_providers_config().get(provider_id))
    if not pinned:
        pinned.append(_configured_local())
    return provider_id in pinned[0]


def validate_local_url(url: str) -> None:
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
        port = parts.port
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or (port is not None and port <= 0):
            raise ValueError
    except ValueError:
        raise explained(ValueError("Local server URL must be an HTTP(S) URL without credentials, query or fragment"),
                        "本地服务器的 URL 必须是 HTTP(S) URL，并且不含凭据、查询参数或片段") from None
