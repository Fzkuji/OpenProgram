"""Model-list dispatcher.

A provider that lists models in a way the generic OpenAI-compatible
``/v1/models`` fetcher can't handle ships a ``list_models.py`` in its own
directory (``openprogram/models/providers/adapters/<name>/list_models.py``) exposing:

    def fetch(provider_id: str, timeout: float) -> list[dict] | {"error": ...}

The dispatcher loads that by directory name — the same convention
``probe_thinking.probe()`` uses — so adding a provider needs no edit here; it
just drops a file in its own directory. Providers whose ``/v1/models`` is
standard don't ship the file and use the generic ``_fetch_openai_compat``
(kept here because it belongs to no single provider). See
``docs/design/providers/models/overview.md`` §4.1.

Each ``fetch`` returns either a list of model dicts (success) or a dict with an
``"error"`` key (failure, human-readable). ``fetch_and_normalize`` then:

1. Picks the source (per-provider ``list_models.fetch`` → anthropic-wire route
   → generic ``_fetch_openai_compat`` → custom-provider → error).
2. Normalises every response into one entry shape — pulling
   ``context_window`` / ``max_tokens`` from the several spellings upstreams
   use, lifting cost hints, carrying a fetcher's fast/thinking through, and
   deriving thinking via ``thinking_spec.derive_thinking_fields``.
3. (Refresh path) rotates the enabled spec rows via storage.
"""
from __future__ import annotations

import sys
from typing import Any

# Generic OpenAI-compatible /v1/models fetcher — the fallback for every
# provider that DOESN'T ship its own list_models.py. It belongs to no single
# provider, so it stays here rather than in a provider directory.
from openprogram.host._platform.language import tr
from openprogram.models.usage.probe_log import KIND_MODEL_LIST, probe
from .openai_compat import _fetch_openai_compat
import logging

_log = logging.getLogger(__name__)


def _load_fetcher(provider_id: str) -> Any:
    """Load ``providers.adapters.<dir>.list_models.fetch`` for a provider, or ``None``
    when it ships no such module (→ dispatcher falls back to the generic
    fetcher). Mirrors ``_load_probe``: directory name from the provider id,
    convention module ``list_models``, convention function ``fetch``."""
    dir_name = provider_id.replace("-", "_")
    name = f"openprogram.models.providers.adapters.{dir_name}.list_models"
    if name not in sys.modules and dir_name in _no_fetcher:
        return None
    try:
        mod = __import__(name, fromlist=["fetch"])
        return mod.fetch
    except (ImportError, AttributeError):
        # A failed import is not remembered by Python and searches the
        # package again; the provider list asks once per provider.
        _no_fetcher.add(dir_name)
        return None


#: Adapter directories that ship no ``list_models`` (shipped code: it does
#: not appear while the process runs).
_no_fetcher: set[str] = set()


# Cache probed reasoning results per Fetch (avoid calling probe() per model)
_probe_cache: dict[str, dict] = {}


def _load_probe(provider_id: str) -> Any:
    """Load and cache the probe_thinking.probe() for a provider."""
    if provider_id in _probe_cache:
        return lambda: _probe_cache[provider_id]
    try:
        dir_name = provider_id.replace("-", "_")
        mod = __import__(
            f"openprogram.models.providers.adapters.{dir_name}.probe_thinking",
            fromlist=["probe"],
        )
        results = mod.probe()
        _probe_cache[provider_id] = results
        return lambda: results
    except (ImportError, AttributeError):
        _probe_cache[provider_id] = {}
        return None


@probe(KIND_MODEL_LIST)
def fetch_and_normalize(provider_id: str, timeout: float = 15.0) -> dict[str, Any]:
    """Dispatch to a provider-specific fetcher and normalise the result
    into the catalog row shape — WITHOUT any persistence.

    This is the pure "hit the official API and enrich" half of the old
    Fetch flow, reused by the live-browse path (``listing.list_models_for_provider``)
    so opening the settings page queries the provider live instead of
    reading a persisted snapshot.

    Returns ``{"models": [...]}`` on success or ``{"error": "..."}`` on
    failure. Never persists.
    """
    from openprogram.models.auth.provider_policy import UNSUPPORTED_PROVIDERS, API_KEY_REQUIRED, API_KEY_REQUIRED_ZH
    if provider_id in UNSUPPORTED_PROVIDERS:
        return {"error": tr(API_KEY_REQUIRED, API_KEY_REQUIRED_ZH)}
    from openprogram.models.providers.settings.thinking_spec import derive_thinking_fields

    from openprogram.models.providers.catalog.metadata import FETCH_MODELS_PROVIDERS, default_api_for, label_for
    from openprogram.models.providers.catalog.sources import enrich as _enrich_from_community

    from openprogram.models.providers.catalog import remote_port
    # another computer's OpenProgram: its gateway's own list, each model on
    # the API its provider speaks there (gateway/remote_openprogram.py)
    remote = remote_port.is_remote_id(provider_id)
    fetcher = remote_port.fetch_models if remote else None
    if fetcher is None:
        fetcher = _load_fetcher(provider_id)
    # Providers that speak the Anthropic Messages wire format (minimax,
    # minimax-cn, …) expose Anthropic's GET /v1/models with x-api-key —
    # the OpenAI-compatible GET /models 404s on their /anthropic host.
    # Route them to the (now base_url-aware) Anthropic fetcher before the
    # OpenAI-compat fallback. anthropic's list_models.fetch is base_url-aware.
    if fetcher is None and default_api_for(provider_id) == "anthropic-messages":
        fetcher = _load_fetcher("anthropic")
    if fetcher is None and provider_id in FETCH_MODELS_PROVIDERS:
        fetcher = _fetch_openai_compat
    # Anything else with a resolvable base URL — custom (user-added)
    # providers AND models.dev community providers with no dir of their own —
    # gets the generic OpenAI-compatible fetcher, which resolves base_url +
    # key from config/AuthStore/catalogue. Without this fallthrough a
    # credentialed community provider never saw its real /v1/models (only the
    # models.dev snapshot), despite the listing advertising supports_fetch.
    # On failure the generic fetcher returns {"error": ...}, which
    # _browse_models degrades to the models.dev rows (never caches a failure
    # as success).
    if fetcher is None and default_api_for(provider_id) != "google-generative-ai":
        from openprogram.models.providers.settings.storage import _resolve_base_url
        if _resolve_base_url(provider_id):
            fetcher = _fetch_openai_compat
    if fetcher is None:
        return {"error": (
            tr(f"{label_for(provider_id)} has no list-models API available. "
               "Models are curated manually for this provider.",
               f"{label_for(provider_id)} 没有列出模型的 API，它的模型由人工维护。")
        )}

    raw = fetcher(provider_id, timeout)
    upstream_error: str | None = None
    stale = False
    if isinstance(raw, dict) and "error" in raw:
        upstream_error = str(raw["error"])
        supplied = raw.get("models")
        if isinstance(supplied, list) and supplied:
            raw = supplied
            stale = True
        else:
            from openprogram.models.providers.catalog.subscription_catalog import load_catalog

            cached, _ = load_catalog(provider_id)
            if cached:
                return {"models": cached, "stale": True, "error": upstream_error}
            return {"error": upstream_error}
    items = raw if isinstance(raw, list) else []
    if not items:
        from openprogram.models.providers.catalog.local import is_local_provider
        if is_local_provider(provider_id) and isinstance(raw, list):
            return {"models": []}
        return {"error": tr("No models returned", "没有返回模型")}

    models: list[dict[str, Any]] = []
    for it in items:
        if isinstance(it, str):
            models.append({"id": it, "name": it})
            continue
        if not isinstance(it, dict):
            continue
        mid = it.get("id") or it.get("name")
        if not mid:
            continue
        # OpenRouter and friends include extras; keep id+name and
        # basics. Anything missing here gets filled in below from the
        # ``sources.enrich`` community catalogue.
        from openprogram.models.providers.catalog.local_discovery import (
            DEFAULT_LOCAL_CONTEXT_WINDOW,
            derive_local_max_tokens,
            extract_context_window,
            infer_local_reasoning,
            infer_local_vision,
        )

        entry: dict[str, Any] = {
            "id": mid,
            "name": it.get("name") or mid,
        }
        ctx = extract_context_window(it)
        if ctx:
            entry["context_window"] = ctx
        # Some fetchers (DeepSeek, custom enrichers) supply a max-tokens
        # cap they know about — surface it instead of zeroing out the
        # column. OpenRouter / OpenAI ``/v1/models`` don't include this
        # natively so the conditional makes it a no-op there.
        mtok = it.get("max_tokens") or it.get("maxTokens") or it.get("output_token_limit")
        if mtok:
            try:
                entry["max_tokens"] = int(mtok)
            except (TypeError, ValueError, OverflowError):
                # Optional field; an unparseable value leaves the column empty.
                _log.debug("max tokens %r unparseable for %s", mtok, mid)
        raw_inputs = it.get("input") or it.get("input_modalities")
        has_image_input = isinstance(raw_inputs, list) and "image" in raw_inputs
        if it.get("vision") or has_image_input or "vision" in str(it.get("architecture", {})).lower():
            entry["vision"] = True
            entry["input"] = list(raw_inputs) if isinstance(raw_inputs, list) and raw_inputs else ["text", "image"]
        elif isinstance(raw_inputs, list) and raw_inputs:
            entry["input"] = list(raw_inputs)
        elif it.get("vision") is False:
            entry["vision"] = False
            entry["input"] = ["text"]
        reasoning_hint = bool(it.get("reasoning"))
        if "reasoning" in it:
            entry["reasoning"] = reasoning_hint
        elif reasoning_hint:
            entry["reasoning"] = True
        # Pass through cost hints when the fetcher computed them
        # (DeepSeek enricher does; vanilla OpenAI-compatible fetchers
        # don't). The catalog UI renders these inline.
        for cost_key in ("input_cost", "output_cost", "cache_read_cost", "cache_write_cost"):
            if cost_key in it:
                entry[cost_key] = it[cost_key]
        # Capability fields a fetcher resolved from the provider's own
        # account/models API are authoritative — carry them through so the
        # models.dev enrichment below can't overwrite them. Codex's endpoint
        # gives the real fast/thinking picker per model; models.dev only has
        # the public-API-platform guess. ``setdefault`` in enrich already
        # respects anything present here.
        for cap_key in (
            "fast", "thinking_levels", "default_thinking_level",
            "api_backend", "supports_backend_search", "description",
            "auto_compact_threshold_percent",
        ):
            if cap_key in it:
                entry[cap_key] = it[cap_key]
        if remote:
            # a remote OpenProgram's model: the API and address it is asked
            # on, whether it is a local model there, sanitized remote key
            # metadata, and the gateways it came through (remote_openprogram.py)
            for remote_key in (
                "api", "base_url", "remote_via", "remote_local",
                "remote_provider", "remote_provider_label", "remote_model_id",
                "remote_credentials", "remote_credential_strategy",
            ):
                if remote_key in it:
                    entry[remote_key] = it[remote_key]
        # Community enrichment: ask models.dev (and any other source
        # in ``sources._SOURCES``) for context window, output cap,
        # pricing, modalities, reasoning flag. Provider APIs like
        # DeepSeek's only return ``{id, owned_by}`` so without this
        # step their rows would land in the UI with all the numeric
        # columns at 0 — exactly the "什么都没有吗?" report we got
        # from the original DeepSeek launch.
        #
        # ``setdefault`` semantics: per-fetcher hints (e.g. a richer
        # ``/v1/models`` response from OpenRouter) win when both
        # sources have an opinion. We only fill in what the fetcher
        # didn't already populate.
        from openprogram.models.providers.catalog.local import is_local_provider
        community = {} if is_local_provider(provider_id) else _enrich_from_community(provider_id, mid)
        if is_local_provider(provider_id):
            entry.setdefault("context_window", DEFAULT_LOCAL_CONTEXT_WINDOW)
            entry.setdefault("max_tokens", derive_local_max_tokens(entry.get("context_window")))
            entry["tools"] = it.get("tools")
            if "reasoning" not in entry and infer_local_reasoning(mid):
                entry["reasoning"] = True
            if "vision" not in entry and "input" not in entry and infer_local_vision(mid):
                entry["vision"] = True
                entry["input"] = ["text", "image"]
            entry.setdefault("input", ["text", "image"] if entry.get("vision") else ["text"])
        for k, v in community.items():
            entry.setdefault(k, v)
        # Auto-detect reasoning capability from provider's probe module
        # if not already set by the fetcher or enrichment.
        if "reasoning" not in entry:
            try:
                _probe = _load_probe(provider_id)
                if _probe:
                    _probe_results = _probe()
                    _probe_info = _probe_results.get(mid, {})
                    if _probe_info.get("reasoning"):
                        entry["reasoning"] = True
            except Exception:
                # The probe is a provider plugin hint; without it reasoning
                # falls back to the name heuristic below.
                _log.debug("reasoning probe failed for %s", provider_id, exc_info=True)
        reasoning_hint = bool(entry.get("reasoning") or reasoning_hint)
        # Thinking capability: if the fetcher already extracted levels
        # from the API (e.g. Anthropic capabilities), keep them as
        # authoritative. Otherwise derive from thinking.json / catalog.
        if not entry.get("thinking_levels"):
            levels, default_lv, variant = derive_thinking_fields(
                provider_id, mid, reasoning_hint
            )
            if levels:
                entry["thinking_levels"] = levels
                if default_lv:
                    entry["default_thinking_level"] = default_lv
                if variant:
                    entry["thinking_variant"] = variant
        models.append(entry)

    if models and not stale:
        from openprogram.models.providers.catalog.subscription_catalog import save_catalog

        save_catalog(provider_id, models)
    result: dict[str, Any] = {"models": models}
    if upstream_error:
        result.update(error=upstream_error, stale=True)
    return result


def fetch_models_remote(provider_id: str, timeout: float = 15.0) -> dict[str, Any]:
    """Refresh entry point (the "Fetch Models" button).

    Semantics (per the enabled-models redesign): NO file persistence.
    Instead:

      1. force-refresh the live-browse cache for this provider so the
         settings page shows the freshest official-API list, and
      2. for every currently-ENABLED model of this provider that appears
         in that fresh browse result, overwrite its stored spec row in
         config (via the Task-2 spec-row machinery) so a stale enabled
         spec heals. Enabled models absent from the fresh result keep
         their stored spec (an upstream blip must not drop the user's
         selection).

    Returns ``{"fetched": N, "refreshed": [...]}``; when the credentialed
    official-API fetch errored, the same dict additionally carries
    ``"error"`` (rows may still be the models.dev fallback) so the UI can
    show the failure instead of a false "Fetched N".
    """
    from ..listing import _browse_models_with_error
    from openprogram.models.providers.settings.storage import (
        _cache_lock,
        _update_providers_cfg,
        _upsert_spec_row,
    )

    # ONE force-refresh browse (bypasses the short-TTL cache and re-primes it
    # for the settings page). This live result is also the upstream match
    # source — config-layered rows (offline custom providers) must NOT be
    # matched against, or a spec would "refresh" from its own stored copy and
    # defeat the absent-upstream guard.
    live, error = _browse_models_with_error(provider_id, force_refresh=True)
    by_id = {r.get("id"): r for r in live if r.get("id")}

    refreshed: list[str] = []
    added: list[str] = []
    catalogue_changed = False
    with _cache_lock:
        changed = False

        def refresh(cfg: dict) -> None:
            nonlocal changed, catalogue_changed
            pcfg = cfg.setdefault(provider_id, {})
            before_models = list(pcfg.get("models") or [])
            from openprogram.models.providers.catalog.subscription_catalog import SUBSCRIPTION_PROVIDERS

            from openprogram.models.providers.catalog.remote_port import is_remote
            # another OpenProgram's list is its enabled models: each is taken
            # here but one turned off here (magpie's Remote magpie)
            remote = is_remote(pcfg)
            auto_catalog = (provider_id in SUBSCRIPTION_PROVIDERS or remote) and bool(by_id) and not error
            disabled = set(pcfg.get("disabled_models") or [])
            existing_rows = {
                row.get("id"): row
                for row in (pcfg.get("models") or [])
                if isinstance(row, dict) and row.get("id")
            }
            if auto_catalog:
                # The subscription endpoint is authoritative. New ids become
                # usable automatically; explicit user disables remain tombstoned.
                remote_scope = str(pcfg.get("model_scope") or "all").strip().lower() if remote else "all"
                explicit_enabled = set(pcfg.get("remote_enabled_models") or []) if remote else set()
                local_enabled_refs: set[str] = set()
                if remote and remote_scope == "smart":
                    for other_pid, other_cfg in cfg.items():
                        if other_pid == provider_id or not isinstance(other_cfg, dict):
                            continue
                        if not other_cfg.get("enabled") or is_remote(other_cfg):
                            continue
                        for other_row in (other_cfg.get("models") or []):
                            if isinstance(other_row, dict) and other_row.get("id") and other_row.get("enabled") is not False:
                                local_enabled_refs.add(f"{other_pid}/{other_row['id']}")
                        for other_mid in (other_cfg.get("enabled_models") or []):
                            if other_mid:
                                local_enabled_refs.add(f"{other_pid}/{other_mid}")

                kept_remote_ids: set[str] = set()
                for mid, fresh in by_id.items():
                    if mid in disabled:
                        continue
                    if remote and remote_scope == "local" and not fresh.get("remote_local"):
                        continue
                    if (
                        remote
                        and remote_scope == "smart"
                        and not fresh.get("remote_local")
                        and mid in local_enabled_refs
                        and mid not in explicit_enabled
                    ):
                        continue
                    kept_remote_ids.add(mid)
                    spec = {
                        key: value for key, value in fresh.items()
                        if key != "enabled"
                    }
                    spec["source"] = "subscription-catalog"
                    _upsert_spec_row(pcfg, spec)
                    (refreshed if mid in existing_rows else added).append(mid)
                    changed = True
                # Retire models removed from a successful official catalogue
                # (or filtered out by a remote's model_scope), while preserving
                # manual/custom rows.
                pcfg["models"] = [
                    row for row in (pcfg.get("models") or [])
                    if (row.get("id") in kept_remote_ids if remote else row.get("id") in by_id)
                    or row.get("source") == "manual"
                    or (pcfg.get("source") == "custom" and not remote)
                ]
                catalogue_changed = before_models != pcfg.get("models", [])
                return
            enabled_ids = [
                row.get("id")
                for row in (pcfg.get("models") or [])
                if row.get("id")
            ] or list(pcfg.get("enabled_models") or [])
            for mid in enabled_ids:
                fresh = by_id.get(mid)
                if not fresh:
                    continue
                spec = {key: value for key, value in fresh.items() if key != "enabled"}
                _upsert_spec_row(pcfg, spec)
                refreshed.append(mid)
                changed = True

            catalogue_changed = before_models != pcfg.get("models", [])

        _update_providers_cfg(refresh)

    if catalogue_changed:
        # The worker may refresh while a browser or desktop window is already
        # open.  Push only an invalidation hint; each client then re-reads the
        # canonical HTTP endpoints instead of trusting event payload data.
        try:
            from openprogram.state.event_sink import emit_ws_frame

            emit_ws_frame({
                "type": "provider_models_changed",
                "data": {"provider": provider_id},
            })
        except Exception:
            # Only a refresh hint; clients re-read the catalogue on next load.
            _log.debug("provider_models_changed not emitted for %s", provider_id, exc_info=True)

    out = {
        "provider": provider_id,
        "fetched": len(live),
        "refreshed": refreshed,
        "added": len(added),
    }
    if error:
        out["error"] = error
    return out


__all__ = ["fetch_models_remote", "fetch_and_normalize", "_load_fetcher"]
