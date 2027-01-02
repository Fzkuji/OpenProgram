"""Provider catalog routes — list/toggle/configure/fetch-models/test.

Pure dispatch to ``openprogram.models.listing`` and
``openprogram.models.providers.settings.configuration``. Plus the web-search provider
catalog and per-env-var masked credential-status endpoint.

The heavier runtime-switching routes (/api/model, /api/provider/{name},
/api/models) still live in server.py because they mutate module-level
state via ``global`` statements.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

from typing import Any

from fastapi import Body, Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import said
from openprogram.interfaces.server.rbac import (
    require_owner_route,
    require_route_scope,
)
from openprogram.state.authority import SCOPED_SPEAKER_KINDS

from .credential_secrets import (
    check_request_body,
    is_declared_credential_name,
    mask_credential,
)

_log = logging.getLogger(__name__)


def _require_owner(request: Request | None) -> JSONResponse | None:
    if request is None:
        return None
    _, auth_err = require_owner_route(request, "system:reload")
    return auth_err


def _require_catalog_read(request: Request | None) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    if request is None:
        return None, None
    actor, _bound, auth_err = require_route_scope(request, "chat:read")
    return actor, auth_err


def register(app):
    @app.get("/api/search-providers/list")
    def api_search_providers_list(request: Request = None):
        """Web-search backend catalog (Tavily / Exa / DuckDuckGo).
        Mirrors /api/providers/list shape so the settings UI can reuse
        the same row-and-key-field components.

        ``default`` (str|null) tells callers which provider the user has
        pinned as default; ``providers[*].is_default`` mirrors the same
        info per-row for convenient list rendering.

        Each row now also carries the catalog metadata (``name``,
        ``description``, ``tier``, ``signup_url``, ``docs_url``,
        ``setup_steps``, each text also as ``*_zh``) sourced from
        ``openprogram.programs.tools.web.web_search.catalog``. Unknown providers
        fall back to a synthesised display name + empty metadata so the
        UI can still render the row.
        """
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.interfaces.server import server as _s
        from openprogram.programs.tools.web.web_search.registry import registry as _wsr
        from openprogram.programs.tools.web.web_search import catalog as _wsc
        import openprogram.programs.tools.web.web_search.providers  # noqa: F401
        from openprogram.state.user.preferences import read_search_default_provider
        default = read_search_default_provider()
        out = []
        for p in _wsr.all():
            env_var = (list(getattr(p, "requires_env", ()) or []) or [None])[0]
            configured = bool(_s._get_api_key(env_var)) if env_var else True
            meta = _wsc.get_dict(p.name) or {}
            out.append({
                "id": p.name,
                # Prefer the catalog's display name (e.g. "Google PSE")
                # over the raw registry id (.capitalize() of "google"
                # would lose the "PSE" qualifier).
                "name": meta.get("name") or p.name.capitalize(),
                "description": meta.get("description", ""),
                "tier": meta.get("tier", ""),
                "signup_url": meta.get("signup_url"),
                "docs_url": meta.get("docs_url"),
                "setup_steps": meta.get("setup_steps") or [],
                "description_zh": meta.get("description_zh", ""),
                "tier_zh": meta.get("tier_zh", ""),
                "setup_steps_zh": meta.get("setup_steps_zh") or [],
                "priority": p.priority,
                "env_var": env_var,
                "configured": configured,
                "available": bool(getattr(p, "is_available", lambda: False)()),
                "is_default": (default == p.name),
            })
        return JSONResponse(content={"providers": out, "default": default})

    @app.get("/api/search-providers/default")
    def api_search_providers_default(request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.state.user.preferences import read_search_default_provider
        return JSONResponse(content={"provider": read_search_default_provider()})

    @app.post("/api/search-providers/{provider_id}/test")
    async def api_test_search_provider(provider_id: str, body: Any = Body(default=None), request: Request = None):
        """Run a tiny live query against the named search backend.

        Mirrors /api/providers/{name}/test (the LLM provider connectivity
        check). Returns ``{ok, latency_ms, error?}`` so the UI can show a
        green check or red X with the failure reason. Uses a stable
        zero-result-friendly query ("openprogram health check") and asks
        for 1 result to minimise API quota burn.
        """
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        # Probes the STORED search key; the body carries nothing.
        if body is not None:
            error = check_request_body(body, allowed=set())
            if error is not None:
                return JSONResponse(content={"error": error}, status_code=400)
        import time as _t
        from openprogram.programs.tools.web.web_search.registry import registry as _wsr
        import openprogram.programs.tools.web.web_search.providers  # noqa: F401
        if not _wsr.has(provider_id):
            return JSONResponse(
                status_code=404,
                content={"ok": False, "error": f"unknown provider {provider_id!r}"},
            )
        backend = _wsr.get(provider_id)
        # is_available() catches missing env vars before we burn a
        # request budget on a guaranteed-to-fail call.
        try:
            if not backend.is_available():
                from openprogram.interfaces.server import server as _s
                missing = [e for e in (getattr(backend, "requires_env", None) or [])
                           if not _s._get_api_key(e)]
                return JSONResponse(content={
                    "ok": False,
                    "error": (
                        "Backend not available — add its key in Settings > Search"
                        if missing
                        else "Backend reports unavailable"
                    ),
                })
        except Exception as e:
            return JSONResponse(content={
                "ok": False,
                "error": f"is_available() raised: {type(e).__name__}: {e}",
            })

        started = _t.time()
        try:
            results = await asyncio.to_thread(backend.search, "openprogram health check", num_results=1)
            latency_ms = int((_t.time() - started) * 1000)
            return JSONResponse(content={
                "ok": True,
                "latency_ms": latency_ms,
                "result_count": len(results or []),
            })
        except Exception as e:
            latency_ms = int((_t.time() - started) * 1000)
            return JSONResponse(content={
                "ok": False,
                "latency_ms": latency_ms,
                "error": f"{type(e).__name__}: {e}",
            })

    @app.post("/api/search-providers/default")
    def api_set_search_providers_default(body: Any = Body(default=None), request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        error = check_request_body(body, allowed={"provider"}, required={"provider"})
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        from openprogram.state.user.preferences import write_search_default_provider
        from openprogram.programs.tools.web.web_search.registry import registry as _wsr
        import openprogram.programs.tools.web.web_search.providers  # noqa: F401
        name = body["provider"]
        if not isinstance(name, (str, type(None))):
            return JSONResponse(
                content={"error": "provider must be a string"}, status_code=400
            )
        if name in (None, "", "auto"):
            write_search_default_provider(None)
            return JSONResponse(content={"ok": True, "provider": None})
        name = str(name).strip().lower()
        if not _wsr.has(name):
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": f"unknown provider {name!r}"},
            )
        write_search_default_provider(name)
        return JSONResponse(content={"ok": True, "provider": name})

    @app.get("/api/providers/list")
    def api_providers_list(request: Request = None):
        _, auth_err = _require_catalog_read(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models import listing as _mc
        try:
            providers = _mc.list_providers()
        except Exception as exc:
            # The settings page shows this line instead of an empty list.
            _log.exception("provider list failed")
            return JSONResponse(
                status_code=500,
                content={"error": f"{type(exc).__name__}: {exc}"[:500]},
            )
        return JSONResponse(content={"providers": providers})

    @app.post("/api/providers/custom")
    def api_create_custom_provider(body: Any = Body(default=None), request: Request = None):
        """Create a config-only custom provider (OpenAI-compatible endpoint we
        don't ship). Body: {label, base_url, id?}. ``id`` is optional — when
        omitted it's derived by slugifying ``label`` with collisions auto-
        resolved (``-2``/``-3``…). An explicit ``id`` keeps strict validation
        (kebab-case slug, no collision with an existing provider id or alias).
        The key for the new provider is added afterwards through the credentials
        endpoints, so no credential is accepted here."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        error = check_request_body(
            body, allowed={"id", "label", "base_url", "local", "api"}, required={"base_url"}
        )
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        if not isinstance(body.get("local", False), bool) or not all(
            isinstance(body.get(field, ""), str)
            for field in ("id", "label", "base_url")
        ):
            return JSONResponse(
                content={"error": "invalid custom provider body"}, status_code=400
            )
        api_val = body.get("api")
        if api_val is not None and not isinstance(api_val, str):
            return JSONResponse(
                content={"error": "invalid custom provider body"}, status_code=400
            )
        from openprogram.models.providers.settings import storage as provider_storage
        kwargs: dict[str, Any] = {"local": body.get("local", False)}
        if api_val is not None:
            kwargs["api"] = api_val
        res = provider_storage.create_custom_provider(
            body.get("id", ""), body.get("label", ""), body["base_url"], **kwargs
        )
        return JSONResponse(content=res, status_code=200 if res.get("ok") else 400)

    @app.post("/api/providers/remote-machine")
    def api_connect_remote_machine(body: Any = Body(default=None), request: Request = None):
        """One-click connect a paired OpenProgram computer as a model provider."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        error = check_request_body(
            body, allowed={"machine_id", "model_scope"}, required={"machine_id"}
        )
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        machine_id = body.get("machine_id")
        scope = body.get("model_scope")
        if not isinstance(machine_id, str) or (scope is not None and not isinstance(scope, str)):
            return JSONResponse(content={"error": "invalid remote machine body"}, status_code=400)
        from openprogram.models.gateway import remote_openprogram
        res = remote_openprogram.connect_paired_machine(machine_id, scope=scope)
        if res.get("ok"):
            _broadcast_settings_changed()
        return JSONResponse(content=res, status_code=200 if res.get("ok") else 400)

    @app.delete("/api/providers/custom/{name}")
    def api_delete_custom_provider(name: str, request: Request = None):
        """Delete a custom provider (refuses non-custom). Leaves any stored
        AuthStore credential on disk."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.providers.settings import storage as provider_storage
        res = provider_storage.delete_custom_provider(name)
        if res.get("ok"):
            _clear_stale_defaults()
            _broadcast_settings_changed()
        return JSONResponse(content=res, status_code=200 if res.get("ok") else 400)

    @app.post("/api/providers/{name}/models")
    def api_add_manual_model(name: str, body: Any = Body(default=None), request: Request = None):
        """Add a manually-typed model id (enabled) for a provider whose /models
        list is unavailable. Writes a minimal spec row (source=manual)."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        error = check_request_body(
            body,
            allowed={"id", "name", "context_window", "max_tokens", "vision", "input", "reasoning", "tools"},
            required={"id"},
        )
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        model_label = body.get("name")
        if not isinstance(body["id"], str) or not isinstance(
            model_label, (str, type(None))
        ):
            return JSONResponse(
                content={"error": "invalid manual model body"}, status_code=400
            )
        for flag in ("vision", "reasoning"):
            if flag in body and body[flag] is not None and not isinstance(body[flag], bool):
                return JSONResponse(
                    content={"error": f"{flag} must be a boolean"}, status_code=400
                )
        if "tools" in body and body["tools"] is not None and not isinstance(body["tools"], bool):
            return JSONResponse(
                content={"error": "tools must be a boolean or null"}, status_code=400
            )
        if "input" in body and body["input"] is not None and (
            not isinstance(body["input"], list)
            or not all(isinstance(item, str) for item in body["input"])
        ):
            return JSONResponse(
                content={"error": "input must be a list of strings"}, status_code=400
            )
        from openprogram.models.providers.settings import storage as provider_storage
        extra_kwargs: dict[str, Any] = {
            "context_window": body.get("context_window"),
            "max_tokens": body.get("max_tokens"),
        }
        for key in ("vision", "input", "reasoning", "tools"):
            if key in body:
                extra_kwargs[key] = body[key]
        res = provider_storage.add_manual_model(name, body["id"], model_label, **extra_kwargs)
        if res.get("ok"):
            from openprogram.models.listing.listing import _reset_browse_cache
            _reset_browse_cache()
            _broadcast_settings_changed()
        return JSONResponse(content=res, status_code=200 if res.get("ok") else 400)

    @app.get("/api/providers/{name}/models")
    def api_provider_models(name: str, request: Request = None):
        _, auth_err = _require_catalog_read(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models import listing as _mc
        return JSONResponse(content={
            "provider": name,
            "models": _mc.list_models_for_provider(name, cached_only=True),
        })

    def _clear_stale_defaults():
        """Disabling a model must actually FORGET it.

        The last used model is what new conversations and background work
        start on; the runtime_management chat/exec globals and the default
        agent's model in agent.json mirror it. When it is no longer in the
        user-enabled set, clear all of them, so a disabled model neither
        keeps serving nor resurrects the moment it's re-enabled; the user
        picks the next model explicitly."""
        from openprogram.models.providers.catalog.last_used import (
            forget_last_used_model, read_last_used_model,
        )
        from openprogram.interfaces.server import server as _s
        _rm = _s.runtime_management
        last = read_last_used_model()
        if last and not _rm._default_is_enabled(*last):
            forget_last_used_model()
        if _rm._chat_provider and not _rm._default_is_enabled(
            _rm._chat_provider, _rm._chat_model
        ):
            _rm._chat_provider = None
            _rm._chat_model = None
            try:
                from openprogram.runtime.agent_registry import manager as _agents
                _agents.update(_agents.DEFAULT_AGENT_ID,
                               {"model": {"provider": "", "id": ""}})
            except Exception:
                # The in-memory default is cleared above; the agent record
                # keeps the stale model.
                _log.warning("default agent model not cleared", exc_info=True)
        if _rm._exec_provider and not _rm._default_is_enabled(
            _rm._exec_provider, _rm._exec_model
        ):
            _rm._exec_provider = None
            _rm._exec_model = None

    def _broadcast_settings_changed():
        """Nudge every connected tab to refetch agent settings + enabled
        models. Enabling/disabling a model or provider can invalidate the
        current chat/exec default (GET /api/agent_settings gates on the
        enabled set), and the settings page may live in a different browser
        tab than the chat — only a WS push reaches them all. Empty data:
        the handler's direct-apply skips and its loadAgentSettings() refetch
        pulls the session-scoped, enablement-gated values.

        Goes through the event bus (``ws.frame``) like every other frame
        source; server.py's single subscriber forwards it to the sockets."""
        from openprogram.runtime.events import emit_ws_frame
        emit_ws_frame({"type": "agent_settings_changed", "data": {}})

    @app.post("/api/providers/{name}/toggle")
    def api_toggle_provider(name: str, body: Any = Body(default=None), request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        error = check_request_body(body, allowed={"enabled"}, required={"enabled"})
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        enabled = body["enabled"]
        if not isinstance(enabled, bool):
            return JSONResponse(
                content={"error": "enabled must be a boolean"}, status_code=400
            )
        from openprogram.models import listing as _mc
        res = _mc.toggle_provider(name, enabled)
        _clear_stale_defaults()
        _broadcast_settings_changed()
        return JSONResponse(content=res)

    @app.post("/api/providers/{name}/models/{model_id:path}/toggle")
    def api_toggle_model(name: str, model_id: str, body: Any = Body(default=None), request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        error = check_request_body(body, allowed={"enabled"}, required={"enabled"})
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        enabled = body["enabled"]
        if not isinstance(enabled, bool):
            return JSONResponse(
                content={"error": "enabled must be a boolean"}, status_code=400
            )
        from openprogram.models import listing as _mc
        res = _mc.toggle_model(name, model_id, enabled)
        _clear_stale_defaults()
        _broadcast_settings_changed()
        return JSONResponse(content=res)

    @app.get("/api/config/key/{env_var}")
    def api_get_api_key(env_var: str, request: Request):
        """Return only presence and the stable mask of a declared credential."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        if "reveal" in request.query_params:
            return JSONResponse(
                status_code=404,
                content={"error": "credential reveal is not available"},
            )
        if not is_declared_credential_name(env_var):
            return JSONResponse(
                status_code=404,
                content={"error": "unknown credential name"},
            )
        from openprogram.models.auth.services import key_for_env_var
        val = key_for_env_var(env_var)
        if not val:
            return JSONResponse(content={"has_value": False, "masked": ""})
        return JSONResponse(
            content={"has_value": True, "masked": mask_credential(val)}
        )

    @app.get("/api/models/auto")
    def models_of_auto(request: Request = None):
        """The enabled chat models with their class and whether Auto may use each
        (setting ``auto_model.exclude``)."""
        _, auth_err = _require_catalog_read(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.listing.auto_model import overview
        return JSONResponse(content={"models": overview()})

    @app.get("/api/models/enabled")
    def api_enabled_models(probe: str = "", request: Request = None):
        """The picker's models and, per provider, what it shows beside them:
        configured or not, the state and its fix, the limit closest to
        running out and a balance (models/listing/provider_views.py). Stored
        values only; no provider is asked. A local server's loopback probe
        is reused for 30 s, except with ``?probe=local``, which the picker
        sends as it opens so a server started or stopped since shows so."""
        actor, auth_err = _require_catalog_read(request)
        if auth_err is not None:
            return auth_err
        allow_local_probe = probe == "local" and (
            actor is None or actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS
        )
        from openprogram.models import listing as _mc
        from openprogram.models.listing.provider_views import picker_states
        models = _mc.list_enabled_models()
        try:
            states = picker_states([m["provider"] for m in models], probe_local=allow_local_probe)
        except Exception:
            _log.warning("model picker provider states failed", exc_info=True)
            states = {}
        return JSONResponse(content={"models": models, "providers": states})

    @app.get("/api/providers/{name}/config")
    def api_provider_config(name: str, request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.providers.settings import storage as provider_storage
        return JSONResponse(content=provider_storage.get_provider_config(name))

    @app.post("/api/providers/{name}/config")
    async def api_set_provider_config(name: str, body: Any = Body(default=None), request: Request = None):
        """Non-secret provider settings (base_url, label, …). Credentials go
        through the credentials endpoints, never here — a key-shaped field would
        land in provider config, which has no rotation or masking contract."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        error = check_request_body(
            body, allowed={"base_url", "use_responses_api", "server_autostart", "server_command"})
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        # ``base_url: null`` is how the UI clears an override — storage reads a
        # falsy value as "drop it", so null and "" mean the same thing here.
        base_url = body.get("base_url", "")
        if not isinstance(base_url, (str, type(None))) or not isinstance(
            body.get("use_responses_api", False), bool
        ) or not isinstance(body.get("server_autostart", False), bool):
            return JSONResponse(
                content={"error": "invalid provider config body"}, status_code=400
            )
        from openprogram.models.providers.settings import storage as provider_storage
        result = await asyncio.to_thread(provider_storage.set_provider_config, name, body)
        if "error" not in result:
            from openprogram.models.listing.listing import _reset_browse_cache
            _reset_browse_cache()
        return JSONResponse(content=result, status_code=400 if "error" in result else 200)

    @app.post("/api/providers/{name}/fetch-models")
    def api_fetch_models(name: str, request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models import listing as _mc
        return JSONResponse(content=_mc.fetch_models_remote(name))


    # Single-provider probes are sync (one blocking network call). Declared
    # `def` (not `async def`) so FastAPI runs them in its threadpool instead of
    # blocking the event loop for the ~1s probe.
    @app.post("/api/providers/{name}/test")
    def api_test_provider(name: str, body: Any = Body(default=None), request: Request = None):
        """Probe the provider's STORED credential. A key in the body would be
        an un-stored secret probed over the wire, so the body carries only an
        optional model id."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        if body is None:
            body = {}
        error = check_request_body(body, allowed={"model"})
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        model = body.get("model")
        if not isinstance(model, (str, type(None))):
            return JSONResponse(
                content={"error": "model must be a string"}, status_code=400
            )
        from openprogram.models import listing as _mc
        return JSONResponse(content=_mc.test_provider(name, model=model))

    @app.get("/api/providers/{name}/probes")
    def api_provider_probes(name: str, days: float = 7.0, request: Request = None):
        """The requests OpenProgram sent this provider on its own behalf
        (tests, credential checks, failed model lists), newest first. They
        are never usage; see models/usage/probe_log.py."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        import time
        from openprogram.models.usage.ledger import default_ledger
        if not 0 < days <= 30:
            return JSONResponse(content={"error": "days must be in (0, 30]"}, status_code=400)
        since = time.time() - days * 86400
        return JSONResponse(content={
            "probes": default_ledger.probe_events(since=since, provider=name, limit=100),
        })

    # Quota, health and 30-day spend of every connected provider
    # (models/listing/provider_status.py); the same payload as
    # ``openprogram providers status --json``.
    from openprogram.models.usage.quota import default_store as _quota_store

    _status_cache_ttl_s = 5.0
    _status_cache_lock = threading.Lock()
    _status_cache: dict[str, Any] = {"expires": 0.0, "key": None, "payload": None, "version": 0}

    def _config_sig() -> tuple[int, int] | None:
        try:
            from openprogram.state.paths import get_config_path
            st = os.stat(get_config_path())
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _status_cache_key() -> tuple[Any, ...]:
        from openprogram.models.auth.store import get_store as _get_auth_store
        from openprogram.models.listing import provider_status
        import openprogram.models.usage.ledger as _ledger_mod
        auth_store = _get_auth_store()
        return (
            _status_cache["version"],
            id(auth_store),
            getattr(auth_store, "_version", 0),
            id(provider_status.connected_providers),
            id(provider_status.keys_of),
            id(provider_status.default_store),
            id(_ledger_mod.default_ledger),
            tuple(sorted(provider_status._checked.items())),
            _config_sig(),
        )

    def _invalidate_status_cache() -> None:
        with _status_cache_lock:
            _status_cache["version"] += 1
            _status_cache["expires"] = 0.0
            _status_cache["key"] = None
            _status_cache["payload"] = None

    def _push_quota(report: dict) -> None:
        """One key's new quota, with the provider's picker state recomputed
        so the model picker updates without a request (``ProviderQuotaEvent``)."""
        _invalidate_status_cache()
        from openprogram.runtime.events import emit_ws_frame
        from openprogram.models.listing.provider_views import picker_states
        try:
            picker = picker_states([report["provider"]]).get(report["provider"])
        except Exception:
            picker = None
        emit_ws_frame({"type": "provider_quota", "data": {**report, "picker": picker}})

    _quota_store.set_listener(_push_quota)

    def _read_status() -> tuple[dict[str, Any], bool]:
        from openprogram.models.listing import provider_status
        now_m = time.monotonic()
        with _status_cache_lock:
            key = _status_cache_key()
            if (
                _status_cache["payload"] is not None
                and _status_cache["key"] == key
                and now_m < _status_cache["expires"]
            ):
                return _status_cache["payload"], True
        payload = provider_status.build_status()
        with _status_cache_lock:
            if _status_cache["version"] == key[0]:
                _status_cache["key"] = _status_cache_key()
                _status_cache["payload"] = payload
                _status_cache["expires"] = time.monotonic() + _status_cache_ttl_s
        return payload, False

    @app.get("/api/providers/status")
    async def api_providers_status(request: Request = None):
        """Stored values now; quota endpoints older than ten minutes are read
        in the background and arrive as ``provider_quota`` frames."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.usage.quota_fetchers import refresh as read_quota
        try:
            payload, cache_hit = await asyncio.to_thread(_read_status)
        except Exception as exc:
            _log.exception("provider status failed")
            return JSONResponse(status_code=500, content={"error": f"{type(exc).__name__}: {exc}"[:500]})
        if not cache_hit:
            ids = [row["id"] for row in payload["providers"]]
            asyncio.get_running_loop().run_in_executor(None, lambda: read_quota(ids, reason="open"))
        return JSONResponse(content=payload)

    @app.post("/api/providers/status/refresh")
    def api_providers_status_refresh(body: Any = Body(default=None), request: Request = None):
        """Read every connected provider's login and quota endpoint now
        (Refresh), then answer with the status. Body: optional ``{"providers": [ids]}``."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        if body is None:
            body = {}
        error = check_request_body(body, allowed={"providers"})
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        wanted = body.get("providers")
        if wanted is not None and (
            not isinstance(wanted, list) or not all(isinstance(p, str) for p in wanted)
        ):
            return JSONResponse(content={"error": "providers must be a list of ids"}, status_code=400)
        from openprogram.models.listing import provider_status
        rows = provider_status.connected_providers()
        if wanted is not None:
            rows = [row for row in rows if row["id"] in set(wanted)]
        provider_status.refresh_providers([row["id"] for row in rows])
        _invalidate_status_cache()
        return JSONResponse(content=provider_status.build_status(providers=rows))

    @app.get("/api/providers/detected")
    def api_providers_detected(request: Request = None):
        """What Add provider and the empty state offer first: imported keys
        (variable name and masked tail only), local servers
        listening, and the popular providers (models/listing/detected.py)."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.listing.detected import detected
        return JSONResponse(content=detected())

    @app.get("/api/providers/fallback")
    def api_providers_fallback(provider: str, model: str, context_tokens: int = 0, request: Request = None):
        """The model the quota-exhausted reply card offers in place of
        ``provider``/``model``: the same model on another healthy provider,
        else the most used healthy model with the same capabilities whose
        window holds ``context_tokens``. Nothing is switched here."""
        _, auth_err = _require_catalog_read(request)
        if auth_err is not None:
            return auth_err
        if not provider or not model or context_tokens < 0:
            return JSONResponse(content={"error": "provider and model are required"}, status_code=400)
        from openprogram.models.listing.provider_views import fallback_for
        return JSONResponse(content=fallback_for(provider, model, context_tokens=context_tokens))

    @app.post("/api/providers/{name}/refresh")
    def api_provider_refresh(name: str, request: Request = None):
        """Read one provider's login, quota and health again now (its Refresh
        button) and answer with its status. 404 when the provider is not connected."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.listing import provider_status
        rows = [row for row in provider_status.connected_providers() if row["id"] == name]
        if not rows:
            return JSONResponse(content={"error": "provider is not connected"}, status_code=404)
        provider_status.refresh_providers([name])
        _invalidate_status_cache()
        return JSONResponse(content=provider_status.build_status(providers=rows)["providers"][0])

    @app.get("/api/providers/{name}/usage")
    def api_provider_usage(name: str, days: int = 30, group: str = "day", request: Request = None):
        """One provider's spend by day and/or model over 1-90 days, with its
        quota samples (``group`` is ``day``, ``model`` or ``day,model``)."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.listing.provider_views import provider_usage
        try:
            return JSONResponse(content=provider_usage(name, days=days, group=group))
        except ValueError as exc:
            return JSONResponse(content={"error": said(exc)}, status_code=400)

    @app.post("/api/providers/{name}/validate")
    def api_validate_provider(name: str, body: Any = Body(default=None), request: Request = None):
        # Unified credential validator — model-independent unless {model} given.
        # Returns the rich CredentialResult shape (status / kind / via / detail);
        # /test stays as the legacy-shaped alias the React component reads.
        # Validates the STORED credential; a key in the body is refused.
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        if body is None:
            body = {}
        error = check_request_body(body, allowed={"model"})
        if error is not None:
            return JSONResponse(content={"error": error}, status_code=400)
        model = body.get("model")
        if not isinstance(model, (str, type(None))):
            return JSONResponse(
                content={"error": "model must be a string"}, status_code=400
            )
        from openprogram.models import listing as _mc
        from openprogram.models.listing.credentials import UNKNOWN, VALID, probe_proves_usable
        # Connectivity Check is an explicit user Validate: prove usable
        # (layer-2 ping when the kind has no billing endpoint). A named
        # model already is layer 2.
        res = _mc.validate_credential(
            name, model=model, use_cache=False, prove_usable=model is None,
        )
        usable = probe_proves_usable(res)
        # An auth-only answer (the key is accepted) does not show as valid:
        # only a check that proved the key can answer does.
        display = res.status if res.status != VALID or usable else UNKNOWN
        payload = res.to_dict()
        payload["status"] = display
        payload["ok"] = display == "valid"
        return JSONResponse(content=payload)

    @app.delete("/api/providers/{name}/models/{model_id:path}")
    def api_delete_custom_model(name: str, model_id: str, request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.providers.settings import storage as provider_storage
        res = provider_storage.remove_custom_model(name, model_id)
        _invalidate_status_cache()
        return JSONResponse(content=res)

    @app.get("/api/providers/{name}/configure")
    def get_provider_configure(name: str, request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.providers.settings import configuration as _cfg
        entry = _cfg.get_provider(name)
        if entry is None:
            return JSONResponse(
                content={"error": f"No configuration for provider {name!r}"},
                status_code=404,
            )
        return JSONResponse(content={
            "provider": name,
            "label": entry["label"],
            "type": entry["type"],
            "description": entry.get("description", ""),
            "steps": [{"id": s["id"], "label": s["label"]} for s in entry["steps"]],
        })

    @app.post("/api/providers/{name}/configure/step/{step_id}")
    async def run_configure_step(name: str, step_id: str, body: Any = Body(default=None), request: Request = None):
        """Run one configuration step. Steps declare their own ``input_key``,
        so the field set is open — but a credential-shaped field is refused:
        the context is echoed back in the response, which would put a secret
        on a read path."""
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from .credential_secrets import has_credential_field
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse(
                content={"error": "body must be a JSON object"}, status_code=400
            )
        if has_credential_field(body):
            return JSONResponse(
                content={"error": "this endpoint does not accept credentials"},
                status_code=400,
            )
        from openprogram.models.providers.settings import configuration as _cfg
        ctx = dict(body)
        result = await asyncio.to_thread(_cfg.run_step, name, step_id, ctx)
        return JSONResponse(content={"result": result, "context": ctx})
