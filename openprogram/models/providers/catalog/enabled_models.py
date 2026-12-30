"""Runtime model registry — built from the user's enabled models in config.

``ENABLED_MODELS`` holds ONLY the models the user has enabled (the full spec
rows persisted under config ``providers.<p>.models``) plus anything registered
dynamically at runtime (custom-model side-effect registration in the webui,
and the codex runtime-registration helper). Subscription providers no longer
seed rows at import — their default set is written to config as an enable at
login (``openprogram.models.auth.login_seed_models``). ``_load()`` reads those config spec
rows, fills
each row's missing api/base_url from the provider's ``providers/adapters/<p>/provider.json``
endpoints (row values win), and keys them ``"<key_prefix or provider>/<id>"``.

The dict object is MUTABLE and shared: dynamic writers do
``ENABLED_MODELS[k] = m`` in place. Public interface:
``from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS``.

An empty/missing config is a legal fresh-install state → empty registry.
"""
from __future__ import annotations

import logging

from openprogram.models import part_ports

from ..types import Model

_log = logging.getLogger(__name__)

#: This module's port: ``catalog_changed`` is told after every reload. The
#: gateway (above the catalogue) keeps outside agents' model lists and picks
#: in step with it; the Worker fills it as it starts (``interfaces/server/server.py``).
_port = part_ports.filled(__name__)


# 高速档声明表（用户裁决 2026-07-12：支持的写出来，其他的不写）。
# 只有两个家族有 fast：GPT 5.4/5.5/5.6/6.x 系（service_tier="priority"）
# 和 Claude Opus 4.6/4.7/4.8/5.x（speed:"fast" + beta 头）。按模型 id 判，
# 与线路无关——同一个模型经网关转售照样有高速档。若 models.dev 声明了
# speed_modes，则优先尊重其声明。
def _has_fast_mode(speed_modes: list[dict]) -> bool:
    return any(
        isinstance(m, dict) and (m.get("id") == "fast" or m.get("service_tier") == "priority")
        for m in speed_modes
    )


def default_fast(
    model_id: str,
    *,
    provider_id: str | None = None,
    speed_modes: list[dict] | None = None,
) -> bool:
    if speed_modes is not None:
        return _has_fast_mode(speed_modes)
    if provider_id:
        try:
            from .sources import models_dev
            if models_dev.lookup is not models_dev._DEFAULT_LOOKUP:
                row = models_dev.lookup(provider_id, model_id)
                modes = row.get("speed_modes") if isinstance(row, dict) else None
            else:
                modes = models_dev.lookup_speed_modes(provider_id, model_id)
            if isinstance(modes, list):
                return _has_fast_mode(modes)
        except Exception:  # noqa: BLE001 - optional metadata lookup falls back to id rules
            _log.debug("models_dev lookup failed for %s/%s in default_fast", provider_id, model_id, exc_info=True)
    mid = (model_id or "").lower().split("/")[-1]
    if mid.startswith(("gpt-5.4", "gpt-5.5", "gpt-5.6", "gpt-6")):
        return True
    return any(t in mid for t in (
        "opus-4-6", "opus-4-7", "opus-4-8",
        "opus-4.6", "opus-4.7", "opus-4.8",
        "opus-5",
    ))


def _hydrate_missing_limits(
    data: dict,
    provider_id: str,
    *,
    is_custom: bool = False,
) -> None:
    """Fill missing/zero ``context_window`` (and ``max_tokens``) from models.dev.

    A persisted row with an explicit positive ``context_window`` always wins.
    Otherwise, built-in providers check their own models.dev entry first and
    fall back to conservative cross-provider limits; custom gateways use only
    conservative cross-provider limits so unknown ids stay fail-closed.
    """
    if int(data.get("context_window", 0) or 0) > 0:
        return
    model_id = str(data.get("id") or "")
    if not model_id:
        return
    limits: dict | None = None
    try:
        from .sources import models_dev
        if not is_custom:
            row = models_dev.lookup(provider_id, model_id)
            if isinstance(row, dict) and int(row.get("context_window", 0) or 0) > 0:
                limits = {
                    "context_window": int(row["context_window"]),
                    **({"max_tokens": int(row["max_tokens"])} if int(row.get("max_tokens", 0) or 0) > 0 else {}),
                }
        if limits is None:
            limits = models_dev.conservative_limits(model_id)
    except Exception:
        limits = None
    if not limits:
        return
    ctx = int(limits.get("context_window", 0) or 0)
    if ctx > 0:
        data["context_window"] = ctx
    if int(data.get("max_tokens", 0) or 0) <= 0:
        out = int(limits.get("max_tokens", 0) or 0)
        if out > 0:
            data["max_tokens"] = out


def _build_model_from_row(
    row: dict,
    provider_id: str,
    endpoints: dict,
    *,
    base_url_override: str | None = None,
    hydrate_custom_limits: bool = False,
) -> Model:
    """A config spec row → Model. The row already carries most fields
    (incl. nested cost/headers/compat and usually ``api``); the provider's
    endpoint only fills api/base_url the row omits. Row values always win."""
    ep = endpoints.get(row.get("endpoint", "default")) or endpoints.get("default") or {}
    data = dict(row)
    data["provider"] = provider_id
    _hydrate_missing_limits(data, provider_id, is_custom=hydrate_custom_limits)
    # Reader tolerance for configs that never pass through the webui spec
    # migration (pure-CLI users): map the legacy models.dev flat keys onto the
    # Model schema. ``input_modalities`` → ``input`` (maps "pdf" → "document"
    # and filters to the schema's allowed values); flat ``*_cost`` → nested
    # ``cost``. A row that already carries ``input``/``cost`` wins.
    if "input" not in data and "input_modalities" in data:
        from ..shared.document_delivery import normalize_input_modalities
        data["input"] = normalize_input_modalities(data.get("input_modalities"))
    elif "input" in data and isinstance(data.get("input"), list):
        from ..shared.document_delivery import normalize_input_modalities
        data["input"] = normalize_input_modalities(data.get("input"))
    if "cost" not in data and any(
        k in data for k in ("input_cost", "output_cost", "cache_read_cost", "cache_write_cost")
    ):
        data["cost"] = {
            "input": float(data.get("input_cost", 0) or 0),
            "output": float(data.get("output_cost", 0) or 0),
            "cache_read": float(data.get("cache_read_cost", 0) or 0),
            "cache_write": float(data.get("cache_write_cost", 0) or 0),
            "source": "model_catalog",
        }
    if data.get("api") == "openai-completions" and not data.get("base_url") and ep.get("api") and ep.get("api") != "openai-completions":
        data["api"] = ep["api"]
    if not data.get("api"):
        data["api"] = ep.get("api", "openai-completions")
    if not data.get("base_url"):
        data["base_url"] = ep.get("base_url", "")
    if base_url_override:
        data["base_url"] = base_url_override
    # 高速档：配置行显式写了 fast 就听它的，没写或为空时按 models.dev / 声明表回填。
    if "fast" not in data or data.get("fast") is None:
        data["fast"] = default_fast(
            str(data.get("id") or ""),
            provider_id=provider_id,
            speed_modes=data.get("speed_modes") if isinstance(data.get("speed_modes"), list) else None,
        )
    return Model.model_validate(data)


def _load() -> dict[str, Model]:
    from ..settings.config_read import read_providers_config
    from .metadata import provider_endpoints
    from openprogram.models.auth.account.aliases import resolve

    merged: dict[str, Model] = {}
    try:
        providers_cfg = read_providers_config()
    except Exception:
        return merged
    cfg = providers_cfg or {}
    from openprogram.models.auth.provider_policy import UNSUPPORTED_PROVIDERS
    from .local import is_local_provider
    from . import remote_port
    for provider_id, pcfg in cfg.items():
        if provider_id in UNSUPPORTED_PROVIDERS:
            continue
        if not isinstance(pcfg, dict):
            continue
        # An alias config key (e.g. ``grok-subscription``) whose
        # canonical id is ALSO a config key would produce duplicate registry
        # rows — same model twice in the picker, twice in the sidebar. Skip
        # the alias's rows; the canonical key owns them. A lone alias key
        # (canonical absent) still loads and routes via its resolved
        # endpoints. get_model's alias fallback
        # keeps ``grok-subscription/...`` lookups resolving either way.
        canon = resolve(provider_id)
        if canon != provider_id and canon in cfg:
            continue
        enabled_rows = [
            row for row in (pcfg.get("models") or [])
            if isinstance(row, dict) and row.get("enabled") is not False
        ]
        if not enabled_rows:
            continue
        endpoints = provider_endpoints(provider_id)
        custom_base_url = None
        remote = remote_port if remote_port.is_remote(pcfg) else None
        if remote is not None:
            # another computer's OpenProgram: each model at the API its
            # provider speaks there, none while it is this one itself
            if remote.left_out(provider_id, pcfg):
                continue
        elif pcfg.get("source") == "custom" or is_local_provider(provider_id):
            from ..settings.storage import _resolve_base_url
            custom_base_url = _resolve_base_url(provider_id)
        for row in enabled_rows:
            try:
                m = _build_model_from_row(
                    row,
                    provider_id,
                    endpoints,
                    base_url_override=remote.row_base(pcfg, row) if remote is not None else custom_base_url,
                    hydrate_custom_limits=pcfg.get("source") == "custom",
                )
            except Exception:
                continue
            prefix = row.get("key_prefix") or provider_id
            merged[f"{prefix}/{m.id}"] = m
    return merged


def _load_initial() -> dict[str, Model]:
    # Hold any stale models.dev background refresh until module import completes
    # so importing enabled_models/catalog.models cannot deadlock with a refresh thread.
    from .sources import models_dev as _models_dev

    _models_dev.hold_background_refresh()
    try:
        return _load()
    finally:
        _models_dev.release_background_refresh()


ENABLED_MODELS: dict[str, Model] = _load_initial()


def reload() -> dict[str, Model]:
    """Rebuild the registry from the current config spec rows, in place.

    Clears and repopulates the SAME ``ENABLED_MODELS`` dict object (never
    rebinds the name) so every module that did
    ``from ...enabled_models import ENABLED_MODELS`` sees the update —
    and dynamic writers' entries survive only if config still carries them.
    Called after a config write that changes enabled model specs (e.g. the
    Fetch/Refresh button).

    Returns the same dict for convenience.
    """
    fresh = _load()
    # The thinking fields import time fills in (catalog/models.py), so a
    # Refresh leaves the same picker a restart would.
    from ..settings.thinking_spec import apply_thinking_fields
    apply_thinking_fields(fresh)
    ENABLED_MODELS.clear()
    ENABLED_MODELS.update(fresh)
    # Outside agents connected to the model gateway keep a copy of the model
    # list and a picked model; both follow the change (through this module's port).
    changed = _port.get("catalog_changed")
    if changed is not None:
        try:
            changed()
        except Exception:  # noqa: BLE001 - the registry is rebuilt either way
            _log.debug("model gateway not told the catalog changed", exc_info=True)
    return ENABLED_MODELS


def register_model_from_config(provider: str, model_id: str) -> bool:
    """Look ``model_id`` up in the user's config rows for ``provider`` and,
    if present, insert a ``Model`` row into ``ENABLED_MODELS`` so
    ``providers.get_model`` finds it. Reads the enabled spec rows
    (``providers.<p>.models``) first, falling back to the legacy
    ``custom_models`` key for a not-yet-migrated config.

    Side-effect on the module-level registry — deliberate. The
    alternative is plumbing custom-model metadata through every
    callsite that goes "look up Model row → read context_window /
    cost / modalities". Registering once at runtime-construction
    time is the smallest change that makes the registry the single
    source of truth.

    Returns ``True`` when a registration happened, ``False`` when the
    model wasn't found (genuine unknown id → caller re-raises).
    """
    try:
        from .metadata import default_api_for, provider_endpoints
        from ..settings.storage import _read_providers_cfg, _resolve_base_url
        from ..types import ModelCost
    except Exception:
        return False

    from openprogram.models.auth.provider_policy import UNSUPPORTED_PROVIDERS
    if provider in UNSUPPORTED_PROVIDERS:
        return False
    cfg_pcfg = _read_providers_cfg().get(provider, {})

    # Enabled spec rows are full Model specs (same shape ``_load`` consumes) —
    # validate one directly if present.
    spec = next(
        (r for r in (cfg_pcfg.get("models") or []) if r.get("id") == model_id),
        None,
    )
    if spec is not None:
        from . import remote_port as remote_openprogram
        if remote_openprogram.is_remote(cfg_pcfg) and remote_openprogram.left_out(provider, cfg_pcfg):
            return False
        try:
            m = _build_model_from_row(
                spec,
                provider,
                provider_endpoints(provider),
                base_url_override=(
                    remote_openprogram.row_base(cfg_pcfg, spec)
                    if remote_openprogram.is_remote(cfg_pcfg)
                    else _resolve_base_url(provider)
                    if cfg_pcfg.get("source") == "custom"
                    else None
                ),
                hydrate_custom_limits=cfg_pcfg.get("source") == "custom",
            )
        except Exception:
            return False
        prefix = spec.get("key_prefix") or provider
        ENABLED_MODELS[f"{prefix}/{m.id}"] = m
        return True

    # Legacy custom_models (flat shape) — fallback for a not-yet-migrated config.
    raw = next(
        (c for c in (cfg_pcfg.get("custom_models") or []) if c.get("id") == model_id),
        None,
    )
    if not raw:
        return False

    from ..shared.document_delivery import normalize_input_modalities
    api = raw.get("api") or default_api_for(provider) or "openai-completions"
    inputs: list[str] = normalize_input_modalities(raw.get("input_modalities") or ["text"])
    # Cost is optional — only stamp the fields the row actually has,
    # default 0.0 for missing keys so ModelCost validates.
    cost = ModelCost(
        input=float(raw.get("input_cost", 0) or 0) if "input_cost" in raw else None,
        output=float(raw.get("output_cost", 0) or 0) if "output_cost" in raw else None,
        cache_read=float(raw.get("cache_read_cost", 0) or 0) if "cache_read_cost" in raw else None,
        cache_write=float(raw.get("cache_write_cost", 0) or 0) if "cache_write_cost" in raw else None,
        source="configured" if all(
            name in raw for name in ("input_cost", "output_cost", "cache_read_cost", "cache_write_cost")
        ) else "unknown",
    )
    # Resolve through ``storage._resolve_base_url`` (user config → static
    # registry → models.dev) so the row gets the SAME normalised base the
    # rest of the pipeline uses — crucially the Anthropic-wire /v1 strip.
    # Reading models.dev raw here gave Anthropic providers a
    # ``…/anthropic/v1`` base, which the anthropic-messages layer then
    # doubled into ``…/v1/v1/messages`` → 404, so the model registered but
    # was unusable.
    base_url = _resolve_base_url(provider) or ""

    limits_row = {
        "id": model_id,
        "context_window": int(raw.get("context_window", 0) or 0),
        "max_tokens": int(raw.get("max_tokens", 0) or 0),
    }
    _hydrate_missing_limits(
        limits_row,
        provider,
        is_custom=cfg_pcfg.get("source") == "custom",
    )

    try:
        m = Model(
            id=model_id,
            name=str(raw.get("name") or model_id),
            api=api,
            provider=provider,
            base_url=base_url,
            reasoning=bool(raw.get("reasoning", False)),
            structured_output=raw.get("structured_output"),
            input=inputs,
            cost=cost,
            context_window=limits_row["context_window"],
            max_tokens=limits_row["max_tokens"],
            tool_output_weight=int(raw["tool_output_weight"]) if raw.get("tool_output_weight") else None,
        )
    except Exception:
        return False
    ENABLED_MODELS[f"{provider}/{model_id}"] = m
    return True


def use_model_in_process(provider: str, model_id: str) -> bool:
    """Make ``provider/model_id`` usable in this process without enabling it.

    For a run that names its model for one turn (``openprogram --print
    --model``): a model already known, or enabled in the config, is used as
    it is; otherwise the provider's model list is read (cached) and the row
    is put in this process's registry only. The config, and so the models
    the App shows as enabled, is not written. Returns whether the model is
    usable.
    """
    from openprogram.models.auto_ref import is_auto_provider
    from .models import get_model

    if is_auto_provider(provider):
        return True  # each turn names one of the enabled models
    if get_model(provider, model_id) is not None or register_model_from_config(provider, model_id):
        return True
    try:
        from .listed_models import spec_row_for
        from .metadata import provider_endpoints

        spec = spec_row_for(provider, model_id)
        if spec is None:
            return False
        model = _build_model_from_row(spec, provider, provider_endpoints(provider))
    except Exception:  # noqa: BLE001 - an unreadable row is a model not usable here
        return False
    ENABLED_MODELS[f"{spec.get('key_prefix') or provider}/{model.id}"] = model
    return True

