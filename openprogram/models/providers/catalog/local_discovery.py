"""Shared capability discovery helpers and defaults for local model servers.

Local servers expose varying degrees of metadata:
- Ollama exposes ``/v1/models`` plus native ``/api/tags`` and ``/api/show``
  (with ``capabilities``: ``vision``, ``thinking``, ``tools``, ``model_info``,
  and ``parameters`` ``num_ctx``).
- LM Studio exposes ``/v1/models`` plus ``/api/v0/models``
  (``loaded_context_length``, ``max_context_length``, ``type: "vlm"``,
  ``capabilities``).
- llama.cpp exposes ``/v1/models`` (``meta.n_ctx_train``) plus ``/props``
  (``default_generation_settings.n_ctx``, ``modalities.vision``).
- vLLM and SGLang expose ``max_model_len`` in ``/v1/models``.

When a server omits limits or capabilities, this module supplies usable
agent-ready defaults and conservative model-family heuristics so local
multimodal and thinking models work out of the box.
"""
from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

#: Usable agentic defaults when a local server does not report limits.
DEFAULT_LOCAL_CONTEXT_WINDOW = 32_768
DEFAULT_LOCAL_MAX_TOKENS = 8_192

_THINKING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[:/_\-.])qwen3(?:\.\d+)?(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])qwq(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])gemma4(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])deepseek[-_.]?(?:r1|reasoner)(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])gpt[-_.]?oss(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])muse[-_.]?glimmer(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])(?:thinking|reasoner|reasoning|r1)(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])(?:cogito|exaone[-_.]?deep|sky[-_.]?t1|marco[-_.]?o1)(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])phi[-_.]?4[-_.]?reasoning(?:$|[:/_\-.])", re.I),
)

_VISION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[:/_\-.])qwen(?:2(?:\.5)?|3)[-_.]?vl(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])qwen3\.5(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])gemma[34](?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])llama[-_.]?3\.2[-_.]?vision(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])llama[-_.]?4(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])(?:llava|bakllava|moondream|pixtral|internvl|minicpm[-_.]?v|vision|vl)(?:$|[:/_\-.])", re.I),
)

# Text-only variants of families that otherwise ship multimodal models.
_NON_VISION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[:/_\-.])gemma3[-_.]?1b(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])gemma3:1b(?:$|[:/_\-.])", re.I),
    re.compile(r"(?:^|[:/_\-.])(?:embed|embedding|rerank|bge|e5|minilm|nomic-embed)(?:$|[:/_\-.])", re.I),
)

_NON_THINKING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[:/_\-.])(?:embed|embedding|rerank|bge|e5|minilm|nomic-embed|coder)(?:$|[:/_\-.])", re.I),
)

_CONTEXT_KEYS = (
    "loaded_context_length",
    "context_length",
    "context_window",
    "contextWindow",
    "max_model_len",
    "max_context_length",
    "n_ctx",
)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def extract_context_window(row: dict[str, Any]) -> int | None:
    """Extract a positive context window from a local server's model payload."""
    if not isinstance(row, dict):
        return None
    for key in _CONTEXT_KEYS:
        val = _positive_int(row.get(key))
        if val is not None:
            return val
    meta = row.get("meta")
    if isinstance(meta, dict):
        for key in ("n_ctx", "n_ctx_train", "context_length"):
            val = _positive_int(meta.get(key))
            if val is not None:
                return val
    details = row.get("details")
    if isinstance(details, dict):
        val = _positive_int(details.get("context_length"))
        if val is not None:
            return val
    return None


def derive_local_max_tokens(context_window: int | None) -> int:
    """Pick a sensible output cap for a local model's context window."""
    if context_window is None or context_window <= 0:
        return DEFAULT_LOCAL_MAX_TOKENS
    if context_window <= 2048:
        return max(512, context_window // 2)
    return min(DEFAULT_LOCAL_MAX_TOKENS, max(1024, context_window // 4))


def infer_local_reasoning(model_id: str) -> bool:
    """Heuristic fallback when a local server does not report thinking capability."""
    mid = (model_id or "").strip()
    if not mid:
        return False
    if any(pat.search(mid) for pat in _NON_THINKING_PATTERNS):
        return False
    return any(pat.search(mid) for pat in _THINKING_PATTERNS)


def infer_local_vision(model_id: str) -> bool:
    """Heuristic fallback when a local server does not report vision capability."""
    mid = (model_id or "").strip()
    if not mid:
        return False
    if any(pat.search(mid) for pat in _NON_VISION_PATTERNS):
        return False
    return any(pat.search(mid) for pat in _VISION_PATTERNS)


def server_root_url(base_url: str) -> str:
    """Strip a trailing ``/v1`` API suffix to reach native server endpoints."""
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[: -len("/v1")]
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")).rstrip("/")


def ollama_env_base_url() -> str | None:
    """Resolve Ollama's OpenAI-compatible base URL from environment variables.

    Checks ``OLLAMA_BASE_URL`` first, then ``OLLAMA_HOST`` (which Ollama CLI
    accepts as ``host:port``, ``:11434``, ``0.0.0.0:11434``, or a full URL).
    Returns ``None`` when unset or invalid.
    """
    from .local import validate_local_url

    raw = (os.environ.get("OLLAMA_BASE_URL") or "").strip()
    if not raw:
        raw = (os.environ.get("OLLAMA_HOST") or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        if raw.startswith(":"):
            raw = f"http://127.0.0.1{raw}"
        else:
            raw = f"http://{raw}"
    parts = urlsplit(raw)
    host = parts.hostname or ""
    if host in ("0.0.0.0", "::", "*"):
        netloc = "127.0.0.1"
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        raw = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        parts = urlsplit(raw)
    elif parts.port is None and not parts.path:
        # Bare ``OLLAMA_HOST=192.168.1.50`` uses Ollama's default 11434 port.
        host_fmt = f"[{host}]" if ":" in host else host
        raw = urlunsplit((parts.scheme, f"{host_fmt}:11434", "", "", ""))
        parts = urlsplit(raw)
    try:
        validate_local_url(raw)
    except ValueError:
        return None
    path = parts.path.rstrip("/")
    if path in ("", "/"):
        path = "/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def fetch_openai_compat_models(provider_id: str, timeout: float) -> Any:
    """OpenAI-compatible ``/v1/models``: ``GET base + '/models'``, optional Bearer auth."""
    from openprogram.host._platform.language import tr
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store
    from openprogram.models.providers.catalog.local import is_local_provider
    from openprogram.models.providers.catalog.metadata import env_var_for
    from openprogram.models.providers.settings.storage import _resolve_base_url

    api_key = resolve_api_key_with_auth_store(provider_id)
    env = env_var_for(provider_id)
    if api_key is None and env and not is_local_provider(provider_id):
        return {"error": tr(f"No API key for {provider_id} (set {env})", f"{provider_id} 没有 API 密钥（请设置 {env}）")}
    base = _resolve_base_url(provider_id)
    if not base:
        return {"error": tr(f"No base URL resolvable for {provider_id}", f"{provider_id} 没有可用的 Base URL")}
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        with safe_http.configured_safe_client(
            "webui.model_listing.configured",
            base,
            owner_exception=OwnerURLException(
                consumer="webui.model_listing.configured",
                origin=normalize_origin(base),
            ),
        ) as client:
            r = client.get(base + "/models", headers=headers, timeout=timeout)
            if not 200 <= r.status_code < 300:
                return {"error": tr(f"HTTP {r.status_code} for {normalize_origin(base)}",
                                    f"{normalize_origin(base)} 返回 HTTP {r.status_code}")}
            data = r.json()
    except ValueError:
        return {"error": tr(f"Non-JSON response from {normalize_origin(base)}/models",
                            f"{normalize_origin(base)}/models 返回的不是 JSON")}
    except Exception as e:
        return {"error": tr(f"{type(e).__name__} for {normalize_origin(base)}",
                            f"请求 {normalize_origin(base)} 失败：{type(e).__name__}")}
    if not isinstance(data, dict):
        return {"error": tr("unexpected response shape", "响应的结构不符合预期")}
    if "error" in data:
        return {"error": tr("Provider returned an error response", "服务商返回了错误")}
    items = data.get("data") if "data" in data else data.get("models")
    return items if isinstance(items, list) else {"error": tr("unexpected response shape", "响应的结构不符合预期")}
