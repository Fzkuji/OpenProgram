"""
Azure OpenAI Responses API provider.

Wraps Azure-specific deployment configuration and authentication.

Mirrors azure-openai-responses.ts
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from typing import TYPE_CHECKING, Any
import weakref

from openprogram.models.providers.shared.openai_responses import (
    convert_responses_messages,
    convert_responses_tools,
    read_responses_reply,
    with_reported_status,
)
from openprogram.models.providers.shared.request_body import prebuilt
from openprogram.models.providers.shared.validate_modalities import validate_input_modalities
from openprogram.models.providers.shared.simple_options import apply_on_payload, build_base_options
from openprogram.models.providers.streams.event_stream import EventStream

if TYPE_CHECKING:
    from openprogram.models.providers.types import Context, Model, SimpleStreamOptions

_DEFAULT_API_VERSION = "v1"


def stream_azure_openai_responses(
    model: "Model",
    context: "Context",
    options: dict[str, Any] | None = None,
) -> EventStream:
    """Stream from Azure OpenAI Responses API."""
    opts = options or {}
    ev_stream: EventStream = EventStream()

    validate_input_modalities(model, context)

    async def _run() -> None:
        try:
            from openai import AsyncAzureOpenAI  # noqa: F401 — import check
        except ImportError:
            raise ImportError(
                "The OpenAI SDK is missing; reinstall the complete OpenProgram release."
            )

        deployment_name = _resolve_deployment_name(model, opts)

        from openprogram.models.providers.types import AssistantMessage
        output = AssistantMessage.empty(model, api="azure-openai-responses")

        try:
            use_entra = (
                bool(opts.get("azure_ad_token"))
                or bool(opts.get("azure_ad_token_provider"))
                or str(opts.get("auth_kind") or "").strip().lower() in {"entra_id", "managed_identity"}
                or os.environ.get("OPENPROGRAM_AZURE_USE_ENTRA_ID", "").strip().lower() in {"1", "true", "yes", "on"}
            )
            api_key = str(opts.get("api_key") or "").strip()
            if not api_key and not use_entra:
                raise ValueError("Azure OpenAI API key or Entra ID credential is required.")

            client = _create_client(model, api_key, opts, use_entra=use_entra)
            params = _build_params(model, context, opts, deployment_name)

            if opts.get("on_payload"):
                params = await apply_on_payload(opts["on_payload"], params, model)
            from ...recording.capture import RESPONSES, capture_request
            capture_request(model, params, wire=RESPONSES)

            ev_stream.push({"type": "start", "partial": output})

            # ``params`` already carries ``"stream": True`` — same call shape
            # as openai_responses.py. The async client is mandatory here: a
            # sync ``AzureOpenAI`` blocks the event loop on .create() and its
            # sync Stream then TypeErrors under ``async for``.
            openai_stream = await client.responses.create(**prebuilt(params))

            await read_responses_reply(
                openai_stream, output, ev_stream, model,
                signal=opts.get("signal"),
            )

            if output.stop_reason in ("aborted", "error"):
                raise RuntimeError("stream ended with error stop_reason")

            ev_stream.push({"type": "done", "reason": output.stop_reason, "message": output})
            ev_stream.end(output)

        except Exception as exc:
            for b in output.content:
                if isinstance(b, dict):
                    b.pop("index", None)
            # User cancel — finalize as "aborted" (anthropic's cancel
            # semantics), preserving whatever content already streamed.
            _sig = opts.get("signal")
            if _sig is not None and callable(getattr(_sig, "is_set", None)) and _sig.is_set():
                output.stop_reason = "aborted"
                output.error_message = str(exc)
                ev_stream.push({"type": "error", "reason": "aborted", "error": output})
                ev_stream.end(output)
                return
            exc = with_reported_status(exc, model.provider)
            output.stop_reason = "error"
            output.error_message = str(exc)
            # ev_stream.fail() so agent_loop raises instead of seeing
            # a clean stream end (same bug pattern fixed in openai-codex
            # and openai_responses).
            ev_stream.fail(exc)

    # Owned by the stream: closing it (a steer, a stop, the idle bound)
    # cancels the request instead of leaving it to wait on the socket.
    ev_stream.attach_producer(asyncio.ensure_future(_run()))
    return ev_stream


def stream_simple_azure_openai_responses(
    model: "Model",
    context: "Context",
    options: "SimpleStreamOptions | None" = None,
) -> EventStream:
    """Simple interface for Azure OpenAI Responses API streaming."""
    api_key = getattr(options, "api_key", None) if options else None
    extra_opts = (getattr(options, "extra", None) or {}) if options else {}
    ad_token = getattr(options, "azure_ad_token", None) or extra_opts.get("azure_ad_token") if options else None
    ad_provider = getattr(options, "azure_ad_token_provider", None) or extra_opts.get("azure_ad_token_provider") if options else None
    use_entra = (
        bool(ad_token)
        or bool(ad_provider)
        or bool(extra_opts.get("use_entra_id"))
        or str(extra_opts.get("auth_kind") or "").strip().lower() in {"entra_id", "managed_identity"}
        or os.environ.get("OPENPROGRAM_AZURE_USE_ENTRA_ID", "").strip().lower() in {"1", "true", "yes", "on"}
        or bool((os.environ.get("AZURE_OPENAI_AD_TOKEN") or "").strip())
    )
    if not api_key and not use_entra:
        raise ValueError(f"No API key for provider: {model.provider}")

    base = build_base_options(model, options, api_key)
    base_dict = base.model_dump() if hasattr(base, "model_dump") else dict(base)
    if base.response_format is not None:
        base_dict["response_format"] = base.response_format
    if ad_token:
        base_dict["azure_ad_token"] = ad_token
    if ad_provider is not None:
        base_dict["azure_ad_token_provider"] = ad_provider
    if use_entra:
        base_dict.setdefault("auth_kind", "entra_id")
    reasoning = getattr(options, "reasoning", None) if options else None
    if reasoning in ("off", "none"):
        from openprogram.models.providers.settings.thinking_spec import off_wire_value
        reasoning_effort = off_wire_value(
            model.provider or "azure-openai-responses", model.id, getattr(model, "api", None))
    elif reasoning:
        from openprogram.models.providers.settings.thinking_spec import translate_reasoning
        reasoning_effort = translate_reasoning(
            model.provider or "azure-openai-responses", model.id, reasoning)
    else:
        reasoning_effort = None

    return stream_azure_openai_responses(model, context, {**base_dict, "reasoning_effort": reasoning_effort})


def _parse_deployment_name_map(value: str | None) -> dict[str, str]:
    result: dict[str, str] = {}
    if not value:
        return result
    for entry in value.split(","):
        parts = entry.strip().split("=", 1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            result[parts[0].strip()] = parts[1].strip()
    return result


def _resolve_deployment_name(model: "Model", opts: dict[str, Any]) -> str:
    if opts.get("azure_deployment_name"):
        return opts["azure_deployment_name"]
    name_map = _parse_deployment_name_map(os.environ.get("AZURE_OPENAI_DEPLOYMENT_NAME_MAP"))
    return name_map.get(model.id, model.id)


def _resolve_azure_config(model: "Model", opts: dict[str, Any]) -> tuple[str, str]:
    api_version = opts.get("azure_api_version") or os.environ.get("AZURE_OPENAI_API_VERSION") or _DEFAULT_API_VERSION

    base_url = (
        (opts.get("azure_base_url") or "").strip()
        or (os.environ.get("AZURE_OPENAI_BASE_URL") or "").strip()
    )
    resource_name = opts.get("azure_resource_name") or os.environ.get("AZURE_OPENAI_RESOURCE_NAME")

    if not base_url and resource_name:
        base_url = f"https://{resource_name}.openai.azure.com/openai/v1"
    if not base_url and getattr(model, "base_url", None):
        base_url = model.base_url

    if not base_url:
        raise ValueError(
            "Azure OpenAI base URL is required. "
            "Set AZURE_OPENAI_BASE_URL or AZURE_OPENAI_RESOURCE_NAME."
        )

    return base_url.rstrip("/"), api_version


_ENTRA_LOCKS_GUARD = threading.Lock()
_ENTRA_TOKEN_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()
_ENTRA_CREDENTIAL: Any = None
_ENTRA_CREDENTIAL_LOOP: asyncio.AbstractEventLoop | None = None
_ENTRA_CACHED_TOKEN: tuple[str, float] | None = None


def _get_entra_lock(loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
    with _ENTRA_LOCKS_GUARD:
        lock = _ENTRA_TOKEN_LOCKS.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _ENTRA_TOKEN_LOCKS[loop] = lock
        return lock


async def _default_entra_token_provider() -> str:
    import time

    global _ENTRA_CREDENTIAL, _ENTRA_CREDENTIAL_LOOP, _ENTRA_CACHED_TOKEN
    now = time.time()
    cached = _ENTRA_CACHED_TOKEN
    if cached is not None and cached[1] - now > 60.0:
        return cached[0]
    loop = asyncio.get_running_loop()
    async with _get_entra_lock(loop):
        now = time.time()
        cached = _ENTRA_CACHED_TOKEN
        if cached is not None and cached[1] - now > 60.0:
            return cached[0]
        if _ENTRA_CREDENTIAL is None or _ENTRA_CREDENTIAL_LOOP is not loop:
            if _ENTRA_CREDENTIAL is not None:
                old_cred = _ENTRA_CREDENTIAL
                _ENTRA_CREDENTIAL = None
                _ENTRA_CREDENTIAL_LOOP = None
                if hasattr(old_cred, "close"):
                    with contextlib.suppress(Exception):
                        await old_cred.close()
            try:
                from azure.identity.aio import DefaultAzureCredential  # type: ignore[import-not-found]
            except ImportError as exc:
                raise ValueError(
                    "Azure Entra ID auth requires 'azure-identity' or explicit azure_ad_token"
                ) from exc
            _ENTRA_CREDENTIAL = DefaultAzureCredential()
            _ENTRA_CREDENTIAL_LOOP = loop
        tok = await _ENTRA_CREDENTIAL.get_token("https://cognitiveservices.azure.com/.default")
        token_str = str(tok.token)
        exp_ts = float(getattr(tok, "expires_on", 0.0) or (now + 300.0))
        _ENTRA_CACHED_TOKEN = (token_str, exp_ts)
        return token_str


def _create_client(
    model: "Model",
    api_key: str,
    opts: dict[str, Any],
    *,
    use_entra: bool = False,
) -> Any:
    from openai import AsyncAzureOpenAI
    from openprogram.models.providers.http_transport.http_client import get_shared_async_client
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    base_url, api_version = _resolve_azure_config(model, opts)
    configured_origin = normalize_origin(base_url)
    headers = {**(getattr(model, "headers", None) or {}), **(opts.get("headers") or {})}
    # The SDK's own retries are off: the credential layer
    # (``models/providers/streaming/credential_failover.py``) and the stream's re-send see every
    # failure once.
    sdk_max_retries = 0
    ad_token = opts.get("azure_ad_token")
    ad_provider = opts.get("azure_ad_token_provider")
    if use_entra and not ad_token and ad_provider is None:
        env_ad_token = (os.environ.get("AZURE_OPENAI_AD_TOKEN") or "").strip()
        if env_ad_token and str(opts.get("auth_kind") or "").strip().lower() not in {"entra_id", "managed_identity"}:
            ad_token = env_ad_token
        else:
            ad_provider = _default_entra_token_provider

    client_kw: dict[str, Any] = {
        "api_version": api_version,
        "base_url": base_url,
        "default_headers": headers if headers else None,
        "max_retries": sdk_max_retries,
        "http_client": get_shared_async_client(
            "azure-openai-sdk",
            consumer="provider.openai.sdk",
            configured_origin=configured_origin,
            owner_exception=OwnerURLException(
                consumer="provider.openai.sdk", origin=configured_origin
            ),
        ),
    }
    if use_entra:
        if ad_token:
            client_kw["azure_ad_token"] = str(ad_token)
        elif ad_provider is not None:
            client_kw["azure_ad_token_provider"] = ad_provider
    else:
        client_kw["api_key"] = api_key
    client = AsyncAzureOpenAI(**client_kw)
    if not use_entra:
        # The SDK prioritizes AZURE_OPENAI_AD_TOKEN even with an explicit API key.
        client._azure_ad_token = None
    elif ad_provider is not None and not ad_token:
        # Ensure stale AZURE_OPENAI_AD_TOKEN env vars do not shadow an Entra token provider.
        client._azure_ad_token = None
        client.api_key = "<unused-entra-id>"  # prevent stale AZURE_OPENAI_API_KEY env header if any
    return client


def _build_params(
    model: "Model",
    context: "Context",
    opts: dict[str, Any],
    deployment_name: str,
) -> dict[str, Any]:
    messages = convert_responses_messages(model, context)
    params: dict[str, Any] = {
        "model": deployment_name,
        "input": messages,
        "stream": True,
    }
    if opts.get("session_id"):
        params["prompt_cache_key"] = opts["session_id"]
    reasoning_effort = opts.get("reasoning_effort")
    reasoning_summary = opts.get("reasoning_summary")
    if opts.get("max_tokens"):
        params["max_output_tokens"] = opts["max_tokens"]
    if opts.get("temperature") is not None and not (
        getattr(model, "reasoning", False) and reasoning_effort != "none"
    ):
        params["temperature"] = opts["temperature"]

    output = opts.get("response_format")
    if output is not None:
        format_payload = {
            "type": "json_schema",
            "name": output.name,
            "strict": output.strict,
            "schema": output.schema,
        }
        if output.description is not None:
            format_payload["description"] = output.description
        params["text"] = {"format": format_payload}

    tools = getattr(context, "tools", None)
    if tools:
        params["tools"] = convert_responses_tools(tools, model.api, model.id)

    if getattr(model, "reasoning", False):
        if reasoning_effort == "none":
            params["reasoning"] = {"effort": "none"}
        elif reasoning_effort or reasoning_summary:
            params["reasoning"] = {
                "effort": reasoning_effort or "medium",
                "summary": reasoning_summary or "auto",
            }
        # Azure requests are stored server-side (no ``store: false``), so the
        # reasoning is asked back only alongside an explicit reasoning field.
        if "reasoning" in params:
            params["include"] = ["reasoning.encrypted_content"]

    return params
