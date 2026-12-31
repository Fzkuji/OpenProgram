"""/api/config* — generic key-value config + bulk API-key save + verify."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import threading
from typing import Any

_log = logging.getLogger(__name__)

from fastapi import Body, Request, Response
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.server.rbac import (
    authorize_session_request,
    require_owner_route,
    require_route_scope,
)

from ..identity.credential_secrets import is_declared_credential_name, is_nonempty_printable_ascii, mask_credential


def _validate_api_key(env_var: str, value: str) -> str | None:
    """Validate one API key. Returns an error string, or ``None`` on success
    (or when the key isn't an LLM provider key we know how to probe).

    Thin shim over the unified validator: map the env var to a provider id and
    run the model-independent auth probe. This replaces the old per-provider
    branches that (a) only covered OpenAI/Anthropic/Google and silently no-op'd
    ~17 others, and (b) spent a real completion to validate. Now every
    OpenAI-compatible / OpenRouter / Anthropic / Google key is checked without
    invoking a model. See docs/design/providers/auth/credential-validation-unification.md.
    """
    try:
        from openprogram.models.auth.services import checked_way
        from openprogram.models.listing import validate_credential
        pid = checked_way(env_var)
        if pid is None:
            # A search key, or a key of a company with several ways: no one
            # way's refusal says the key is wrong (it is the company's).
            return None
        r = validate_credential(pid, api_key=value, use_cache=False)
        # `unknown` (offline / ambiguous) must not block a save — only a
        # definitively rejected credential is an error here.
        return r.detail if r.status == "invalid_credential" else None
    except Exception:
        # A transport failure is an ``unknown`` validation result. Only a
        # definite provider rejection may block credential replacement.
        return None


#: Signalled when ``config.json`` changed, by this process or another (the
#: CLI, a program): Settings pages hold what they read until told
#: (``apps/web/lib/prefs/settings-cache.ts``).
SETTINGS_TOPIC = "settings"


def watch_config() -> None:
    """Tell the windows each time the config file changes."""
    from openprogram.host._platform import changes
    from openprogram.state.paths import get_config_path

    changes.publish(SETTINGS_TOPIC)
    path = get_config_path()
    changes.watch(path.parent, SETTINGS_TOPIC, names={path.name})


def register(app):
    resource_limits_lock = threading.RLock()
    watch_config()

    @app.get("/api/system/version")
    def get_system_version_api():
        from openprogram.operations.self_update.github_release import availability
        from openprogram.operations.self_update.github_release.detect import detect_install_method, update_route

        current_version = availability.current_version()
        return JSONResponse(content={
            "currentVersion": current_version,
            "installType": detect_install_method().value,
            "updateRoute": update_route().value,
            **availability.view(current_version),
        })

    def resource_limits_view(session_id: str) -> dict[str, Any]:
        from openprogram.runtime.jobs.resource_governance import (
            global_resource_limits, resolve_resource_limits, session_resource_limits,
        )
        from openprogram.runtime.context.session_database import default_db
        if default_db().get_session(session_id) is None:
            raise KeyError(session_id)
        view = resolve_resource_limits(
            global_resource_limits(), session=session_resource_limits(session_id),
        ).to_dict()
        view["revision"] = hashlib.sha256(
            json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(),
        ).hexdigest()
        return view

    # Plain functions: FastAPI runs them in its thread pool, so reading a
    # conversation under its lock never holds the event loop.
    @app.get("/api/sessions/{session_id}/resource-limits")
    def get_session_resource_limits_api(session_id: str, request: Request):
        _, auth_err = authorize_session_request(request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        try:
            return JSONResponse(content=resource_limits_view(session_id))
        except KeyError:
            return JSONResponse(content={"error": tr("session not found", "没有这个对话")}, status_code=404)

    @app.put("/api/sessions/{session_id}/resource-limits")
    def put_session_resource_limits_api(session_id: str, request: Request, body: Any = Body(default=None)):
        from openprogram.interfaces.server.rbac import authorize_session_request, require_owner_route

        actor, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None or actor is None:
            return JSONResponse(content={"error": tr("trusted owner authority required", "需要所有者权限")}, status_code=403 if auth_err and auth_err.status_code == 403 else (auth_err.status_code if auth_err else 403))
        _, sess_err = authorize_session_request(request, session_id, "system:reload")
        if sess_err is not None:
            return sess_err
        if not isinstance(body, dict) or "limits" not in body:
            return JSONResponse(content={"error": "body must contain limits and base_revision"}, status_code=400)
        # Authority comes from the authenticated connection only. A body-supplied
        # "authority" is a forgery attempt and is refused, never merged in.
        if set(body) != {"limits", "base_revision"}:
            return JSONResponse(content={"error": tr("trusted owner authority required", "需要所有者权限")}, status_code=403)
        try:
            resource_limits_view(session_id)
        except KeyError:
            return JSONResponse(content={"error": tr("session not found", "没有这个对话")}, status_code=404)
        authority = actor
        try:
            from openprogram.runtime.jobs.resource_governance import save_session_resource_limits
            with resource_limits_lock:
                current = resource_limits_view(session_id)
                if not isinstance(body["base_revision"], str) or not hmac.compare_digest(
                    body["base_revision"], current["revision"],
                ):
                    return JSONResponse(
                        content={"error": tr("resource limits changed", "资源限制已被更改"), "revision": current["revision"]},
                        status_code=409,
                    )
                save_session_resource_limits(session_id, body["limits"], authority=authority)
                return JSONResponse(content=resource_limits_view(session_id))
        except PermissionError:
            return JSONResponse(content={"error": tr("owner authority required", "需要所有者权限")}, status_code=403)
        except (TypeError, ValueError) as exc:
            return JSONResponse(content={"error": said(exc)}, status_code=400)

    @app.get("/api/config")
    def get_config(request: Request):
        _, auth_err = require_owner_route(request, "system:read")
        if auth_err is not None:
            return auth_err
        from openprogram.models.auth.services import SERVICES, stored_key
        masked = {}
        for svc in SERVICES:
            value = stored_key(svc.env_vars[0])
            if value:
                masked[svc.env_vars[0]] = mask_credential(value)
        return JSONResponse(content={"api_keys": masked})

    # /api/settings — the schema-driven settings the TUI panel + `openprogram
    # config` use, mirrored over REST so the web pages render the SAME source.
    @app.get("/api/settings")
    def get_settings_api(request: Request, scope: str = ""):
        if scope in {"memory", "editor", "interface"}:
            _, _, auth_err = require_route_scope(request, "chat:read")
        else:
            _, auth_err = require_owner_route(request, "system:read")
        if auth_err is not None:
            return auth_err
        from openprogram.state.settings import get_settings
        # A page reads only its own rows: Memory, the editor rows the prompt
        # inputs follow (``editor.vim_mode``), or what every window draws by,
        # which holds the editor rows too: a window that opens asks once.
        if scope == "interface":
            from .interface_view import view_offered
            # The question is the owner's: nobody else could store the answer.
            _, not_owner = require_owner_route(request, "system:reload")
            return JSONResponse(content={
                "settings": [*get_settings(key_prefix="interface."), *get_settings(key_prefix="editor.")], "offer": not_owner is None and view_offered(),
            })
        prefix = {"memory": "memory.", "editor": "editor."}.get(scope)
        return JSONResponse(content={
            "settings": get_settings(key_prefix=prefix),
        })

    @app.post("/api/settings")
    async def set_setting_api(request: Request, body: Any = Body(default=None)):
        """Set one schema-declared setting. Credentials are not settings — they
        go through /api/config and the account endpoints, which mask and
        rotate; ``set_setting`` writes plain config with neither."""
        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        from openprogram.interfaces.server.request_validation import (
            validate_set_setting_payload,
        )

        try:
            key, value = validate_set_setting_payload(body, allow_extra_keys=False)
        except ValueError as exc:
            return JSONResponse(content={"error": said(exc)}, status_code=400)
        from openprogram.host.worker.ports import with_port_owner_note
        from openprogram.state.settings import set_setting
        res = await asyncio.to_thread(
            lambda: with_port_owner_note(key, set_setting(key, value))
        )
        if key == "voice.cloud_policy" and not res.get("error"):
            try:
                from openprogram.interfaces.server import server as _srv
                _srv._broadcast(json.dumps({  # noqa: SLF001
                    "type": "voice_policy_changed",
                    "data": {"cloud_policy": res.get("value")},
                }, default=str))
            except Exception:
                _log.debug("voice_policy_changed broadcast skipped", exc_info=True)
        return JSONResponse(content=res, status_code=400 if res.get("error") else 200)

    @app.post("/api/config")
    async def save_config(request: Request, body: Any = Body(default=None)):
        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        if not isinstance(body, dict) or set(body) != {"api_keys"}:
            return JSONResponse(
                content={"error": "body must contain only api_keys"},
                status_code=400,
            )
        items = body["api_keys"]
        if not isinstance(items, dict):
            return JSONResponse(
                content={"error": "api_keys must be an object"},
                status_code=400,
            )

        # Validate the complete request before probing or mutating anything.
        for key, val in items.items():
            if not is_declared_credential_name(key):
                return JSONResponse(
                    content={"error": tr(f"unknown credential name: {key}", f"没有这个凭据名称：{key}")},
                    status_code=400,
                )
            if not is_nonempty_printable_ascii(val):
                return JSONResponse(
                    content={"error": tr(f"{key}: invalid credential value", f"{key}：凭据的值无效")},
                    status_code=400,
                )

        for key, val in items.items():
            error = await asyncio.to_thread(_validate_api_key, key, val)
            if error is not None:
                return JSONResponse(
                    content={"error": tr(f"{key}: credential rejected", f"{key}：凭据被拒绝")},
                    status_code=400,
                )

        # Each key goes to the credential store, for the company its name
        # names (``services.save_key``); nothing is written to the process
        # environment or to config.json.
        from openprogram.models.auth.services import save_key
        for key, val in items.items():
            if await asyncio.to_thread(save_key, key, val) is None:
                return JSONResponse(
                    content={"error": tr(f"{key}: no service reads this key", f"{key}：没有服务使用这个密钥")},
                    status_code=400,
                )
        return JSONResponse(content={"saved": True})

    @app.delete("/api/config/key/{env_var}")
    async def delete_config_key(env_var: str, request: Request):
        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        if not await asyncio.to_thread(is_declared_credential_name, env_var):
            return JSONResponse(
                content={"error": tr("unknown credential name", "没有这个凭据名称")},
                status_code=404,
            )
        if await request.body():
            return JSONResponse(
                content={"error": "request body is not allowed"},
                status_code=400,
            )

        def remove() -> None:
            from openprogram.models.auth.services import remove_key
            remove_key(env_var)

        await asyncio.to_thread(remove)
        return Response(status_code=204)

    @app.post("/api/config/verify")
    async def verify_key(request: Request, body: Any = Body(default=None)):
        """Probe one credential without saving it."""
        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        if not isinstance(body, dict) or not set(body).issubset({"env", "value"}):
            return JSONResponse(
                content={"error": "body must contain only env and value"},
                status_code=400,
            )
        env_var = body.get("env")
        if not is_declared_credential_name(env_var):
            return JSONResponse(
                content={"error": tr("unknown credential name", "没有这个凭据名称")}, status_code=404
            )

        from openprogram.models.auth.services import key_for_env_var, stored_key

        if "value" in body:
            value = body["value"]
            if not is_nonempty_printable_ascii(value):
                return JSONResponse(
                    content={"error": tr("invalid credential value", "凭据的值无效")}, status_code=400
                )
            stored = stored_key(env_var)
            if stored and value == mask_credential(stored):
                return JSONResponse(
                    content={"error": tr("a masked value is not a credential", "遮盖后的值不是凭据")},
                    status_code=400,
                )
        else:
            value = key_for_env_var(env_var)
            if not value:
                return JSONResponse(content={"valid": False, "error": tr("No key stored", "没有保存密钥")})

        error = await asyncio.to_thread(_validate_api_key, env_var, value)
        return JSONResponse(content={"valid": error is None, "error": error})
