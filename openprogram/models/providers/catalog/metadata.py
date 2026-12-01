"""Provider-level metadata: display labels, env-var mappings, default
API routes, configured-status detection.

Two-layer source of truth:

  1. **Community catalogue** (``sources.models_dev``) — 135 providers
     with normalised ``label`` / ``env_var`` / ``base_url`` / ``doc_url``.
     This is the *default* answer for any provider we don't have a
     manual override for. New providers on models.dev appear
     automatically the moment the in-process 1h TTL cache refreshes.

  2. **Manual overrides** below — only entries here that *differ from
     what models.dev says* genuinely need to live in code. The legacy
     full-set tables (21 providers, hand-maintained) collapsed down
     to the handful where we want to:
       * pin a friendlier label (e.g. "MiniMax (CN)" vs upstream's "Minimax"),
       * declare a provider that isn't on models.dev,
       * route a fetched row through a non-standard API id.

The public lookup functions (``label_for``, ``env_var_for``,
``default_api_for``) check overrides first and fall through to
``sources.models_dev``. That's why the override dicts are short.
"""
from __future__ import annotations

import json
import logging
import shutil
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any


# Display labels for provider ids. Anything not listed falls back to
# models.dev's ``name`` field, then a prettified id ("amazon-bedrock"
# -> "Amazon Bedrock") as a last resort.
from .local import LOCAL_PROVIDERS, is_local_provider

PROVIDER_LABELS: dict[str, str] = {
    **{pid: info[0] for pid, info in LOCAL_PROVIDERS.items()},
    "openai": "OpenAI",
    "openai-codex": "OpenAI Codex",
    "anthropic": "Anthropic",
    "google": "Google AI",
    "gemini-subscription": "Gemini CLI",
    "azure-openai-responses": "Azure OpenAI",
    "amazon-bedrock": "Amazon Bedrock",
    "openrouter": "OpenRouter",
    "groq": "Groq",
    "cerebras": "Cerebras",
    "mistral": "Mistral",
    # MiniMax ships two regions (minimax.io = International, minimaxi.com
    # = China) × two billing modes (pay-as-you-go API vs the "Token Plan"
    # coding-plan subscription). Label by region word, not the bare domain
    # — "International" / "CN" reads at a glance where ".io" vs ".com"
    # doesn't. (The two -coding-plan ids come from models.dev; their
    # labels apply via label_for() now that the community tier routes through
    # the override map too.)
    "minimax": "MiniMax (International)",
    "minimax-cn": "MiniMax (CN)",
    "minimax-coding-plan": "MiniMax Token Plan (International)",
    "minimax-cn-coding-plan": "MiniMax Token Plan (CN)",
    "huggingface": "HuggingFace",
    "github-copilot": "GitHub Copilot",
    "kimi-coding": "Kimi Coding",
    "vercel-ai-gateway": "Vercel AI Gateway",
    "opencode": "OpenCode",
    # Zen 的姊妹线路：Go 订阅走 /zen/go/v1，模型集与计费都和 Zen 分开。
    "opencode-go": "OpenCode Go",
    "deepseek": "DeepSeek",
    "atlascloud": "Atlas Cloud",
    # Claude via local HTTP proxy daemon (replaces the old Claude Code
    # CLI provider). Tools come from OpenProgram's own registry instead
    # of the CLI's built-ins.
    "xai-subscription": "Grok Subscription",
    # CLI-backed:
    "gemini-cli": "Gemini CLI",
}


# CLI-backed providers aren't in the HTTP provider registry. Currently
# empty: 'gemini-cli' historically lived here, but it shares one
# Runtime + auth flow with 'gemini-subscription' (the Cloud Code Assist
# endpoint), so listing it separately just duplicated the row. New
# CLI-only backends with no HTTP counterpart can be added back here.
CLI_PROVIDERS: list[dict[str, Any]] = []


# Providers whose base URL speaks the OpenAI-compatible /v1/models
# listing (Bearer auth, standard {data:[{id:...}]} response). Everything
# else either has no public listing or uses a custom auth / response
# shape and so ships its own ``providers/adapters/<name>/list_models.py`` instead.
FETCH_MODELS_PROVIDERS = frozenset({
    *LOCAL_PROVIDERS,
    "openai",
    "openrouter",
    "groq",
    "cerebras",
    "mistral",
    "huggingface",
    "kimi-coding",
    "minimax",
    "minimax-cn",
    "vercel-ai-gateway",
    "deepseek",
    "atlascloud",
    # Excluded deliberately:
    #   anthropic      — /v1/models uses x-api-key header, not Bearer
    #   google*        — custom endpoints / OAuth
    #   azure-*        — needs deployment name not model id
    #   amazon-bedrock — AWS SigV4
    #   openai-codex   — ChatGPT backend, no public listing (403)
    #   github-copilot — private OAuth with custom headers
    #   opencode       — not verified; add if/when tested
})




# Manual override for the ``api`` (wire / stream-function id) a
# provider's fetched/custom models route through. **Normally empty.**
# ``default_api_for`` derives the api from the provider's own static
# models (``enabled_models``), which always WINS for a single-api
# provider — so a fetched row matches the static catalogue and a stale
# entry here can't re-introduce drift. This table is therefore consulted
# ONLY when derivation is impossible:
#   * a multi-api provider (enabled_models lists several wires) that
#     needs a deliberate default routing choice; or
#   * a community provider with no static row AND no ``…/anthropic``
#     base for the heuristic to catch.
# To fix a single-api provider that's mislabelled, fix ``enabled_models``
# (regenerate) — an entry here would be ignored. Values must match a
# string registered in ``providers/catalog/register.py::register_builtins`` (a
# "custom" stamp has no stream function and drops the model from chat).
PROVIDER_DEFAULT_API: dict[str, str] = {}


def _shipped_provider_ids() -> set[str]:
    """Provider ids shipped in this package (the sidebar's static tier).

    Enumerated from ``providers/adapters/<dir>/provider.json`` files that declare an
    ``endpoints`` map — that's what separates a real dispatchable provider
    from a wire-format metadata dir (``openai_completions`` etc. ship a
    provider.json with thinking specs only).
    """
    return set(shipped_provider_ids())


def prettify_provider_id(provider_id: str) -> str:
    return " ".join(w.capitalize() for w in provider_id.replace("_", "-").split("-"))


def _models_dev_info(provider_id: str) -> dict[str, Any]:
    """Cached lookup against ``sources.models_dev.provider_info``.

    Lazy imported because ``sources`` is a sibling subpackage and a
    top-level import would form a circular-import path on cold start
    (sources → providers → sources). Always returns a dict to
    simplify call sites; ``{}`` on cache miss / network failure.
    """
    try:
        from openprogram.models.providers.catalog.sources import models_dev
    except Exception:
        return {}
    try:
        return models_dev.provider_info(provider_id) or {}
    except Exception:
        return {}


def label_for(provider_id: str) -> str:
    """Manual override → models.dev → prettified id. Manual override is
    only useful when we want a different display name from upstream
    (rare — most fall through to models.dev's clean ``name`` field)."""
    if provider_id in PROVIDER_LABELS:
        return PROVIDER_LABELS[provider_id]
    md = _models_dev_info(provider_id)
    if md.get("label"):
        return md["label"]
    return prettify_provider_id(provider_id)


def env_var_for(provider_id: str) -> str | None:
    """The variable that holds ``provider_id``'s key: the first one the
    provider's connection entry names (``auth/login/login_method_registry.py``),
    which falls back to the catalogue (models.dev); ``None`` when there is none."""
    from openprogram.models.auth.login.login_method_registry import env_vars
    names = env_vars(provider_id)
    return names[0] if names else None


def catalogue_env_var(provider_id: str) -> str | None:
    """The key variable models.dev names for ``provider_id``, or ``None``."""
    return _models_dev_info(provider_id).get("env_var")


def synthesized_env_var(provider_id: str) -> str:
    """Synthesised ``<ID>_API_KEY`` env-var LABEL for a custom provider with no
    real env-var mapping (e.g. ``frontier-intelligence`` →
    ``FRONTIER_INTELLIGENCE_API_KEY``). DISPLAY ONLY: runtime credentials
    resolve from the AuthStore keyed by provider id, never from this env var.
    Kept out of ``env_var_for`` so it can't leak into ``env_vars_for`` and
    flip ``is_configured`` for community providers."""
    slug = "".join(c if (c.isalnum() or c == "-") else "-" for c in provider_id)
    slug = slug.strip("-").upper().replace("-", "_")
    return f"{slug}_API_KEY" if slug else "API_KEY"


def _static_apis_for(provider_id: str) -> set[str]:
    """The set of wire ``api`` ids the provider's OWN static-registry
    models declare (``{}`` for a community-only provider).

    Prefers the self-contained ``providers/adapters/<p>/provider.json`` metadata
    (no ``ENABLED_MODELS`` read, breaks the providers<->webui circular dep);
    falls back to the legacy ``enabled_models.ENABLED_MODELS`` scan while both
    sources coexist during the migration.
    """
    try:
        apis = provider_apis(provider_id)
        if apis:
            return apis
    except Exception:
        # Fall back to the legacy ENABLED_MODELS scan below.
        _logger.debug("provider_apis unavailable for %s", provider_id, exc_info=True)
    try:
        from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
        return {m.api for m in ENABLED_MODELS.values() if m.provider == provider_id}
    except Exception:
        return set()


def default_api_for(provider_id: str) -> str | None:
    """Registered ``api`` id a provider's fetched/custom models dispatch
    through. **Derived**, not hand-maintained per provider, so a fetched
    row always routes the same way as that provider's static rows and
    can't drift:

      1. The provider's OWN static models' wire api, when unambiguous —
         the source of truth (``enabled_models``). This means a fetched
         model is stamped the SAME ``api`` as the static catalogue, so it
         can't route worse than the rows that already work.
      2. A manual override (``PROVIDER_DEFAULT_API``) — kept only for
         the irreducible cases: multi-api providers that need a routing
         choice, or community providers with no static row.
      3. Community heuristic: an Anthropic-compatible endpoint
         conventionally lives at ``…/anthropic[/v1]``. Detect it from the
         community base so a NEW Anthropic-wire provider works with zero
         code — the same gap that silently broke MiniMax's Token-Plan
         rows.

    Returns ``None`` when nothing matches; callers default to
    ``"openai-completions"`` for unknown OpenAI-compatible providers."""
    apis = _static_apis_for(provider_id)
    if len(apis) == 1:
        return next(iter(apis))
    if provider_id in PROVIDER_DEFAULT_API:
        return PROVIDER_DEFAULT_API[provider_id]
    base = (default_base_url_for(provider_id) or "").rstrip("/")
    if base.endswith("/anthropic") or base.endswith("/anthropic/v1"):
        return "anthropic-messages"
    return None


def default_base_url_for(provider_id: str) -> str | None:
    """Default API base URL for ``provider_id``. Pulled straight from
    models.dev's ``api`` field; static-registry ``Model.base_url`` is
    still preferred when the runtime has one baked in."""
    md = _models_dev_info(provider_id)
    return md.get("base_url")


_credential_status: ContextVar[frozenset[str] | None] = ContextVar("provider_credential_status", default=None)
#: Within a snapshot, every provider with any credential in the store
#: (withdrawn ones included); ``None`` when unknown.
_credential_rows: ContextVar[frozenset[str] | None] = ContextVar("provider_credential_rows", default=None)


def _credential_pools() -> tuple[frozenset[str], frozenset[str] | None]:
    """The providers with a usable credential, and every provider with any
    credential (``None`` when the store could not be listed)."""
    try:
        from openprogram.models.auth.credential_provider import get_credential_provider
        from openprogram.models.auth.account.aliases import resolve
        pools = [pool for pool in get_credential_provider().store.list_pools() if pool.credentials]
        return (frozenset(resolve(pool.provider_id) for pool in pools),
                frozenset(resolve(pool.provider_id) for pool in pools))
    except Exception:
        return frozenset(), None


def _credential_provider_ids() -> frozenset[str]:
    return _credential_pools()[0]


@contextmanager
def credential_status_snapshot():
    """Reuse credential presence only within one synchronous catalog read.

    The read also settles the provider placement and the config path once
    (both are asked per provider and cannot change within it)."""
    from openprogram.models.auth.login.login_method_registry import placement_snapshot
    from ..settings.config_read import config_path_snapshot
    with placement_snapshot(), config_path_snapshot():
        usable, rows = _credential_pools()
        token = _credential_status.set(usable)
        rows_token = _credential_rows.set(rows)
        try:
            yield
        finally:
            _credential_rows.reset(rows_token)
            _credential_status.reset(token)


def _no_stored_credential(provider_id: str) -> bool:
    """True when a snapshot is active and the store can hold no credential
    of any kind for ``provider_id``, so no key of it can resolve.

    The snapshot lists stored rows, company keys and the set variables of
    providers with an entry of their own; a set variable of a catalogue
    provider and a tool service's company keys are not in it, so those are
    left to the full resolution."""
    rows = _credential_rows.get()
    if rows is None:
        return False
    import os
    from openprogram.models.auth.account.aliases import resolve
    from openprogram.models.auth.env_api_keys import env_vars_for
    from openprogram.models.auth.services import _BY_ID
    canonical = resolve(provider_id)
    if canonical in rows or provider_id in _BY_ID or canonical in _BY_ID:
        return False
    names = set(env_vars_for(provider_id)) | set(env_vars_for(canonical))
    return not any((os.environ.get(name) or "").strip() for name in names)


def auth_store_has_credential(provider_id: str) -> bool:
    """True when OpenProgram's own auth store holds a credential for
    ``provider_id`` (alias-aware).

    Every native login — codex PKCE OAuth, github-copilot device-code,
    anthropic / gemini-subscription CLI-import — writes a Credential into
    this store (see ``auth/methods/``), and the store-backed runtimes
    authenticate from it (``manager.acquire_sync``). So a credential here
    is the most authoritative "configured" signal there is, independent of
    whether an env var or external CLI dotfile was also populated.
    """
    from openprogram.models.auth.account.aliases import resolve
    snapshot = _credential_status.get()
    return resolve(provider_id) in (snapshot if snapshot is not None else _credential_provider_ids())


def is_configured(provider_id: str) -> bool:
    """Is this provider usable (credential in our store, key present, CLI
    binary found, or local daemon responding).

    Detection tiers, in order:

    * **Auth store** — a credential saved by any native login (the
      authoritative signal; see :func:`auth_store_has_credential`).
    * CLI-backed providers — presence of their binary on PATH.
    * OpenAI Codex also accepts its shared CLI auth file.
    * Everything else — env-var key set.
    """
    # Authoritative: a credential in OpenProgram's own auth store. This is
    # where every native login (OAuth / device-code / CLI-import) lands and
    # what the store-backed runtimes (codex, gemini-subscription,
    # github-copilot, imported anthropic) read. Without this, a web/CLI
    # login that never also set an env var / external dotfile was reported
    # unconfigured and the chat model picker silently dropped its models.
    from openprogram.models.auth.provider_policy import UNSUPPORTED_PROVIDERS
    if provider_id in UNSUPPORTED_PROVIDERS:
        return False
    if is_local_provider(provider_id):
        return True
    if auth_store_has_credential(provider_id):
        return True
    # CLI-backed: binary presence decides.
    for cli in CLI_PROVIDERS:
        if cli["id"] == provider_id:
            return shutil.which(cli["cli_binary"]) is not None
    # openai-codex also counts when the Codex CLI's shared auth file exists
    # (~/.codex/auth.json) — same OpenAI account, even if we haven't stored
    # our own credential yet. (The store case is handled above.)
    if provider_id == "openai-codex":
        from pathlib import Path
        return (Path.home() / ".codex" / "auth.json").exists()
    # Key-based providers (incl. the Bedrock/Vertex cloud-credential chains):
    # the canonical is_configured — env-var key, or a satisfied cloud
    # chain. See docs/design/providers/auth/api-key-resolution-unification.md.
    from openprogram.models.auth.env_api_keys import (
        env_vars_for, is_configured as key_is_configured)
    if provider_id in ("amazon-bedrock", "google-vertex"):
        return key_is_configured(provider_id)
    if env_vars_for(provider_id):
        # The key is read from the store's rows; a provider without any is
        # not configured, which the snapshot already knows.
        return False if _no_stored_credential(provider_id) else key_is_configured(provider_id)
    # Custom (user-added) provider: no env-var mapping and no key concept in the
    # catalogue, so the community fall-through below would report it configured
    # unconditionally. It's configured only with a real credential — a pool
    # entry (the AuthStore check above) or its synthesised env var being set.
    from openprogram.models.providers.settings.storage import _is_custom_provider
    if _is_custom_provider(provider_id):
        import os
        return bool(os.environ.get(synthesized_env_var(provider_id)))
    # Anything else signs in only through OpenProgram (a subscription OAuth
    # or import such as xai-subscription, or a community provider whose key
    # would have been saved in the store): no credential checked above means
    # it is not set up, so a fresh install lists no provider as connected.
    return False


# ── provider.json endpoint metadata ──────────────────────────────
_logger = logging.getLogger(__name__)


def _read_provider_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise TypeError("provider metadata must be an object")
        return value
    except FileNotFoundError:
        return None
    except (OSError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
        _logger.warning(
            "provider metadata load failed",
            extra={
                "source": "provider_json",
                "path": str(path),
                "error_type": type(exc).__name__,
            },
        )
        return None


def _provider_dir(provider_id: str) -> Path | None:
    # Same hyphen->underscore resolution as provider_models._provider_dir, but
    # WITHOUT importing webui (that would re-create the cycle this module breaks).
    # Read-only: never creates a dir.
    from openprogram.models.providers.catalog.plugin_directories import find
    for name in (provider_id, provider_id.replace("-", "_")):
        d = find(name)
        if d is not None and (d / "provider.json").is_file():
            return d
    return None


# Shared provider wire mappings.
_WIRE_SIBLING: dict[str, str] = {}


def _endpoints(provider_id: str) -> dict:
    d = _provider_dir(_WIRE_SIBLING.get(provider_id, provider_id))
    if d is None:
        return {}
    metadata = _read_provider_json(d / "provider.json")
    return (metadata.get("endpoints") or {}) if metadata is not None else {}


def resolved_endpoints(provider_id: str) -> dict:
    """Endpoint map for a provider, resolving the empty-dir gap.

    Community / token-plan providers (``minimax-cn-coding-plan``) and
    alias-only providers (``grok-subscription`` → ``xai-subscription``) ship
    an EMPTY provider dir — no ``provider.json`` — so their own endpoints are
    ``{}`` and rows built off them get a hostless base_url. Fill order:

      1. The provider's own ``provider.json`` endpoints (unchanged path).
      2. Its alias target's endpoints (``grok-subscription`` inherits
         ``xai-subscription``'s api + base_url, so the row routes to the
         transport that resolves credentials under the canonical id).
      3. A synthetic ``{"default": {api, base_url}}`` from models.dev's
         base_url — with ``anthropic-messages`` when that base is an
         ``/anthropic`` endpoint, else ``openai-completions``.
    """
    eps = _endpoints(provider_id)
    if eps:
        return eps
    try:
        from openprogram.models.auth.account.aliases import resolve as _canon
        canon = _canon(provider_id)
    except Exception:
        canon = provider_id
    if canon != provider_id:
        eps = _endpoints(canon)
        if eps:
            return eps
    # A ``-coding-plan`` token-plan provider shares its region sibling's
    # wire (same account, same endpoint) — e.g. ``minimax-cn-coding-plan``
    # → ``minimax-cn``. Derive OFFLINE from the sibling's provider.json
    # before touching models.dev: the models.dev catalogue is an in-memory,
    # network-fetched, TTL cache that is EMPTY at cold import (and the
    # registry snapshots at import), so a network-only path silently yields
    # a hostless base_url in a fresh process.
    if provider_id.endswith("-coding-plan"):
        eps = _endpoints(provider_id[: -len("-coding-plan")])
        if eps:
            return eps
    base = (default_base_url_for(provider_id) or "").rstrip("/")
    if not base:
        return {}
    api = "anthropic-messages" if (
        base.endswith("/anthropic") or base.endswith("/anthropic/v1")
    ) else "openai-completions"
    return {"default": {"api": api, "base_url": base}}


def shipped_provider_ids() -> list[str]:
    """Ids of every provider shipped as ``providers/adapters/<dir>/provider.json``
    with a non-empty ``endpoints`` map. Dirs whose provider.json carries
    only wire-format metadata (thinking specs — ``openai_completions``,
    ``openai_responses``, ``google_gemini_cli``) are not providers a user
    can enable and are excluded by the endpoints check."""
    from openprogram.models.providers.catalog.plugin_directories import iter_dirs
    out: list[str] = []
    for d in iter_dirs():
        f = d / "provider.json"
        j = _read_provider_json(f)
        if j is None:
            continue
        if j.get("endpoints"):
            out.append(j.get("id") or d.name.replace("_", "-"))
    return out


def provider_endpoints(provider_id: str) -> dict:
    """Full endpoint map {name: {api, base_url}}, resolving empty provider
    dirs via alias / models.dev (see :func:`resolved_endpoints`)."""
    return resolved_endpoints(provider_id)


def provider_apis(provider_id: str) -> set[str]:
    return {e.get("api") for e in _endpoints(provider_id).values() if e.get("api")}


def provider_base_url(provider_id: str) -> str | None:
    eps = _endpoints(provider_id)
    ep = eps.get("default") or (next(iter(eps.values())) if eps else None)
    return ep.get("base_url") if ep else None
