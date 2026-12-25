"""``POST /v1/responses/compact``: Codex's remote compaction.

After yetone/magpie ``internal/gateway/responses_compact.go`` (MIT License,
Copyright (c) yetone): a model whose provider speaks the Responses API with
an API key is asked on that provider's own ``/responses/compact``, with
OpenProgram's API key for it (``resolve_store_api_key_sync``: keys only, a
sign-in token never goes out); nothing the client sent beyond the body goes
on. Any other model is answered 400, on which Codex compacts on
``/responses`` itself. The body's secrets go out as placeholders
(``masking.py``); the sealed summary can name them, so their values are kept
for the turns after it. The request is checked as ``/responses`` checks one,
and the call is recorded in the usage ledger as the agent's.

The ``compaction`` items of the answer are sealed by that provider for the
key that asked, so who sealed each is remembered (``compactions.json`` in
the gateway's state folder, after magpie ``native_compaction.go``: the
latest :data:`KEPT` for :data:`KEEP_SECONDS`), and a later request carrying
one goes only to that provider (``responses._compaction``).
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import conversion as cv
from .conversion import GatewayError
from .masking import masked_json
from .native import client_options

_DEFAULT_BASE = "https://api.openai.com/v1"
#: How many compactions' sealers are kept, and for how long (magpie
#: ``checkpointsKept``, ``checkpointKeep``).
KEPT = 1024
KEEP_SECONDS = 30 * 24 * 3600
_lock = threading.Lock()


def _store() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "gateway" / "compactions.json"


def _key(sealed: str) -> str:
    return hashlib.sha256(sealed.encode("utf-8")).hexdigest()[:32]


def _read() -> dict[str, Any]:
    try:
        data = json.loads(_store().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remember(payload: Any, model) -> None:
    """Note ``model`` as the sealer of each compaction item in a provider's answer."""
    from .responses import COMPACTION_KINDS
    output = payload.get("output") if isinstance(payload, dict) else None
    sealed = [item["encrypted_content"] for item in output or [] if isinstance(item, dict)
              and item.get("type") in COMPACTION_KINDS and isinstance(item.get("encrypted_content"), str)
              and item["encrypted_content"]]
    if not sealed:
        return
    from openprogram.host._platform.filesystem import replace_file
    now = time.time()
    with _lock:
        known = {k: v for k, v in _read().items() if isinstance(v, dict) and now - float(v.get("at") or 0) < KEEP_SECONDS}
        for value in sealed:
            known.pop(_key(value), None)
            known[_key(value)] = {"model": cv.model_ref(model), "at": now}
        known = dict(sorted(known.items(), key=lambda kv: kv[1]["at"])[-KEPT:])
        path = _store()
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        partial.write_text(json.dumps(known), encoding="utf-8")
        replace_file(partial, path)


def sealer_of(sealed: str) -> Optional[str]:
    """The model ref whose provider sealed a compaction item; ``None`` for one
    the gateway didn't ask for (OpenAI's own, from before the thread came)."""
    with _lock:
        entry = _read().get(_key(sealed))
    return str(entry["model"]) if isinstance(entry, dict) and entry.get("model") else None


def _refused(model_name: str, why: str) -> GatewayError:
    return GatewayError(400, "invalid_request",
                        f"/responses/compact is not supported for {model_name}: {why}; compact on /responses instead")


def _record(model, payload: Any, harness: str) -> None:
    from openprogram.models.providers.types import AssistantMessage, Usage
    from openprogram.models.usage import usage_scope
    from openprogram.models.usage.recorder import record_message
    usage = payload.get("usage") if isinstance(payload, dict) and isinstance(payload.get("usage"), dict) else {}
    cached = int(((usage.get("input_tokens_details") or {}).get("cached_tokens")) or 0)
    total_in = int(usage.get("input_tokens") or 0)
    counts = Usage(input=max(total_in - cached, 0), output=int(usage.get("output_tokens") or 0),
                   cache_read=cached, tokens_reported=bool(usage))
    message = AssistantMessage(content=[], api=model.api, provider=model.provider, model=model.id,
                               usage=counts, stop_reason="stop", timestamp=cv.now_ms())
    with usage_scope(call_kind="harness", call_label=harness):
        record_message(model, message)


async def compact(body: Any, *, harness: str = "openai-responses") -> tuple[int, Any]:
    """``(status, JSON body)`` of the provider's own answer."""
    from . import responses
    parsed = responses.parse_request(body)  # the same checks as /responses
    model = parsed.model
    name = cv.model_ref(model)
    if model.api != "openai-responses":
        raise _refused(name, "its provider does not speak the Responses API")
    from openprogram.models.auth.resolver import resolve_store_api_key_sync
    key = resolve_store_api_key_sync(model.provider)
    if not key:
        raise _refused(name, "OpenProgram holds no API key for its provider")
    body, vault = await masked_json(body, harness, keep=True)
    import httpx

    base = (getattr(model, "base_url", None) or _DEFAULT_BASE).rstrip("/")
    sent = {**body, "model": model.id}
    from openprogram.host.security.safe_http import configured_safe_async_client
    async with configured_safe_async_client("provider.configured_api", base, **client_options(600.0)) as client:
        try:
            reply = await client.post(f"{base}/responses/compact", json=sent,
                                      headers={"Authorization": f"Bearer {key}"})
        except httpx.HTTPError as exc:
            raise GatewayError(502, "api_error", f"{model.provider} could not be reached: {exc}") from exc
    try:
        payload = reply.json()
    except ValueError:
        payload = {"error": {"message": reply.text or reply.reason_phrase, "type": "server_error",
                             "param": None, "code": "server_error"}}
    if reply.status_code in (401, 403):
        raise GatewayError(502, "api_error", f"OpenProgram's credential for {model.provider} was refused")
    if reply.status_code < 400:
        _record(model, payload, harness)
        remember(payload, model)
    if vault is not None:
        # blocking-ok: the vault is of this module, so it is loaded
        from openprogram.models.providers.request_hygiene.raw_requests import restored
        payload = restored(payload, vault)
    return reply.status_code, payload
