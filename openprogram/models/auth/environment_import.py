"""Capture the profile's initial API keys once and turn them into managed credentials."""
from __future__ import annotations

import json
import os
import re

from openprogram.state.private_files import _private_atomic_write, _private_file_lock

from .company_keys import COMPANY_MARK, company_for, takes_company_keys
from .login.login_method_registry import env_vars, listed_providers, placement_snapshot, provider_auth
from .provider_port import catalogue_providers, local_provider_ids
from .services import SERVICES, speech_key_binding
from .store import FILE_LOCK_TIMEOUT_SECONDS, canonical_provider
from .types import Credential, CredentialData, CredentialPool


def _snapshot(store) -> list[dict]:
    """Only capture variables declared by provider login methods or tool services."""
    from .provider_policy import UNSUPPORTED_PROVIDERS
    entries = catalogue_providers()
    providers = dict.fromkeys([*listed_providers(), *local_provider_ids(), *store.stored_providers(),
                               *(e["id"] for e in entries if e.get("id"))])
    rows = []
    for provider in providers:
        if canonical_provider(provider) != provider or provider in UNSUPPORTED_PROVIDERS:
            continue
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", provider):
            continue
        for name in env_vars(provider):
            # models.dev also lists endpoint URLs, account IDs and cloud project
            # names among its setup variables. Only import credential values.
            if provider_auth(provider).env_vars is None and not name.endswith(("KEY", "TOKEN")):
                continue
            value = os.environ.get(name, "").strip()
            if value and "OAUTH" not in name.upper() and "sk-ant-oat" not in value:
                company = company_for(provider) if takes_company_keys(provider) else ""
                rows.append(dict(provider=provider, company=company, name=name, value=value))
    bindings = [(name, svc.company) for svc in SERVICES for name in svc.env_vars]
    speech = speech_key_binding(store.root)
    if speech:
        bindings.append(speech)
    for name, company in bindings:
        value = os.environ.get(name, "").strip()
        if value:
            rows.append(dict(provider="", company=company, name=name, value=value))
    return rows


def _apply(store, snapshot) -> None:
    if not snapshot:
        return
    # A key already bound to an endpoint or headers must keep that scope,
    # including when its row is disabled or another way takes the same variable.
    scoped = {
        row.payload.auth_value.strip()
        for provider in store.stored_providers()
        for row in store.stored(provider).credentials
        if row.kind == "api_key" and row.payload.auth_value and (row.payload.base_url or row.payload.headers)
    }
    company_ids = {}
    per_provider: dict[str, dict] = {}
    for item in snapshot:
        company, provider, name, value = (item[k] for k in ("company", "provider", "name", "value"))
        if value in scoped:
            continue
        key_id = f"env:{name}"
        if company:
            if (company, value) not in company_ids:
                company_ids[company, value] = store.add_company_key(
                    company, value, key_id=key_id, source="imported_env")
            key_id = company_ids[company, value]
        if provider:
            per_provider.setdefault(provider, {})[name] = (key_id, company, value)

    for provider, entries in per_provider.items():
        path = store.pool_file(provider)
        if not path.exists() and all(company for _, company, _ in entries.values()):
            continue  # company rows appear automatically on a way without saved positions
        with _private_file_lock(path, root=store.root, timeout=FILE_LOCK_TIMEOUT_SECONDS):
            pool = store._load(provider) or CredentialPool(provider_id=provider)
            stored_ids = {c.id for c in pool.credentials if c.source != "env"}
            rows = []
            changed = False
            for row in pool.credentials:
                if row.source == "env":
                    changed = True
                    item = entries.get(row.metadata.get("env_var"))
                    if not item or item[0] in stored_ids:
                        continue
                    row.id, company, row.payload.auth_value = item
                    row.source, row.read_only = "imported_env", False
                    if company:
                        row.metadata[COMPANY_MARK] = company
                    stored_ids.add(row.id)
                rows.append(row)
            for name, (key_id, company, value) in entries.items():
                if company or key_id in stored_ids or any(c.payload.auth_value == value for c in rows):
                    continue
                rows.append(Credential(provider_id=provider, kind="api_key", id=key_id,
                                       source="imported_env", metadata={"env_var": name},
                                       payload=CredentialData(kind="api_key", auth_value=value)))
                changed = True
            if changed:
                pool.credentials = rows
                store._persist(pool)


def import_environment_once(store) -> None:
    """All writers wait for the first import. A retry uses the first snapshot,
    including when the environment changed between the two starts."""
    marker = store.base_dir() / ".environment-imported"
    pending = marker.with_name(".environment-import-pending")
    if marker.exists() and not pending.exists():
        return
    store._private_folder(marker)
    with _private_file_lock(marker, root=store.root, timeout=FILE_LOCK_TIMEOUT_SECONDS):
        if not marker.exists():
            with placement_snapshot():
                if pending.exists():
                    snapshot = json.loads(pending.read_bytes())
                else:
                    snapshot = _snapshot(store)
                    if snapshot:
                        data = json.dumps(snapshot).encode()
                        _private_atomic_write(pending, lambda f: f.write(data), root=store.root)
                _apply(store, snapshot)
            _private_atomic_write(marker, lambda f: f.write(b"1\n"), root=store.root)
        pending.unlink(missing_ok=True)
