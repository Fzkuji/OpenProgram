"""Isolated local live-test harness.

Stages a read-only copy of the developer's local auth/model configuration
into a temporary directory so real LLM provider tests run against live
endpoints without ever reading from or mutating ``~/.openprogram*`` or the
working repository's session/usage/memory databases.
"""
from __future__ import annotations

import atexit
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
from typing import Any, Optional

import pytest

from openprogram.models.providers.types import Model

# Preference order for live model selection when OPENPROGRAM_LIVE_MODEL is unset.
# Models listed first are fast, economical, and support prompt caching.
_CACHE_MODEL_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("deepseek", ("deepseek-flash",)),
    ("minimax-cn-coding-plan", ("MiniMax-M3", "MiniMax-M3.1-Flash")),
    ("anthropic", ("claude-haiku-4-5", "claude-sonnet-4-6")),
    ("openai-codex", ("gpt-6-luna", "gpt-6.1-sol")),
    ("openai", ("gpt-4.1-mini", "gpt-4o-mini")),
    ("google-vertex", ("gemini-4-hydrogen", "gemini-4-neon")),
    ("google", ("gemini-4-hydrogen", "gemini-2.5-flash")),
    ("opencode-go", ("deepseek-v4-flash",)),
)

_GENERAL_EXTRA_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("openrouter", ("qwen/qwen3.7-plus", "google/gemma-4-31b-it:free")),
    ("minimax", ("MiniMax-M3", "MiniMax-M3.1-Flash")),
    ("minimax-cn", ("MiniMax-M3", "MiniMax-M3.1-Flash")),
)

_SAFE_CONFIG_KEYS = frozenset({
    "providers",
    "last_used_model",
    "context",
    "tools",
    "models",
    "spec_migration_version",
})


def host_home() -> Path:
    """Return the developer's real home directory captured before test HOME isolation."""
    import tests.conftest as root_conftest

    return Path(getattr(root_conftest, "_HOST_HOME", Path.home()))


def resolve_host_profile_dir(profile: Optional[str] = None) -> Optional[Path]:
    """Locate the host state directory to stage credentials from, without mutating it."""
    home = host_home()
    chosen = (profile or os.environ.get("OPENPROGRAM_LIVE_PROFILE") or "").strip()
    candidate = home / (".openprogram" if chosen in ("", "default") else f".openprogram-{chosen}")
    return candidate if candidate.is_dir() else None


def _copy_tree_without_locks(src: Path, dst: Path) -> None:
    if not src.is_dir():
        return

    def _ignore(_dir: str, names: list[str]) -> list[str]:
        return [n for n in names if n.endswith(".lock")]

    shutil.copytree(src, dst, ignore=_ignore, dirs_exist_ok=True)


def _drop_refresh_tokens(auth: Path) -> None:
    """Renewing a sign-in in the copy would spend the token the App still holds and sign its owner out."""
    def without(row: dict) -> dict:
        return {key: "" if key == "refresh_token" else value for key, value in row.items()}

    for path in auth.rglob("*.json"):
        try:
            kept = json.loads(path.read_text(encoding="utf-8"), object_hook=without)
        except ValueError:
            continue
        path.write_text(json.dumps(kept), encoding="utf-8")


def _stage_state_files(source_dir: Optional[Path], target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    if source_dir is None or not source_dir.is_dir():
        return

    _copy_tree_without_locks(source_dir / "auth", target_dir / "auth")
    _drop_refresh_tokens(target_dir / "auth")
    _copy_tree_without_locks(source_dir / "agents", target_dir / "agents")
    agents_json = source_dir / "agents.json"
    if agents_json.is_file():
        shutil.copy2(agents_json, target_dir / "agents.json")

    src_cache = source_dir / "cache"
    dst_cache = target_dir / "cache"
    models_dev = src_cache / "models_dev.json"
    if models_dev.is_file():
        dst_cache.mkdir(parents=True, exist_ok=True)
        shutil.copy2(models_dev, dst_cache / "models_dev.json")
    _copy_tree_without_locks(
        src_cache / "subscription-models",
        dst_cache / "subscription-models",
    )

    cfg_path = source_dir / "config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        if isinstance(raw, dict):
            filtered = {k: v for k, v in raw.items() if k in _SAFE_CONFIG_KEYS}
            (target_dir / "config.json").write_text(
                json.dumps(filtered, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )


def _reset_runtime_singletons() -> None:
    from openprogram.models.auth import store as auth_store
    from openprogram.models.providers.catalog import enabled_models
    from openprogram.models.providers.settings import cache_spec
    from openprogram.runtime.context.compaction import fork as compaction_fork
    from openprogram.runtime.context.token_accounting import measure
    from openprogram.runtime.permissions import authority
    from openprogram.state import memory

    auth_store.set_store_for_testing(None)
    authority._reset_owner_cache_for_tests()
    memory.set_backend(None)
    compaction_fork.forget()
    measure.forget()
    cache_spec.invalidate_cache()
    enabled_models.reload()


@dataclass
class LiveEnv:
    """Isolated runtime environment backed by staged host credentials."""

    root: Path
    state_dir: Path
    source_profile_dir: Optional[Path]
    store: Any
    ledger: Any

    def query_usage_events(self, session_id: str, *, call_kind: Optional[str] = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT event_id, ts, session_id, call_kind, provider, api, model_id, "
            "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
            "total_tokens, prefix_hash, break_at, break_cause, expected "
            "FROM usage_events WHERE session_id = ?"
        )
        params: list[Any] = [session_id]
        if call_kind is not None:
            sql += " AND call_kind = ?"
            params.append(call_kind)
        sql += " ORDER BY ts ASC, rowid ASC"
        with self.ledger.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        from openprogram.state.store.session import session_store

        try:
            self.store.close()
        finally:
            try:
                atexit.unregister(self.ledger.close)
            except Exception:
                pass
            self.ledger.close()
            session_store.shared._default_store = None
            _reset_runtime_singletons()


def stage_live_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile: Optional[str] = None,
) -> LiveEnv:
    """Mount an isolated SessionStore, UsageLedger, and staged state_dir."""
    from openprogram.models.providers.catalog.initialization import initialize_provider_runtime
    from openprogram.models.usage import ledger as ledger_mod
    from openprogram.models.usage import recorder as recorder_mod
    from openprogram.models import usage as usage_pkg
    from openprogram.runtime.context import session_database
    from openprogram.state import paths
    from openprogram.state.store.session import session_store
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.state import store as state_store_pkg

    state_dir = tmp_path / "state"
    source_dir = resolve_host_profile_dir(profile)
    _stage_state_files(source_dir, state_dir)

    monkeypatch.setattr(paths, "get_state_dir", lambda: state_dir)
    initialize_provider_runtime()
    _reset_runtime_singletons()

    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    monkeypatch.setattr(session_store, "default_store", lambda: store)
    monkeypatch.setattr(state_store_pkg, "default_store", lambda: store)
    session_store.shared._default_store = store

    ledger = ledger_mod.UsageLedger(db_path=tmp_path / "usage.db")
    monkeypatch.setattr(ledger_mod, "default_ledger", ledger)
    monkeypatch.setattr(usage_pkg, "default_ledger", ledger)
    monkeypatch.setattr(recorder_mod, "default_ledger", ledger)

    return LiveEnv(
        root=tmp_path,
        state_dir=state_dir,
        source_profile_dir=source_dir,
        store=store,
        ledger=ledger,
    )


def _model_supports_prompt_cache(model: Model) -> bool:
    from openprogram.models.providers.settings.cache_spec import cache_mode

    if cache_mode(model.provider) != "none":
        return True
    cost = getattr(model, "cost", None)
    if cost is not None and (getattr(cost, "cache_read", 0) or 0) > 0:
        return True
    return model.api in {
        "anthropic-messages",
        "openai-codex",
        "openai-responses",
        "openai-completions",
        "google-generative-ai",
    }


def _usable_model(provider: str, model_id: str, *, require_cache: bool) -> Optional[Model]:
    from openprogram.models.auth.resolver import resolve_api_key_sync
    from openprogram.models.providers.catalog.models import get_model
    from openprogram.runtime.conversation.model_tools import _resolve_custom_model

    model = get_model(provider, model_id) or _resolve_custom_model(provider, model_id, get_model)
    if model is None:
        return None
    if (model.context_window or 0) <= 0 or (model.max_tokens or 0) <= 0:
        return None
    if not resolve_api_key_sync(provider):
        return None
    if require_cache and not _model_supports_prompt_cache(model):
        return None
    return model


def _split_model_spec(spec: str) -> tuple[str, str]:
    if "/" in spec:
        return tuple(spec.split("/", 1))  # type: ignore[return-value]
    if ":" in spec:
        return tuple(spec.split(":", 1))  # type: ignore[return-value]
    raise ValueError(f"OPENPROGRAM_LIVE_MODEL must be 'provider/model', got {spec!r}")


def resolve_live_model(*, require_cache: bool = False) -> Model:
    """Resolve a real, credential-backed Model for local live functional tests."""
    from openprogram.models.auth.resolver import resolve_api_key_sync
    from openprogram.models.providers.catalog.models import get_model, get_models
    from openprogram.runtime.conversation.model_tools import _resolve_custom_model
    from openprogram.runtime.conversation.session_settings.session_model import new_session_chat_model

    explicit = (os.environ.get("OPENPROGRAM_LIVE_MODEL") or "").strip()
    if explicit:
        provider, model_id = _split_model_spec(explicit)
        model = get_model(provider, model_id) or _resolve_custom_model(provider, model_id, get_model)
        if model is None:
            raise LookupError(f"Configured OPENPROGRAM_LIVE_MODEL={explicit!r} was not found in the catalog")
        if not resolve_api_key_sync(provider):
            raise LookupError(f"No usable credential found for OPENPROGRAM_LIVE_MODEL={explicit!r}")
        if require_cache and not _model_supports_prompt_cache(model):
            raise LookupError(f"OPENPROGRAM_LIVE_MODEL={explicit!r} does not advertise prompt caching")
        return model

    candidates = list(_CACHE_MODEL_CANDIDATES)
    if not require_cache:
        candidates.extend(_GENERAL_EXTRA_CANDIDATES)

    # Prefer the profile's default chat model when it has full catalog limits and cache support.
    default_provider, default_model_id = new_session_chat_model("main")
    if default_provider and default_model_id:
        chosen = _usable_model(default_provider, default_model_id, require_cache=require_cache)
        if chosen is not None:
            return chosen

    for provider, model_ids in candidates:
        for model_id in model_ids:
            chosen = _usable_model(provider, model_id, require_cache=require_cache)
            if chosen is not None:
                return chosen
        # Fallback: first usable catalog model for that ready provider.
        if resolve_api_key_sync(provider):
            for entry in get_models(provider):
                chosen = _usable_model(provider, entry.id, require_cache=require_cache)
                if chosen is not None:
                    return chosen

    raise LookupError(
        "No ready live provider/model with valid credentials was found. "
        "Configure a provider in OpenProgram or set OPENPROGRAM_LIVE_MODEL=provider/model."
    )


def resolve_all_ready_live_models(*, require_cache: bool = False) -> list[Model]:
    """Return one usable credential-backed Model per ready configured provider."""
    from openprogram.models.auth.resolver import resolve_api_key_sync
    from openprogram.models.providers.catalog.models import get_models

    explicit = (os.environ.get("OPENPROGRAM_LIVE_MODEL") or "").strip()
    if explicit:
        return [resolve_live_model(require_cache=require_cache)]

    candidates = list(_CACHE_MODEL_CANDIDATES)
    if not require_cache:
        candidates.extend(_GENERAL_EXTRA_CANDIDATES)

    selected: list[Model] = []
    seen_providers: set[str] = set()
    for provider, model_ids in candidates:
        if provider in seen_providers or not resolve_api_key_sync(provider):
            continue
        chosen: Optional[Model] = None
        for model_id in model_ids:
            chosen = _usable_model(provider, model_id, require_cache=require_cache)
            if chosen is not None:
                break
        if chosen is None:
            for entry in get_models(provider):
                chosen = _usable_model(provider, entry.id, require_cache=require_cache)
                if chosen is not None:
                    break
        if chosen is not None:
            seen_providers.add(provider)
            selected.append(chosen)
    return selected


def resolve_live_models_by_wire(*, require_cache: bool = True) -> dict[str, Model]:
    """Return one usable ready Model per distinct wire API."""
    by_wire: dict[str, Model] = {}
    for model in resolve_all_ready_live_models(require_cache=require_cache):
        if model.api not in by_wire:
            by_wire[model.api] = model
    return by_wire


def list_ready_live_providers() -> list[dict[str, Any]]:
    """Return non-secret summary of providers ready for live testing."""
    from openprogram.models.auth.resolver import resolve_api_key_sync
    from openprogram.models.providers.catalog.models import get_models
    from openprogram.models.providers.settings.cache_spec import cache_mode

    providers: list[str] = []
    for prov, _ in (*_CACHE_MODEL_CANDIDATES, *_GENERAL_EXTRA_CANDIDATES):
        if prov not in providers:
            providers.append(prov)

    rows: list[dict[str, Any]] = []
    for provider in providers:
        ready = bool(resolve_api_key_sync(provider))
        if not ready:
            continue
        models = [m.id for m in get_models(provider)[:5]]
        rows.append({
            "provider": provider,
            "cache_mode": cache_mode(provider),
            "sample_models": models,
        })
    return rows
