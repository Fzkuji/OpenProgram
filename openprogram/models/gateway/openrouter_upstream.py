"""A model's upstream at OpenRouter: the one provider OpenRouter serves it from.

After yetone/magpie ``internal/provider/openrouter_upstream.go`` and
``internal/gateway/openrouter_upstream.go`` (MIT License, Copyright (c)
yetone; weir2009 on X: "with OpenRouter as the provider, how do I make some
models use a specific provider?"). OpenRouter serves most models from
several providers of its own (DeepInfra, SiliconFlow, the maker's API …) and
picks one per request unless the request says, in its top-level
``provider`` field. The user picks one for a model, kept in the provider's
``model_upstreams`` in ``config.json`` (``{model id: slug}``) as an endpoint
slug of OpenRouter's (the tag its ``/models/<id>/endpoints`` list gives:
``deepinfra/fp4``, ``anthropic``).

The gateway sends every request for the model to ``openrouter.ai`` with
``provider: {order: [slug], allow_fallbacks: false}``: that provider alone,
as asked (:func:`on_payload`, the adapters' last word on the body: Chat
Completions and Anthropic Messages). When it can't serve the request
OpenRouter answers with an error, and the model's own fallbacks go on from
there. A body naming ``provider`` already goes as it came. Only a key's
provider at ``openrouter.ai`` takes one (:func:`picks_upstream`).

Set with ``PUT /api/gateway/model-upstreams``; the upstreams a model may be
sent to are OpenRouter's public list (:func:`endpoints`, no key sent), read
on ``GET /api/gateway/model-upstreams/endpoints``.
"""
from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import quote, urlparse

from openprogram.host._platform.language import explained

#: The host whose provider routing field a model's upstream is sent as.
HOST = "openrouter.ai"
#: The key a provider's picks are kept under in its config.
KEY = "model_upstreams"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*){0,3}$")
_AUTO = ("", "auto", "default", "off", "none", "openrouter")


class UpstreamError(ValueError):
    """An upstream that can't be set, or a list that can't be read."""


def _providers() -> dict[str, dict[str, Any]]:
    from openprogram.models.providers.settings.config_read import read_providers_config
    return read_providers_config()


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


def picks_upstream(provider: str) -> bool:
    """Whether ``provider``'s models can each be given an upstream at
    OpenRouter: one whose API is at ``openrouter.ai`` (magpie ``PicksUpstream``)."""
    from openprogram.models.providers.settings.storage import _resolve_base_url
    try:
        base = _resolve_base_url(provider) or ""
    except Exception:  # noqa: BLE001 - a provider with no base takes none
        return False
    return _host(base) == HOST


def clean(value: Any) -> str:
    """An upstream as the user wrote it: ``""`` (also auto, default, off,
    none, openrouter) for OpenRouter's choice, else a slug, lower-cased
    (magpie ``CleanUpstream``)."""
    text = str(value or "").strip().lower()
    if text in _AUTO:
        return ""
    if len(text) > 80 or not _SLUG.match(text):
        raise explained(UpstreamError(f"{text!r} is no provider of OpenRouter's: give its slug, as deepinfra or deepinfra/fp4"),
                        f"{text} 不是 OpenRouter 的服务商：请填写它的标识，例如 deepinfra 或 deepinfra/fp4")
    return text


def model_upstream(provider: str, model: str) -> str:
    """The upstream picked for ``provider``'s ``model``, ``""`` for OpenRouter's own choice."""
    if not provider or not model:
        return ""
    raw = (_providers().get(provider) or {}).get(KEY)
    value = raw.get(model) if isinstance(raw, dict) else None
    return value if isinstance(value, str) else ""


def upstreams(provider: str) -> dict[str, str]:
    """Every pick of ``provider``, ``{model: slug}``."""
    raw = (_providers().get(provider) or {}).get(KEY)
    return {str(k): v for k, v in raw.items() if isinstance(v, str) and v} if isinstance(raw, dict) else {}


def set_model_upstream(ref: str, slug: Any) -> dict[str, str]:
    """Send a provider's model, ``provider/model``, to the upstream ``slug`` at
    OpenRouter; ``""`` gives it OpenRouter's own choice back (magpie
    ``SetModelUpstream``). The provider's picks as kept."""
    provider, _, model = str(ref or "").strip().partition("/")
    if not provider or not model:
        raise explained(UpstreamError("name the model as provider/model"), "请把模型写成 服务商/模型 的形式")
    slug = clean(slug)
    if slug and not picks_upstream(provider):
        raise explained(UpstreamError(f"{provider} is not OpenRouter: only a model of a provider at openrouter.ai can be "
                                      "sent to one of its providers"),
                        f"{provider} 不是 OpenRouter：只有 openrouter.ai 服务商的模型可以指定由它的某个服务商处理")
    from openprogram.state.user.config import update_config

    def change(cfg: dict[str, Any]) -> None:
        pcfg = cfg.setdefault("providers", {}).setdefault(provider, {})
        kept = {k: v for k, v in (pcfg.get(KEY) or {}).items() if k != model}
        if slug:
            kept[model] = slug
        if kept:
            pcfg[KEY] = kept
        else:
            pcfg.pop(KEY, None)
    update_config(change)
    return upstreams(provider)


def upstream_of(model: Any) -> str:
    """The upstream picked for the model a request goes out on, when it goes
    to OpenRouter (magpie ``UpstreamOf``): ``""`` for any other host or model."""
    if _host(str(getattr(model, "base_url", "") or "")) != HOST:
        return ""
    return model_upstream(str(getattr(model, "provider", "") or ""), str(getattr(model, "id", "") or ""))


def with_upstream(params: dict[str, Any], model: Any) -> Optional[dict[str, Any]]:
    """``params`` with OpenRouter's provider routing field naming the model's
    upstream (magpie ``openRouterUpstream``), as the SDKs carry a field of
    their own: in ``extra_body``. ``None`` (left as it is) when the model has
    none, goes elsewhere, or the body names a provider already."""
    up = upstream_of(model)
    extra = params.get("extra_body") if isinstance(params.get("extra_body"), dict) else {}
    if not up or "provider" in params or "provider" in extra:
        return None
    return {**params, "extra_body": {**extra, "provider": {"order": [up], "allow_fallbacks": False}}}


def on_payload(previous: Any = None):
    """The ``on_payload`` hook a gateway request is sent with: ``previous``'s
    word first, then the upstream named."""
    def named(params: Any, model: Any) -> Any:
        return (with_upstream(params, model) or params) if isinstance(params, dict) else params

    def hook(params: Any, model: Any) -> Any:
        changed = previous(params, model) if previous is not None else None
        if hasattr(changed, "__await__"):
            # an async hook before: its word awaited, then the upstream named
            async def later() -> Any:
                got = await changed
                return named(params if got is None else got, model)
            return later()
        return named(params if changed is None else changed, model)
    return hook


def endpoints(ref: str, timeout: float = 15.0) -> list[dict[str, Any]]:
    """The providers OpenRouter serves ``provider/model`` from, read from its
    public ``/models/<id>/endpoints`` list, no key sent (magpie
    ``OpenRouterEndpoints``): each ``{slug, name, quant, context, input,
    output}``, prices in dollars a million tokens."""
    import httpx

    from openprogram.host.security.safe_http import safe_client
    provider, _, model = str(ref or "").strip().partition("/")
    if not provider or not model or ".." in model:
        raise explained(UpstreamError("name the model as provider/model"), "请把模型写成 服务商/模型 的形式")
    if not picks_upstream(provider):
        raise explained(UpstreamError(f"{provider} is not OpenRouter"), f"{provider} 不是 OpenRouter")
    url = f"https://{HOST}/api/v1/models/{'/'.join(quote(part, safe='') for part in model.split('/'))}/endpoints"
    try:
        # OpenRouter's fixed origin, as the provider's own model list is read
        with safe_client("provider.fixed_api", timeout=httpx.Timeout(timeout)) as client:
            reply = client.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise explained(UpstreamError(f"OpenRouter could not be reached: {exc}"), f"无法连接 OpenRouter：{exc}") from exc
    if reply.status_code != 200:
        raise explained(UpstreamError(f"OpenRouter answered {reply.status_code}"), f"OpenRouter 返回 {reply.status_code}")
    try:
        found = ((reply.json() or {}).get("data") or {}).get("endpoints") or []
    except ValueError as exc:
        raise explained(UpstreamError(f"OpenRouter's list can't be read: {exc}"), f"无法读取 OpenRouter 的列表：{exc}") from exc

    def per_m(value: Any) -> float:
        try:
            price = float(value)
        except (TypeError, ValueError):
            return 0.0
        return price * 1e6 if price > 0 else 0.0

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in found if isinstance(found, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            slug = clean(row.get("tag"))
        except UpstreamError:
            continue
        if not slug or slug in seen:
            continue
        seen.add(slug)
        pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
        entry: dict[str, Any] = {"slug": slug, "name": row.get("provider_name") or slug}
        for name, value in (("quant", row.get("quantization")), ("context", row.get("context_length")),
                            ("input", per_m(pricing.get("prompt"))), ("output", per_m(pricing.get("completion")))):
            if value:
                entry[name] = value
        out.append(entry)
    return out


__all__ = ["HOST", "UpstreamError", "clean", "endpoints", "model_upstream", "on_payload",
           "picks_upstream", "set_model_upstream", "upstream_of", "upstreams", "with_upstream"]
