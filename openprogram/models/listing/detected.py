"""What Add provider offers before anything is typed.

``GET /api/providers/detected`` answers with three lists:

  * ``env`` — keys imported at setup and still in the profile, grouped by
    their original variable. Only variable names and masked tails leave
    the process.
  * ``local`` — local servers (Ollama, LM Studio, vLLM, llama.cpp) that
    answer ``GET /models`` on their configured loopback address within a
    short timeout, without a key.
  * ``popular`` — :data:`catalog.consoles.POPULAR` with each provider's
    name, how it connects and where to get a key.

Nothing here sends a request with a key.
"""
from __future__ import annotations

import contextlib

from typing import Literal, Optional, TypedDict

from openprogram.models.providers.streaming.local_server import local_base_url, local_server_running

AuthKind = Literal["api_key", "sign_in", "local", "cloud"]

_CLOUD = frozenset({
    "amazon-bedrock", "amazon-bedrock-mantle", "google-vertex", "google-vertex-anthropic",
    "azure-openai-responses",
})


class ProviderChoice(TypedDict):
    id: str
    label: str
    auth: AuthKind
    #: The provider's page for creating a key (``catalog/consoles.py``), or null.
    console_url: Optional[str]
    #: Already has a stored key or sign-in.
    connected: bool
    #: The original variable of an imported key, or null.
    env_var: Optional[str]


class PopularProvider(ProviderChoice):
    variants: list[ProviderChoice]


class DetectedEnvKey(TypedDict):
    env_var: str
    #: The provider ``Use`` connects (the most popular candidate).
    provider: str
    label: str
    #: Every catalogue provider that reads this variable, ``provider`` first.
    providers: list[str]
    masked: str
    connected: bool


class DetectedLocal(TypedDict):
    id: str
    label: str
    base_url: str
    running: bool
    enabled: bool


class DetectedPaired(TypedDict):
    machine_id: str
    label: str
    address: str
    online: bool
    provider_id: Optional[str]
    enabled: bool
    model_scope: str


class DetectedPayload(TypedDict):
    env: list[DetectedEnvKey]
    local: list[DetectedLocal]
    paired: list[DetectedPaired]
    popular: list[PopularProvider]
    #: How many providers the catalogue offers (for "Search N providers").
    catalogue_count: int


def auth_kind(provider_id: str) -> AuthKind:
    """How a provider connects: a pasted key, a sign-in, a local server or a cloud chain."""
    from openprogram.models.providers.catalog.local import is_local_provider
    if is_local_provider(provider_id):
        return "local"
    if provider_id in _CLOUD:
        return "cloud"
    try:
        from openprogram.models.auth.login.login_method_registry import login_methods
        methods = [mid for mid, _label in login_methods(provider_id)]
    except Exception:
        methods = []
    if methods and "api_key" not in methods:
        return "sign_in"
    return "api_key"


def _catalogue_ids() -> list[str]:
    ids: list[str] = []
    with contextlib.suppress(Exception):
        from openprogram.models.providers.catalog.metadata import _shipped_provider_ids
        ids += sorted(_shipped_provider_ids())
    with contextlib.suppress(Exception):
        from openprogram.models.providers.catalog.sources import models_dev
        ids += sorted(p["id"] for p in models_dev.list_providers() if p.get("id"))
    try:
        from openprogram.models.auth.provider_policy import UNSUPPORTED_PROVIDERS
    except Exception:
        UNSUPPORTED_PROVIDERS = frozenset()
    seen: set[str] = set()
    out = []
    for pid in ids:
        if pid not in seen and pid not in UNSUPPORTED_PROVIDERS:
            seen.add(pid)
            out.append(pid)
    return out


def _rank() -> dict[str, int]:
    """Popular providers first, then their variants, in the table's order."""
    from openprogram.models.providers.catalog.consoles import POPULAR, variants
    order = list(POPULAR) + [v for pid in POPULAR for v in variants(pid)]
    return {pid: index for index, pid in enumerate(order)}


def _stored_providers() -> set[str]:
    try:
        from openprogram.models.auth.store import get_store
        return {pool.provider_id for pool in get_store().list_pools()
                if pool.credentials}
    except Exception:
        return set()


def _label(provider_id: str) -> str:
    try:
        from openprogram.models.providers.catalog.metadata import label_for
        return label_for(provider_id)
    except Exception:
        return provider_id


def env_keys(provider_ids: Optional[list[str]] = None, *, stored: Optional[set[str]] = None) -> list[DetectedEnvKey]:
    """Group saved imports by their original variable across provider variants."""
    from openprogram.host.security.credential_mask import mask_credential
    from openprogram.models.auth.env_api_keys import provider_id_for_env_var
    from openprogram.models.auth.store import get_store
    store = get_store()
    stored = set(store.providers()) if stored is None else stored
    scope = stored if provider_ids is None else stored.intersection(provider_ids)
    readers: dict[str, dict[str, str]] = {}
    for pid in scope:
        for cred in store.get(pid).credentials:
            name = cred.metadata.get("env_var")
            if cred.source == "imported_env" and name:
                readers.setdefault(name, {})[pid] = mask_credential(cred.payload.auth_value)
    rank = _rank()
    out: list[DetectedEnvKey] = []
    for name, masks in readers.items():
        owner = provider_id_for_env_var(name)
        pids = sorted(masks, key=lambda p: (rank.get(p, len(rank) + (0 if p == owner else 1)), p))
        first = pids[0]
        out.append({
            "env_var": name, "provider": first, "label": _label(first), "providers": pids,
            "masked": masks[first], "connected": True,
        })
    out.sort(key=lambda row: (rank.get(row["provider"], len(rank)), row["env_var"]))
    return out


def local_servers() -> list[DetectedLocal]:
    from openprogram.models.providers.catalog.consoles import LOCAL_OFFERED
    try:
        from openprogram.models.providers.settings.storage import _read_providers_cfg
        cfg = _read_providers_cfg()
    except Exception:
        cfg = {}
    out: list[DetectedLocal] = []
    for pid in LOCAL_OFFERED:
        base = local_base_url(pid)
        out.append({"id": pid, "label": _label(pid), "base_url": base,
                    "running": bool(local_server_running(pid, base)),
                    "enabled": bool((cfg.get(pid) or {}).get("enabled"))})
    return out


def _choice(pid: str, stored: set[str], env_by_provider: dict[str, str]) -> ProviderChoice:
    from openprogram.models.providers.catalog.consoles import console_url
    return {"id": pid, "label": _label(pid), "auth": auth_kind(pid), "console_url": console_url(pid, "keys"),
            "connected": pid in stored, "env_var": env_by_provider.get(pid)}


def popular(*, stored: Optional[set[str]] = None, env: Optional[list[DetectedEnvKey]] = None) -> list[PopularProvider]:
    from openprogram.models.providers.catalog.consoles import POPULAR, variants
    stored = _stored_providers() if stored is None else stored
    env_by_provider: dict[str, str] = {}
    for row in env or []:
        for pid in row["providers"]:
            env_by_provider.setdefault(pid, row["env_var"])
    out: list[PopularProvider] = []
    for pid in POPULAR:
        row: PopularProvider = {**_choice(pid, stored, env_by_provider),  # type: ignore[typeddict-item]
                                "variants": [_choice(v, stored, env_by_provider) for v in variants(pid)]}
        if row["variants"]:
            # A tile that offers several ways is the company's: "OpenAI",
            # not its first way's "OpenAI Codex".
            from openprogram.models.auth.login.login_method_registry import company_of
            placed = company_of(pid)
            if placed is not None:
                row["label"] = placed[0].label
        out.append(row)
    return out


def paired_servers() -> list[DetectedPaired]:
    try:
        from openprogram.models.providers.catalog import remote_port
        rows = remote_port.paired_computers()
    except Exception:
        return []
    out: list[DetectedPaired] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("machine_id"):
            continue
        out.append({
            "machine_id": str(row["machine_id"]),
            "label": str(row.get("label") or row["machine_id"]),
            "address": str(row.get("address") or ""),
            "online": bool(row.get("online")),
            "provider_id": str(row["provider_id"]) if row.get("provider_id") else None,
            "enabled": bool(row.get("enabled")),
            "model_scope": str(row.get("model_scope") or "smart"),
        })
    return out


def detected() -> DetectedPayload:
    stored = _stored_providers()
    ids = _catalogue_ids()
    env = env_keys(ids, stored=stored)
    return {"env": env, "local": local_servers(), "paired": paired_servers(),
            "popular": popular(stored=stored, env=env), "catalogue_count": len(ids)}


__all__ = [
    "AuthKind",
    "DetectedEnvKey",
    "DetectedLocal",
    "DetectedPaired",
    "DetectedPayload",
    "PopularProvider",
    "ProviderChoice",
    "auth_kind",
    "detected",
    "env_keys",
    "local_servers",
    "paired_servers",
    "popular",
]
