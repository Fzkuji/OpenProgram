"""Persistence layer for provider / model configuration.

All reads and writes against ``~/.openprogram/config.json``'s ``providers``
sub-tree, plus the small helpers that resolve per-provider API keys and
base URLs from the same store. Config IO delegates to the canonical
reader/writer in ``openprogram.state.user.config`` (one read policy, one 0o600 write
path); the raw migration-free section read lives in ``config_read`` —
the registry loader uses that one so a reload never re-enters the spec
migration below.

The interesting domain logic lives here:

* the full-spec model rows under ``providers.<p>.models`` — the single
  source of truth the runtime registry loads — with
  ``_normalize_spec_row`` as the one choke point that stamps the
  Model-schema keys onto every persisted row;

* the one-time migration of legacy ``enabled_models``/``custom_models``
  configs into spec rows;

* custom (user-added) provider CRUD and per-provider config
  (base-URL override, manual model rows);

* ``_resolve_base_url`` — the layered base-URL resolution the fetchers
  and connectivity probes share.

The module-level ``_cache_lock`` serialises all read-modify-write
sequences. Same lock the legacy monolith used; sharing one process-
wide lock is fine because the config file is tiny.
"""
from __future__ import annotations

import copy
import logging
import threading
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

_log = logging.getLogger(__name__)


_cache_lock = threading.Lock()


# ---------------------------------------------------------------------------
# config.json IO
# ---------------------------------------------------------------------------

def _read_providers_cfg() -> dict[str, dict[str, Any]]:
    from openprogram.state.user import config as user_config
    providers = user_config.read_config().get("providers", {})
    # Migrate legacy configs from ANY reader, not just the settings UI:
    #   * why any-reader — a headless agent user with a legacy config never
    #     opens the settings page, so it must migrate on whatever reads config
    #     first (registry build, chat picker, connectivity check);
    #   * why safe to run this eagerly — the migration is idempotent (guarded
    #     to run once per process), reentrancy-guarded (its own reads don't
    #     recurse), and offline-capable (builds spec rows from the disk-cached
    #     models.dev catalogue and local provider.json), so it needs no
    #     network and can't loop or corrupt.
    _run_spec_migration_once(providers)
    return providers


def _write_providers_cfg(providers_cfg: dict[str, dict[str, Any]]) -> None:
    from openprogram.state.user import config as user_config
    user_config.update_config(lambda cfg: cfg.__setitem__("providers", providers_cfg))
    # Every mutation of ``providers.<p>.models`` (toggle enable/disable, custom-
    # model add/remove, fetch replace, migration backfill) routes through here.
    # Rebuild the in-memory registry in place so the chat picker
    # (``list_enabled_models`` → ``ENABLED_MODELS``) reflects the change without
    # a process restart. ``reload()`` reads config through the raw
    # ``config_read`` path (not ``_read_providers_cfg``), so it never
    # re-enters the migration guard.
    from openprogram.models.providers.catalog import enabled_models as _mg
    _mg.reload()


def _update_providers_cfg(mutator: Callable[[dict[str, Any]], Any]) -> Any:
    """Mutate the current providers subtree inside config.json's shared lock."""
    from openprogram.state.user import config as user_config

    result: Any = None

    def update(config: dict) -> None:
        nonlocal result
        providers = config.setdefault("providers", {})
        result = mutator(providers)

    user_config.update_config(update)
    from openprogram.models.providers.catalog import enabled_models as _mg

    _mg.reload()
    return result


# ---------------------------------------------------------------------------
# Full-spec model rows (config.providers.<p>.models) — write path + migration
#
# The target design persists the FULL spec of each user-enabled model under
# ``providers.<p>.models`` (list[dict]). The row shape is whatever the webui
# listing produces (``listing.spec_row_for`` copies it at enable time), minus
# the UI-only ``enabled`` flag; ``_normalize_spec_row`` below is the single
# choke point that stamps the Model-schema keys onto it. Nested ``cost`` (and
# headers/compat/key_prefix) ride along untouched — do NOT flatten cost.
#
# Spec rows are the single source of truth: ``toggle_model`` no longer writes
# the legacy ``enabled_models`` id list. The one-time migration below still
# READS legacy ``enabled_models``/``custom_models`` to backfill spec rows for
# existing configs (read-side compat).
# ---------------------------------------------------------------------------

# Model-schema Literal for input modalities — upstream "pdf" maps to "document";
# anything outside this set is filtered out when normalizing.
_MODEL_INPUT_MODALITIES = frozenset({"text", "image", "video", "audio", "document"})


def _normalize_spec_row(row: dict[str, Any]) -> dict[str, Any]:
    """Add Model-schema keys (``input``, nested ``cost``) to a display-shape
    spec row, derived from the models.dev flat keys the UI emits.

    A spec row is BOTH the UI-display row (flat ``input_modalities``/
    ``input_cost``/… keys the settings table renders) AND the runtime
    ``Model`` shape (nested ``cost``, ``input`` list). Those diverge:
    ``Model.model_validate`` ignores unknown keys, so a row carrying only the
    flat display keys validates as text-only with zero cost. This bridges the
    two by stamping the schema keys the runtime reads. Flat display keys stay
    (Pydantic ignores them). Idempotent — an already-``input`` row is untouched.
    Returns a shallow copy; never mutates the input.
    """
    from openprogram.models.providers.shared.document_delivery import normalize_input_modalities

    out = dict(row)
    if "input" not in out and out.get("vision") and "input_modalities" not in out:
        out["input"] = ["text", "image"]
    if "input" not in out and "input_modalities" in out:
        out["input"] = normalize_input_modalities(out.get("input_modalities"))
    elif "input" in out and isinstance(out.get("input"), list):
        out["input"] = normalize_input_modalities(out.get("input"))
    if "cost" not in out and any(
        k in out for k in ("input_cost", "output_cost", "cache_read_cost", "cache_write_cost")
    ):
        out["cost"] = {
            "input": float(out.get("input_cost", 0) or 0),
            "output": float(out.get("output_cost", 0) or 0),
            "cache_read": float(out.get("cache_read_cost", 0) or 0),
            "cache_write": float(out.get("cache_write_cost", 0) or 0),
            "source": "model_catalog",
        }
    if ("fast" not in out or out.get("fast") is None) and isinstance(out.get("speed_modes"), list):
        from openprogram.models.providers.catalog.enabled_models import default_fast

        out["fast"] = default_fast(str(out.get("id") or ""), speed_modes=out["speed_modes"])
    return out


def _upsert_spec_row(pcfg: dict[str, Any], spec: dict[str, Any]) -> None:
    # Every persisted spec row routes through here (toggle enable, login-enable
    # defaults, manual add, migration backfill). Normalize once at the choke
    # point so a row built from models.dev flat keys carries the Model-schema
    # ``input``/``cost`` the runtime reads. Idempotent for already-normalized rows.
    spec = _normalize_spec_row(spec)
    rows = pcfg.setdefault("models", [])
    mid = spec.get("id")
    for i, r in enumerate(rows):
        if r.get("id") == mid:
            rows[i] = spec
            return
    rows.append(spec)


def _remove_spec_row(pcfg: dict[str, Any], model_id: str) -> None:
    if "models" in pcfg:
        pcfg["models"] = [r for r in pcfg["models"] if r.get("id") != model_id]


# One-time storage migration ------------------------------------------------
# Runs on the first ``_read_providers_cfg`` of the process. Reentrancy guard:
# the migration itself reads config (models.dev / endpoint resolution paths),
# so without the guard it would recurse infinitely. ``_reset_spec_migration``
# is a test hook.
_spec_migration_done = False
_spec_migration_running = False


def _reset_spec_migration() -> None:
    global _spec_migration_done, _spec_migration_running
    _spec_migration_done = False
    _spec_migration_running = False


# Versioned second pass (config marker ``spec_migration_version``). Bump this
# whenever a new one-shot repair of already-migrated configs is needed; the
# pass runs once per machine (persisted marker), not once per process.
_SPEC_MIGRATION_VERSION = 3


def _run_spec_migration_once(providers: dict[str, dict[str, Any]]) -> None:
    global _spec_migration_done, _spec_migration_running
    if _spec_migration_done or _spec_migration_running:
        return
    _spec_migration_running = True
    try:
        # Probe a copy purely to decide whether a write is worth attempting;
        # the caller's dict must stay untouched here so the in-lock pass on the
        # fresh config (which may BE this dict) still sees the work to do.
        probe = copy.deepcopy(providers)
        changed = _migrate_specs(probe)
        repaired = _repair_over_merged_specs(probe)
        repaired = _repair_modality_cost_specs(probe) or repaired
    finally:
        _spec_migration_running = False
        _spec_migration_done = True
    if not (changed or repaired):
        return
    from openprogram.state.user import config as user_config

    persisted: dict[str, dict[str, Any]] = {}

    def migrate(config: dict) -> None:
        current = config.setdefault("providers", {})
        _migrate_specs(current)
        repaired_current = _repair_over_merged_specs(current)
        repaired_current = (
            _repair_modality_cost_specs(current) or repaired_current
        )
        if repaired_current:
            config["spec_migration_version"] = _SPEC_MIGRATION_VERSION
        persisted.clear()
        persisted.update(copy.deepcopy(current))

    user_config.update_config(migrate)
    # Keep the caller's dict in sync with what landed on disk — it is the
    # value _read_providers_cfg hands back to the process.
    providers.clear()
    providers.update(persisted)
    from openprogram.models.providers.catalog import enabled_models as _mg

    _mg.reload()


def _spec_migration_version() -> int:
    from openprogram.state.user import config as user_config
    try:
        return int(user_config.read_config().get("spec_migration_version", 0) or 0)
    except Exception:
        return 0


def _bump_spec_migration_version() -> None:
    from openprogram.state.user import config as user_config
    user_config.update_config(
        lambda cfg: cfg.__setitem__("spec_migration_version", _SPEC_MIGRATION_VERSION)
    )


def _repair_over_merged_specs(providers: dict[str, dict[str, Any]]) -> bool:
    """One-shot repair of configs the v1 bulk-merge over-populated.

    The v1 ``_migrate_specs`` merged EVERY ``custom_models`` row into
    ``providers.<p>.models`` tagged ``source: "manual"``. But for community
    providers ``custom_models`` was the whole upstream availability cache,
    not the user's enabled set — so the enabled-only registry/picker
    ballooned (openrouter: 399 rows for 3 enabled).

    Precise reversal: for each provider, DROP every row with
    ``source == "manual"`` whose id is NOT in that provider's legacy
    ``enabled_models``. This is exact because the only writer of a manual-
    tagged row is the v1 merge (``toggle_model`` enable writes a spec row with
    NO ``source`` key — the enable-time copy strips only ``enabled``).
    So a manual row not in ``enabled_models`` can only be a bulk-merge artefact,
    never a genuine user action. Rows without ``source`` (toggled since
    migration) and rows with id in ``enabled_models`` stay untouched. Rows
    tagged ``source: "migration-minimal"`` keep their semantics (id is in
    ``enabled_models`` by construction, so this pass never touches them).

    Runs once per machine, guarded by the persisted ``spec_migration_version``
    marker. Returns True if it pruned anything.
    """
    if _spec_migration_version() >= _SPEC_MIGRATION_VERSION:
        return False
    repaired = False
    for pcfg in providers.values():
        if not isinstance(pcfg, dict):
            continue
        rows = pcfg.get("models") or []
        if not rows:
            continue
        enabled = set(pcfg.get("enabled_models") or [])
        if not enabled:
            # No legacy ``enabled_models`` list → the v1 bulk-merge never
            # touched this provider, so every manual-tagged row here is a
            # genuine user action (``add_manual_model`` also writes
            # ``source: "manual"``). Pruning would silently delete the user's
            # hand-typed models on the next process start.
            continue
        kept = [
            r for r in rows
            if r.get("source") != "manual" or r.get("id") in enabled
        ]
        if len(kept) != len(rows):
            pcfg["models"] = kept
            repaired = True
    return repaired


def _repair_modality_cost_specs(providers: dict[str, dict[str, Any]]) -> bool:
    """v3 one-shot repair: rewrite pre-v3 spec rows that stored modalities/cost
    under models.dev flat keys the ``Model`` schema doesn't read.

    Rows written before ``_normalize_spec_row`` existed carry ``input_modalities``
    but no ``input`` (so the runtime saw text-only → image chats failed the
    modality validator) and flat ``input_cost``/``output_cost``/… but no nested
    ``cost`` (so cost read as zero). This converts each such row to the schema
    shape, normalizing ``input`` to the allowed Literal values (maps "pdf" →
    "document"), and
    DROPS the now-redundant flat keys so the persisted row is clean.

    Runs once per machine, guarded by the persisted ``spec_migration_version``
    marker (shared with the other v3 pass). Returns True if it rewrote anything.
    """
    if _spec_migration_version() >= _SPEC_MIGRATION_VERSION:
        return False
    _FLAT_COST_KEYS = ("input_cost", "output_cost", "cache_read_cost", "cache_write_cost")
    repaired = False
    for pcfg in providers.values():
        if not isinstance(pcfg, dict):
            continue
        for row in (pcfg.get("models") or []):
            if not isinstance(row, dict):
                continue
            touched = False
            norm = _normalize_spec_row(row)  # adds input/cost from the flat keys
            for k in ("input", "cost"):
                if k not in row and k in norm:
                    row[k] = norm[k]
                    touched = True
            # Drop the now-redundant flat display keys so the row is the clean
            # schema shape. (The settings table rebuilds display fields live
            # from browse rows; it never reads these off the persisted spec.)
            for k in ("input_modalities", "output_modalities", *_FLAT_COST_KEYS):
                if row.pop(k, None) is not None:
                    touched = True
            repaired = repaired or touched
    return repaired


def _minimal_spec_row(pid: str, mid: str, pcfg: dict[str, Any]) -> dict[str, Any]:
    """Offline-buildable spec row for a legacy enabled id.

    Built from what IS local: the provider's ``provider.json`` default
    endpoint (api/base_url), falling back to the user's saved ``base_url``
    override and ``openai-completions`` for a community provider with no
    dir. Thinking fields derive from ``thinking.json``. Tagged
    ``source: "migration-minimal"`` so the next online Refresh overwrites it
    (Refresh upserts by id regardless of source). Cost/context stay unset —
    they heal on that Refresh. This keeps existing users' enabled models
    resolvable offline after the enabled-only-registry migration instead of
    silently dropping to ``get_model → None``.
    """
    from openprogram.models.providers.catalog.metadata import provider_endpoints
    from openprogram.models.providers.settings.thinking_spec import derive_thinking_fields

    ep = provider_endpoints(pid).get("default") or {}
    api = ep.get("api") or "openai-completions"
    base_url = ep.get("base_url") or (pcfg.get("base_url") or "")
    row: dict[str, Any] = {
        "id": mid,
        "name": mid,
        "api": api,
        "base_url": base_url,
        "source": "migration-minimal",
    }
    levels, default_lv, variant = derive_thinking_fields(pid, mid, False)
    if levels:
        row["thinking_levels"] = levels
        if default_lv:
            row["default_thinking_level"] = default_lv
        if variant:
            row["thinking_variant"] = variant
    return row


def _models_dev_spec_row(pid: str, mid: str, pcfg: dict[str, Any]) -> dict[str, Any]:
    """Spec row for a legacy enabled id, built from providers-layer sources
    only: the models.dev row (name/context/cost/modalities — served from its
    disk cache when offline) layered under the ``_minimal_spec_row`` identity,
    endpoint, and thinking fields.

    With a models.dev hit the row is a full spec (the ``migration-minimal``
    heal marker comes off). Without one it stays the minimal row, which the
    next online Refresh overwrites.
    """
    row = _minimal_spec_row(pid, mid, pcfg)
    try:
        from openprogram.models.providers.catalog.sources import models_dev
        found = models_dev.lookup(pid, mid)
    except Exception:
        found = None
    if found:
        row.pop("source", None)
        merged = {**found, **row}
        if found.get("name"):
            merged["name"] = found["name"]
        row = merged
    return _normalize_spec_row(row)


def _migrate_specs(providers: dict[str, dict[str, Any]]) -> bool:
    """Backfill ``providers.<p>.models`` from existing config, once.

    For each provider:
      * every ``enabled_models`` id missing a spec row gets one — from the
        models.dev row when the id resolves there (``_models_dev_spec_row``),
        else a minimal offline row so the id still resolves without network;
        only ids for which even a minimal row can't be built stay in
        ``enabled_models`` (never dropped) with a warning;
      * a ``custom_models`` row is merged in tagged ``source: "manual"`` ONLY
        if its id is in this provider's legacy ``enabled_models``. The old
        Fetch flow cached a community provider's ENTIRE upstream model list in
        ``custom_models`` (openrouter: 399 rows for 3 enabled) — that key was
        an availability cache, never a "user enabled these" list, so merging
        all of it floods the enabled-only registry. Non-enabled custom rows
        stay put in the untouched ``custom_models`` key (rediscoverable via
        live browse); nothing is lost.

    Returns True if anything changed (caller persists).
    """
    changed = False
    for pid, pcfg in providers.items():
        if not isinstance(pcfg, dict):
            continue
        rows = pcfg.get("models") or []
        have = {r.get("id") for r in rows if r.get("id")}
        new_rows = list(rows)
        enabled = set(pcfg.get("enabled_models") or [])

        for mid in enabled:
            if mid in have:
                continue
            try:
                spec = _models_dev_spec_row(pid, mid, pcfg)
            except Exception:
                spec = None
            if spec is None:
                logging.getLogger(__name__).warning(
                    "spec migration: provider %s enabled model %r has no "
                    "resolvable spec — kept in enabled_models, no spec row",
                    pid, mid,
                )
                continue
            new_rows.append(spec)
            have.add(mid)
            changed = True

        for cm in (pcfg.get("custom_models") or []):
            cmid = cm.get("id")
            # Only genuinely-enabled custom rows enter the registry. The rest
            # are an availability cache, not user enablement — leave them in
            # custom_models.
            if not cmid or cmid in have or cmid not in enabled:
                continue
            new_rows.append({**cm, "source": "manual"})
            have.add(cmid)
            changed = True

        if changed and new_rows != rows:
            pcfg["models"] = new_rows
    return changed


# ---------------------------------------------------------------------------
# Custom (user-added) providers
# ---------------------------------------------------------------------------
#
# A "custom" provider is a config-only key the user creates from the settings
# page for an OpenAI-compatible endpoint we don't ship a dir/models.dev entry
# for. It's marked ``source: "custom"`` so the listing can surface it as a
# tier-3 sidebar row and the delete route can refuse to touch anything else.
# The runtime already builds Models from the spec rows under
# ``providers.<pid>.models`` (enabled_models.py), so once the row exists the
# provider works at runtime with no further code.

import re as _re

from openprogram.host._platform.language import said, tr

# kebab-case slug: lowercase alnum groups joined by single hyphens.
_SLUG_RE = _re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _slugify(text: str) -> str:
    """Derive a kebab-case slug id from a free-form name.

    lowercase → spaces/underscores to hyphens → drop anything outside
    [a-z0-9-] → collapse hyphen runs → trim leading/trailing hyphens.
    Returns "" when nothing survives (e.g. a CJK/emoji-only name).
    """
    s = text.strip().lower()
    s = _re.sub(r"[\s_]+", "-", s)
    s = _re.sub(r"[^a-z0-9-]", "", s)
    s = _re.sub(r"-+", "-", s)
    return s.strip("-")


def _normalize_label(text: str) -> str:
    """Trim, collapse internal space runs, and title-case all-lowercase words.

    Mixed-case words the user typed deliberately ("OpenAI", "vLLM") are left
    untouched — only a word that is entirely lowercase gets capitalized.
    """
    words = text.strip().split()
    return " ".join(w.capitalize() if w.islower() else w for w in words)


def _known_provider_ids() -> set[str]:
    """Tier-1 (static registry) + tier-2 (models.dev) provider ids."""
    from openprogram.models.providers import get_providers
    from ..catalog.metadata import shipped_provider_ids
    known = set(get_providers()) | set(shipped_provider_ids())
    try:
        from openprogram.models.providers.catalog.sources import models_dev
        known |= {p.get("id") for p in models_dev.list_providers() if p.get("id")}
    except Exception:
        # models.dev is an optional tier; the static registry still answers.
        _log.debug("models.dev provider ids unavailable", exc_info=True)
    return known


def _is_known_provider(provider_id: str) -> bool:
    return provider_id in _known_provider_ids()


def _id_taken(pid: str, cfg: dict[str, Any]) -> bool:
    """True when ``pid`` collides with a reserved alias, a known tier-1/tier-2
    provider id, or ANY existing config key.

    Used only by the derived-id auto-suffix loop, so an existing custom key
    counts as taken too — we suffix past it rather than clobber a provider the
    user already created. (The explicit-id path keeps its own overwrite-custom
    semantics inline.)"""
    from openprogram.models.auth.account.aliases import resolve as _resolve_alias
    if _resolve_alias(pid) != pid:
        return True
    if pid in _known_provider_ids():
        return True
    return pid in cfg


_CUSTOM_PROVIDER_APIS = frozenset({"openai-completions", "anthropic-messages"})
_UNSET = object()


def create_custom_provider(
    provider_id: str,
    label: str,
    base_url: str,
    *,
    local: bool = False,
    api: str = "openai-completions",
) -> dict[str, Any]:
    """Create a config-only custom provider. Returns ``{ok, ...}``.

    ``provider_id`` is optional. When blank the id is derived by slugifying
    ``label``; on collision the derived id gets a ``-2``/``-3``/… suffix until
    free (auto-resolve). An explicitly-passed id keeps the strict behavior:
    bad slug or collision → 400 (API compatibility). Writes the marker config
    ``providers.<id> = {enabled, source:"custom", label, base_url, api, models:[]}``
    through ``_write_providers_cfg`` (which reloads the runtime registry).
    """
    from openprogram.models.providers.catalog.metadata import prettify_provider_id

    explicit_id = (provider_id or "").strip().lower()
    label = _normalize_label(label or "")
    base_url = (base_url or "").strip()
    api_id = (api or "openai-completions").strip()
    if api_id not in _CUSTOM_PROVIDER_APIS:
        return {
            "ok": False,
            "error": tr(
                "api must be 'openai-completions' or 'anthropic-messages'",
                "api 必须是 openai-completions 或 anthropic-messages",
            ),
        }
    if not base_url:
        return {"ok": False, "error": tr("base_url is required", "必须提供 base_url")}

    if local:
        from ..catalog.local import validate_local_url
        try:
            validate_local_url(base_url)
        except ValueError as exc:
            return {"ok": False, "error": said(exc)}
        remote: dict[str, Any] = {}
    else:
        # another computer's OpenProgram: its gateway, every API at its
        # address (models/gateway/remote_openprogram.py)
        from openprogram.models.providers.catalog import remote_port
        remote = remote_port.describe(base_url)
        if remote.get("error"):
            return {"ok": False, "error": remote["error"]}
        base_url = remote.get("base_url") or base_url
    with _cache_lock:

        def create(cfg: dict[str, Any]) -> dict[str, Any]:
            from openprogram.models.auth.account.aliases import resolve as _resolve_alias

            pid = explicit_id
            if explicit_id:
                if not _SLUG_RE.match(pid):
                    return {
                        "ok": False,
                        "error": tr("id must be a kebab-case slug (a-z, 0-9, hyphens)", "id 必须由小写字母 a-z、数字和连字符组成"),
                    }
                if _resolve_alias(pid) != pid:
                    return {
                        "ok": False,
                        "error": tr(f"{pid!r} is a reserved alias — pick another id", f"{pid} 是保留的别名，请选择其他 ID"),
                    }
                if pid in _known_provider_ids() or (
                    isinstance(cfg.get(pid), dict)
                    and cfg[pid].get("source") != "custom"
                ):
                    return {
                        "ok": False,
                        "error": tr(f"provider {pid!r} already exists", f"服务商 {pid} 已存在"),
                    }
            else:
                base_pid = _slugify(label)
                if not base_pid:
                    return {
                        "ok": False,
                        "error": tr("name must contain letters or digits (a-z, 0-9)", "名称必须包含字母或数字（a-z、0-9）"),
                    }
                pid = base_pid
                n = 2
                while _id_taken(pid, cfg):
                    pid = f"{base_pid}-{n}"
                    n += 1
            cfg[pid] = {
                "enabled": True,
                "source": "custom",
                "local": local,
                "api": api_id,
                "label": label or prettify_provider_id(pid),
                "base_url": base_url,
                "models": [],
            }
            if remote.get("kind"):
                cfg[pid]["kind"] = remote["kind"]
            return {
                "ok": True,
                "id": pid,
                "label": cfg[pid]["label"],
                "base_url": base_url,
                "local": local,
                "api": api_id,
                **({"kind": remote["kind"]} if remote.get("kind") else {}),
            }

        result = _update_providers_cfg(create)
    if result.get("ok") and remote.get("kind"):
        # a paired computer's address: its device credential opens its
        # gateway, so no key is copied by hand
        from openprogram.models.providers.catalog import remote_port
        remote_port.added(result["id"], remote)
    return result


def delete_custom_provider(provider_id: str) -> dict[str, Any]:
    """Delete a custom provider's config key. Refuses non-custom providers.

    Leaves the AuthStore credential pool on disk (don't silently drop the
    user's key) — only the config marker + spec rows go. A last used model
    on the deleted id is forgotten too, so a new chat never starts on a
    provider that no longer exists.
    """
    pid = (provider_id or "").strip().lower()
    with _cache_lock:
        from openprogram.state.user import config as user_config

        result: dict[str, Any] = {}

        def delete(config: dict) -> None:
            nonlocal result
            providers = config.setdefault("providers", {})
            pcfg = providers.get(pid)
            if not isinstance(pcfg, dict) or pcfg.get("source") != "custom":
                result = {
                    "ok": False,
                    "error": tr(f"{pid!r} is not a custom provider", f"{pid} 不是自定义服务商"),
                }
                return
            del providers[pid]
            last = config.get("last_used_model")
            if isinstance(last, dict) and last.get("provider") == pid:
                config["last_used_model"] = {}
            result = {"ok": True, "id": pid, "removed": True}

        user_config.update_config(delete)
        from openprogram.models.providers.catalog import enabled_models as _mg

        _mg.reload()
        return result


def _is_custom_provider(provider_id: str) -> bool:
    """True when ``provider_id`` is a user-added custom provider
    (``providers.<pid>.source == "custom"``)."""
    pcfg = _read_providers_cfg().get(provider_id) or {}
    return isinstance(pcfg, dict) and pcfg.get("source") == "custom"


def add_manual_model(
    provider_id: str,
    model_id: str,
    name: str | None = None,
    *,
    context_window: int | None = None,
    max_tokens: int | None = None,
    vision: bool | None = None,
    input: list[str] | None = None,
    reasoning: bool | None = None,
    tools: Any = _UNSET,
) -> dict[str, Any]:
    """Add or update a manually-typed model id as an ENABLED spec row.

    For custom / local / dir-less providers whose ``/models`` endpoint is
    unavailable or lacks capability metadata, the user enters a model id and
    optional limits/capabilities (``context_window``, ``max_tokens``,
    ``vision`` / ``input``, ``reasoning``, ``tools``). Updating an existing id
    preserves unspecified fields and immediately reloads the runtime registry.

    Idempotent by id (upsert). Returns ``{ok, provider, model, spec}``.
    """
    from openprogram.models.providers.catalog.metadata import default_api_for
    from openprogram.models.providers.catalog.local_discovery import (
        DEFAULT_LOCAL_CONTEXT_WINDOW,
        derive_local_max_tokens,
        infer_local_reasoning,
        infer_local_vision,
    )
    from openprogram.models.providers.settings.thinking_spec import derive_thinking_fields
    from openprogram.models.providers.shared.document_delivery import normalize_input_modalities

    mid = (model_id or "").strip()
    if not mid:
        return {"ok": False, "error": tr("model id is required", "必须提供模型 ID")}
    from ..catalog.local import is_local_provider
    local = is_local_provider(provider_id)
    if any(value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0) for value in (context_window, max_tokens)):
        return {"ok": False, "error": tr("token limits must be positive integers", "token 上限必须是正整数")}
    if vision is not None and not isinstance(vision, bool):
        return {"ok": False, "error": tr("vision must be a boolean", "vision 必须是布尔值")}
    if reasoning is not None and not isinstance(reasoning, bool):
        return {"ok": False, "error": tr("reasoning must be a boolean", "reasoning 必须是布尔值")}
    if tools is not _UNSET and tools is not None and not isinstance(tools, bool):
        return {"ok": False, "error": tr("tools must be a boolean or null", "tools 必须是布尔值或空")}
    if input is not None and (not isinstance(input, list) or not all(isinstance(v, str) for v in input)):
        return {"ok": False, "error": tr("input must be a list of modalities", "input 必须是输入模态列表")}

    known_provider = _is_known_provider(provider_id)
    fallback_api = default_api_for(provider_id) or "openai-completions"
    fallback_base_url = _resolve_base_url(provider_id) or ""
    with _cache_lock:

        def add(cfg: dict[str, Any]) -> dict[str, Any]:
            if not known_provider and (
                cfg.get(provider_id, {}).get("source") != "custom"
            ):
                return {
                    "ok": False,
                    "error": tr(f"unknown provider {provider_id!r}", f"没有服务商 {provider_id}"),
                }
            pcfg = cfg.setdefault(provider_id, {})
            existing = next(
                (dict(r) for r in (pcfg.get("models") or []) if isinstance(r, dict) and r.get("id") == mid),
                None,
            )
            resolved_base_url = (
                fallback_base_url
                if pcfg.get("source") == "custom"
                else (pcfg.get("base_url") or fallback_base_url)
            )
            spec: dict[str, Any] = dict(existing) if existing else {}
            spec.update({
                "id": mid,
                "name": (name or "").strip() or spec.get("name") or mid,
                "api": pcfg.get("api") or spec.get("api") or fallback_api,
                "base_url": resolved_base_url or spec.get("base_url") or "",
                "source": "manual",
            })
            spec.pop("enabled", None)

            if context_window is not None:
                spec["context_window"] = context_window
            elif local and not spec.get("context_window"):
                spec["context_window"] = DEFAULT_LOCAL_CONTEXT_WINDOW

            if max_tokens is not None:
                spec["max_tokens"] = max_tokens
            elif local and not spec.get("max_tokens"):
                spec["max_tokens"] = derive_local_max_tokens(spec.get("context_window"))

            if tools is not _UNSET:
                spec["tools"] = tools
            elif local and "tools" not in spec:
                spec["tools"] = None

            # Modality / vision handling (keep ``vision`` and ``input`` synchronized).
            if input is not None:
                modalities = normalize_input_modalities(input)
                if vision is True and "image" not in modalities:
                    modalities = [*modalities, "image"]
                elif vision is False:
                    modalities = [m for m in modalities if m != "image"] or ["text"]
                spec["input"] = modalities
                spec["vision"] = "image" in modalities
            elif vision is not None:
                current_inputs = normalize_input_modalities(spec.get("input") or ["text"])
                if vision:
                    modalities = current_inputs if "image" in current_inputs else [*current_inputs, "image"]
                else:
                    modalities = [m for m in current_inputs if m != "image"] or ["text"]
                spec["input"] = modalities
                spec["vision"] = vision
            elif existing is None and local:
                inferred_vision = infer_local_vision(mid)
                spec["vision"] = inferred_vision
                spec["input"] = ["text", "image"] if inferred_vision else ["text"]
            else:
                current_inputs = normalize_input_modalities(
                    spec.get("input") or (["text", "image"] if spec.get("vision") else ["text"])
                )
                spec["input"] = current_inputs
                spec["vision"] = "image" in current_inputs

            # Thinking / reasoning flag handling.
            if reasoning is not None:
                spec["reasoning"] = reasoning
            elif existing is None and local:
                spec["reasoning"] = infer_local_reasoning(mid)
            else:
                spec["reasoning"] = bool(spec.get("reasoning", False))

            if spec["reasoning"]:
                levels, default_lv, variant = derive_thinking_fields(
                    provider_id, mid, True, api=spec.get("api")
                )
                if levels:
                    spec["thinking_levels"] = levels
                    if default_lv:
                        spec["default_thinking_level"] = default_lv
                    if variant:
                        spec["thinking_variant"] = variant
            else:
                spec.pop("thinking_levels", None)
                spec.pop("default_thinking_level", None)
                spec.pop("thinking_variant", None)

            _upsert_spec_row(pcfg, spec)
            saved = next(
                (r for r in (pcfg.get("models") or []) if isinstance(r, dict) and r.get("id") == mid),
                spec,
            )
            return {
                "ok": True,
                "provider": provider_id,
                "model": mid,
                "spec": {
                    "id": saved.get("id", mid),
                    "name": saved.get("name", mid),
                    "context_window": saved.get("context_window"),
                    "max_tokens": saved.get("max_tokens"),
                    "vision": bool(saved.get("vision") or "image" in (saved.get("input") or [])),
                    "input": list(saved.get("input") or ["text"]),
                    "reasoning": bool(saved.get("reasoning", False)),
                    "tools": saved.get("tools"),
                },
            }

        return _update_providers_cfg(add)


# ---------------------------------------------------------------------------
# Per-provider config (base URL override, use_responses_api toggle)
# ---------------------------------------------------------------------------

def _config_view(provider_id: str, pcfg: dict[str, Any]) -> dict[str, Any]:
    from openprogram.models.providers.catalog.metadata import default_api_for

    view: dict[str, Any] = {
        "base_url": pcfg.get("base_url") or "",
        "use_responses_api": bool(pcfg.get("use_responses_api", False)),
        "api": pcfg.get("api") or default_api_for(provider_id) or "openai-completions",
    }
    from ..catalog.local import is_local_provider
    if is_local_provider(provider_id):
        # Starting the local server on demand (streaming/local_server.py).
        from ..streaming.local_server import default_command, is_loopback_url, local_server_running
        server = pcfg.get("server") if isinstance(pcfg.get("server"), dict) else {}
        default = default_command(provider_id)
        resolved = _resolve_base_url(provider_id)
        loopback = bool(resolved and is_loopback_url(resolved))
        view["server_autostart"] = server.get("autostart") is True
        view["server_command"] = server.get("command") or ""
        view["server_default_command"] = " ".join(default) if default else ""
        view["server_loopback"] = loopback
        view["server_running"] = bool(local_server_running(provider_id, resolved, max_age=30.0)) if loopback else False
    return view


def get_provider_config(provider_id: str) -> dict[str, Any]:
    """Expose per-provider user config (base_url override, toggles)."""
    cfg = _read_providers_cfg()
    return _config_view(provider_id, cfg.get(provider_id, {}))


def set_provider_config(provider_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    from ..catalog.local import is_local_provider, validate_local_url
    if is_local_provider(provider_id) and patch.get("base_url"):
        try:
            validate_local_url(patch["base_url"].strip())
        except ValueError as exc:
            return {"error": said(exc)}
    if ("server_autostart" in patch or "server_command" in patch) and not is_local_provider(provider_id):
        return {"error": tr("Only a local provider's server can be started on demand", "只有本地服务商的服务器可以按需启动")}
    command = patch.get("server_command")
    if command is not None and not (
        isinstance(command, str)
        or (isinstance(command, list) and all(isinstance(part, str) and part for part in command))
    ):
        return {"error": tr("server_command must be a command line or a list of arguments", "server_command 必须是一条命令或参数列表")}
    with _cache_lock:

        def set_config(cfg: dict[str, Any]) -> dict[str, Any]:
            pcfg = cfg.setdefault(provider_id, {})
            if "base_url" in patch:
                bu = (patch.get("base_url") or "").strip()
                if bu:
                    pcfg["base_url"] = bu
                else:
                    pcfg.pop("base_url", None)
            if "use_responses_api" in patch:
                pcfg["use_responses_api"] = bool(patch.get("use_responses_api"))
            if "server_autostart" in patch or "server_command" in patch:
                server = dict(pcfg.get("server") or {})
                if "server_autostart" in patch:
                    server["autostart"] = bool(patch.get("server_autostart"))
                if "server_command" in patch:
                    command = patch.get("server_command") or ""
                    if command:
                        server["command"] = command
                    else:
                        server.pop("command", None)
                pcfg["server"] = server
            return _config_view(provider_id, pcfg)

        result = _update_providers_cfg(set_config)
        if "server_autostart" in patch or "server_command" in patch:
            from ..streaming.local_server import forget_failures
            forget_failures()
        return result


# ---------------------------------------------------------------------------
# Custom models CRUD
# ---------------------------------------------------------------------------

def remove_custom_model(provider_id: str, model_id: str) -> dict[str, Any]:
    with _cache_lock:

        def remove(cfg: dict[str, Any]) -> dict[str, Any]:
            pcfg = cfg.setdefault(provider_id, {})
            pcfg["custom_models"] = [
                m for m in pcfg.get("custom_models", []) if m.get("id") != model_id
            ]
            _remove_spec_row(pcfg, model_id)
            return {"provider": provider_id, "model": model_id, "removed": True}

        return _update_providers_cfg(remove)


# ---------------------------------------------------------------------------
# Base URL + API key resolution (used by fetchers + test_provider)
# ---------------------------------------------------------------------------

def _resolve_base_url(provider_id: str) -> str | None:
    """Resolved base URL across four sources, in order:

      1. User override saved at ``config.providers.<pid>.base_url``.
      2. First model's ``Model.base_url`` from the static registry.
      3. models.dev's ``api`` field for this provider id.
      4. ``None`` — caller is expected to surface a "No base URL
         resolvable" error rather than proceed with an empty string.

    Source 3 is what makes a community-only provider (no static
    registry entry yet) still able to fetch + test out of the box —
    the user just pastes the env var and goes.
    """
    cfg = _read_providers_cfg()
    pcfg = cfg.get(provider_id, {})
    from openprogram.models.providers.catalog.metadata import default_api_for, default_base_url_for
    base = None
    if pcfg.get("base_url"):
        base = pcfg["base_url"]
    elif provider_id == "ollama":
        from ..catalog.local_discovery import ollama_env_base_url
        base = ollama_env_base_url()
        if not base:
            from openprogram.models.providers.catalog.metadata import provider_base_url
            base = provider_base_url(provider_id)
    else:
        # Static registry baked-in base URL. Prefer the self-contained
        # providers/adapters/<p>/provider.json metadata; fall back to the legacy
        # enabled_models-backed get_models() while both sources coexist.
        from openprogram.models.providers.catalog.metadata import provider_base_url
        meta_base = provider_base_url(provider_id)
        if meta_base:
            base = meta_base
        else:
            from openprogram.models.providers import get_models
            ms = get_models(provider_id)
            if ms and ms[0].base_url:
                base = ms[0].base_url
            else:
                # models.dev community entry.
                base = default_base_url_for(provider_id)
    if not base:
        return None
    base = base.rstrip("/")
    resolved_api = pcfg.get("api") or default_api_for(provider_id)
    # Custom/local OpenAI-compatible providers default host-only URLs to /v1;
    # Anthropic-wire providers keep host-only root because the SDK appends /v1/messages.
    from ..catalog.local import is_local_provider
    if (pcfg.get("source") == "custom" or is_local_provider(provider_id)) and resolved_api != "anthropic-messages":
        parts = urlsplit(base)
        if parts.path in ("", "/"):
            base = urlunsplit(
                (parts.scheme, parts.netloc, "/v1", parts.query, parts.fragment)
            )
    # Anthropic-wire normalisation: the anthropic-messages layer appends
    # /v1/messages and /v1/models itself, so the base must NOT carry its
    # own /v1. models.dev ships some Anthropic endpoints as
    # ``…/anthropic/v1`` — strip the trailing /v1 so the path doesn't
    # double (a general rule replacing the old per-provider base override;
    # scoped to anthropic-messages so it never touches an OpenAI ``…/v1``).
    if base.endswith("/v1") and resolved_api == "anthropic-messages":
        base = base[: -len("/v1")].rstrip("/")
    return base
