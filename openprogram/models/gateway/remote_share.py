"""What this OpenProgram tells another that uses it as a provider.

After yetone/magpie ``internal/gateway`` (the model list a magpie asks for
with ``X-Magpie-Prices`` and its ``magpie_via``, ``models_wait.go``), ``internal/provider/
remote_quotas.go`` (``CachedCards``, ``passedOnCards``, ``ReadAllCards``)
and ``internal/agent/remote_picks.go`` (``SharedModels``) (MIT License,
Copyright (c) yetone). The routes are ``interfaces/server/routes/
gateway_remote.py``; the other side is ``remote_openprogram.py``.

* :func:`models` — whether its MCP hub has servers to give (``mcp_hub``,
  magpie's info), and the enabled models, each with the API its provider speaks
  here, its price here (USD a million tokens: what its usage is counted at
  here, so its calls cost the same there) and its ``via``: the gateways it
  came through, this one last, so two OpenPrograms that are each the
  other's provider never list each other's lists back.
* :func:`cards` — the quota of every key here as last read (no vendor is
  asked), and the cards this one has from its own remotes, each with its
  ``via``.
* :func:`refresh` — a card read again, the one time a vendor is asked for
  another computer.
* :func:`models_once_changed` — the list held until it differs from the one
  the asker has (``If-None-Match``), up to the seconds it asks
  (``X-OpenProgram-List-Wait``, at most :data:`LIST_WAIT_MOST`), 304 at the
  end; looked at again on every change to the enabled models
  (:func:`list_changed`) and every :data:`OTHERS_EVERY` seconds for another
  process's (magpie ``modelsOnceChanged``).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any, Awaitable, Callable, Optional

#: The longest a wait for the list is held (magpie ``listWaitMost``).
LIST_WAIT_MOST = 50.0
#: How often a held list is looked at again for a change no write here
#: told of, and how long a change is given for the ones that come with it
#: (magpie ``filememo.OthersEvery``, ``listSettle``).
OTHERS_EVERY = 3.0
SETTLE = 0.2
_changes = [0]


def _spec_rows() -> dict[str, dict[str, dict[str, Any]]]:
    from openprogram.models.providers.settings.config_read import read_providers_config
    try:
        cfg = read_providers_config() or {}
    except Exception:  # noqa: BLE001 - an unreadable config tells no ways
        return {}
    return {pid: {str(row.get("id")): row for row in (pcfg.get("models") or []) if isinstance(row, dict)}
            for pid, pcfg in cfg.items() if isinstance(pcfg, dict)}


def _provider_credentials(provider: str) -> tuple[str, list[dict[str, Any]]]:
    """Sanitized non-secret credential metadata for ``provider`` on this computer.

    Never returns raw secrets — only credential id, display label, masked tail,
    email (for OAuth sign-ins), and current usability so a paired computer can
    render the remote key list in its unified 3-level model picker.
    """
    try:
        from openprogram.host.security.credential_mask import mask_credential
        from openprogram.models.auth.selection import usable
        from openprogram.models.auth.store import canonical_provider, get_store
        pool = get_store().get(canonical_provider(provider))
    except Exception:  # noqa: BLE001
        return "in_order", []
    items: list[dict[str, Any]] = []
    for cred in pool.credentials:
        if not cred.enabled:
            continue
        tail = ""
        if cred.kind == "api_key" and cred.payload and cred.payload.auth_value:
            tail = mask_credential(cred.payload.auth_value)
        email = str((cred.identity or {}).get("email") or (cred.metadata or {}).get("email") or "")
        label = str(cred.label or email or cred.display_label() or cred.id)
        items.append({
            "id": cred.id,
            "label": label,
            "email": email,
            "key_tail": tail,
            "usable": bool(usable(cred)),
        })
    return str(pool.strategy or "in_order"), items


def models() -> dict[str, Any]:
    """``{"object": "list", "data": [...]}`` of the enabled models as another
    OpenProgram reads them."""
    from openprogram.models.providers.catalog.local import is_local_provider
    from .conversion import enabled_model_refs, label
    from .remote_openprogram import loops, via_here
    rows = _spec_rows()
    cred_cache: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    data = []
    for row in enabled_model_refs():
        provider, _, model_id = row["id"].partition("/")
        came = (rows.get(provider, {}).get(model_id) or {}).get("remote_via")
        if isinstance(came, list) and loops(came):
            continue
        if provider not in cred_cache:
            cred_cache[provider] = _provider_credentials(provider)
        strategy, creds = cred_cache[provider]
        entry: dict[str, Any] = {
            "id": row["id"], "name": row.get("name") or model_id, "label": label(row),
            "provider_label": row.get("provider_label") or provider, "api": row.get("api") or "",
            "local": is_local_provider(provider),
            "credentials": creds,
            "credential_strategy": strategy,
            "context_window": row.get("context_window"), "max_tokens": row.get("max_tokens"),
            "reasoning": bool(row.get("reasoning")), "thinking_levels": list(row.get("thinking_levels") or []),
            "default_thinking_level": row.get("default_thinking_level"),
            "input": list(row.get("input") or (["text", "image"] if row.get("vision") else ["text"])),
            "via": via_here(came),
        }
        if row.get("price"):
            entry["price"] = dict(row["price"])
        data.append(entry)
    return {"object": "list", "data": data, "mcp_hub": hub_gives()}


def hub_gives() -> bool:
    """Whether this hub has servers to give another OpenProgram: a server of
    the MCP page turned on that isn't at an OpenProgram hub itself (magpie's
    info ``mcp_hub``)."""
    from .mcp import port as mcp_port, serve as mcp_serve
    try:
        found = mcp_port.servers()
    except Exception:  # noqa: BLE001 - an MCP page that can't be read gives none
        return False
    for server in found:
        url = getattr(server, "url", None) if not isinstance(server, dict) else server.get("url")
        if mcp_serve.PATH not in str(url or ""):
            return True
    return False


def list_changed() -> None:
    """The enabled models changed: a held list is looked at again now."""
    _changes[0] += 1


def list_wait_of(value: Optional[str]) -> float:
    """How long a request asks to wait for the list, at most :data:`LIST_WAIT_MOST`."""
    try:
        asked = int(str(value or "").strip())
    except ValueError:
        return 0.0
    return float(min(asked, LIST_WAIT_MOST)) if asked > 0 else 0.0


async def models_once_changed(since: str, wait: float,
                              gone: Callable[[], Awaitable[bool]]) -> tuple[int, bytes, str]:
    """``(200, the list, its tag)`` once it differs from the one ``since``
    names, ``(304, b"", its tag)`` at the end of ``wait``; ``(0, b"", "")``
    when the asker left (magpie ``modelsOnceChanged``)."""
    from .remote_openprogram import tag_named
    end = time.monotonic() + wait
    while True:
        # before the look, so a change made during it isn't missed
        seen = _changes[0]
        body = await asyncio.to_thread(lambda: dumps(models()))
        tag = etag(body)
        if not tag_named(since, tag):
            return 200, body, tag
        look_again = time.monotonic() + OTHERS_EVERY
        while True:
            now = time.monotonic()
            if now >= end:
                return 304, b"", tag
            if await gone():
                return 0, b"", ""
            if _changes[0] != seen:
                await asyncio.sleep(SETTLE)
                break
            if now >= look_again:
                break
            await asyncio.sleep(min(0.25, end - now))


def etag(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def _label(provider: str) -> str:
    from openprogram.models.providers.settings.config_read import read_providers_config
    try:
        pcfg = (read_providers_config() or {}).get(provider) or {}
    except Exception:  # noqa: BLE001
        pcfg = {}
    if isinstance(pcfg, dict) and pcfg.get("source") == "custom" and pcfg.get("label"):
        return str(pcfg["label"])
    from openprogram.models.providers.catalog.metadata import label_for
    return label_for(provider)


def _account_labels(provider: str) -> dict[str, str]:
    try:
        from openprogram.models.auth.store import get_store
        return {cred.id: cred.display_label() for cred in get_store().get(provider).credentials}
    except Exception:  # noqa: BLE001 - a store that can't be read names no accounts
        return {}


def cards(now: Optional[float] = None) -> dict[str, Any]:
    """``{"data": [...]}``: each key's quota here as last read, and the cards
    passed on from this one's remotes (magpie ``CachedCards``)."""
    from openprogram.models.usage.quota import default_store
    from .remote_openprogram import is_remote_id, passed_on_cards, via_here
    now = time.time() if now is None else now
    out = []
    names: dict[str, dict[str, str]] = {}
    for report in default_store.reports():
        if is_remote_id(report.provider):
            continue  # the key to another OpenProgram is this one's own business with it
        if report.provider not in names:
            names[report.provider] = _account_labels(report.provider)
        card = report.wire(now)
        card.update(label=_label(report.provider), via=via_here(None),
                    account_label=names[report.provider].get(report.account, ""))
        out.append(card)
    return {"data": out + passed_on_cards()}


def refresh(provider: str = "") -> None:
    """Read a card again (every key's here with no ``provider``), as Refresh
    does (magpie ``ReadAllCards``): a card of a remote of this one is asked
    there."""
    from .remote_openprogram import refresh_cards, remotes
    if provider:
        head, _, rest = provider.partition("/")
        if rest and head in remotes():
            refresh_cards(head, rest)
            return
    from openprogram.models.usage.quota_fetchers import refresh as read_quota
    if provider:
        read_quota([provider], reason="manual")
        return
    from openprogram.models.usage.quota import default_store
    # this computer's own keys alone: asking each remote along would go
    # round two OpenPrograms that are each the other's provider
    read_quota(sorted({report.provider for report in default_store.reports()}), reason="manual")


def agent_models() -> dict[str, Any]:
    """``{"agents": {id: {field: ref}}}`` (magpie ``AgentModels``)."""
    from .agents.remote_picks import shared_models
    return {"agents": shared_models()}


def dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")
