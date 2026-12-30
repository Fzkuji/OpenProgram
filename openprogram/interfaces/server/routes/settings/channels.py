"""Channel adapter HTTP endpoints — health badge + accounts + bindings.

Health endpoint (status badge):
  GET /api/channels/{platform}/{account_id}/status

Accounts CRUD:
  GET    /api/channels/accounts
  POST   /api/channels/accounts          {channel, account_id, token}
  DELETE /api/channels/accounts/{channel}/{account_id}

Group chat access:
  POST   /api/channels/access/group-users   {channel, account_id, user_id, access}
  DELETE /api/channels/access/group-users/{channel}/{account_id}/{user_id}

Bindings CRUD:
  GET    /api/channels/bindings
  POST   /api/channels/bindings          {agent_id, channel, account_id?, peer?, peer_kind?}
  DELETE /api/channels/bindings/{id}

低频操作走 HTTP 比 WS 简洁 (一次 request 拿一次 response, 不用监听
specific envelope 类型). WeChat QR 登录因为是流式仍走 WS
``start_channel_login`` action (前端 WS 现有连接已经在, 不重复实现).

实际写凭据 / 路由表的逻辑跟 WS action 共享同一份代码 (channels.accounts
+ channels.bindings 模块), 所以两条 API 表面不同但语义一致.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from openprogram.host._platform.language import said, tr

_log = logging.getLogger(__name__)


class AddAccountRequest(BaseModel):
    channel: str
    account_id: str
    token: str
    app_token: str | None = None


class AddGroupUserRequest(BaseModel):
    channel: str
    account_id: str = "default"
    user_id: str
    access: str


class AddBindingRequest(BaseModel):
    agent_id: str
    channel: str
    account_id: str | None = None
    peer: str | None = None
    peer_kind: str | None = "direct"


class ApprovePairingRequest(BaseModel):
    channel: str
    account_id: str = "default"
    code: str


def _require_local_request(request: Request) -> None:
    """Pairing codes and mutations are available only on loopback."""
    from openprogram.interfaces.server.owner_auth import is_local_loopback_request

    if not is_local_loopback_request(request):
        raise HTTPException(
            status_code=403,
            detail=tr("channel access management requires a local owner request", "只能由所有者在这台电脑上管理渠道的访问权限"),
        )


def _account_key(path) -> str | None:
    """``<channel>:<account>`` for a file under ``<state>/channels``."""
    parts = path.parts
    try:
        at = len(parts) - 1 - parts[::-1].index("accounts")
    except ValueError:
        return None
    if at < 1 or at + 1 >= len(parts):
        return None
    return f"{parts[at - 1]}:{parts[at + 1]}"


_WEBHOOK_PLATFORMS = frozenset({"feishu", "dingtalk"})
_MAX_CHANNEL_WEBHOOK_BYTES = 256 * 1024


def _dispatch_channel_webhook(
    platform: str,
    account_id: str,
    headers: dict[str, str],
    body: bytes,
) -> tuple[int, dict]:
    """Verify and dispatch an inbound channel webhook off the event loop."""
    from openprogram.interfaces.channels import accounts as _acc

    ch = str(platform or "").strip().lower()
    acct = str(account_id or "").strip()
    if ch not in _WEBHOOK_PLATFORMS:
        return 404, {"error": "unknown_webhook_channel"}
    try:
        _acc._validate_path_id(acct, "account id")
    except ValueError:
        return 400, {"error": "invalid_account_id"}
    if not _acc.is_enabled(ch, acct) or not _acc.is_configured(ch, acct):
        return 404, {"error": "channel_account_not_active"}

    if ch == "feishu":
        from openprogram.interfaces.channels.implementations.feishu import dispatch_webhook
    else:
        from openprogram.interfaces.channels.implementations.dingtalk import dispatch_webhook
    try:
        return dispatch_webhook(acct, headers, body)
    except (ValueError, RuntimeError):
        _log.warning(
            "channel webhook dispatch failed for %s:%s due to account configuration",
            ch, acct, exc_info=True,
        )
        return 503, {"error": "channel_account_misconfigured"}
    except Exception:  # noqa: BLE001 - never leak internal errors on unauthenticated ingress
        _log.exception("unexpected channel webhook dispatch error for %s:%s", ch, acct)
        return 500, {"error": "webhook_dispatch_failed"}


def register(app: FastAPI) -> None:
    # Accounts the CLI adds, enables or signs in change the status too.
    from openprogram.interfaces.channels import _heartbeats  # noqa: F401 - publishes ``channels``
    from openprogram.host._platform import changes
    from openprogram.state.paths import get_state_dir
    changes.watch(get_state_dir() / "channels", "channels", recursive=True,
                  names={"account.json", "credentials.json"}, key=_account_key)

    # ----- health (heartbeat badge) -----------------------------------------
    @app.get("/api/channels/{platform}/{account_id}/status")
    def channel_status(platform: str, account_id: str):
        from openprogram.interfaces.channels import accounts as _acc
        from openprogram.interfaces.channels._heartbeats import (
            get_last_seen,
            get_stop,
            retry_remaining,
        )

        def not_running(state: str, **extra) -> JSONResponse:
            return JSONResponse(
                content={
                    "alive": False,
                    "state": state,
                    "last_seen_at": None,
                    "age_seconds": None,
                    **extra,
                }
            )

        # In the order that decides what the user has to do next.
        if not _acc.is_enabled(platform, account_id):
            return not_running("off")
        if not _acc.is_configured(platform, account_id):
            return not_running("no_token")
        stop_reason = get_stop(platform, account_id)
        if stop_reason is not None:
            return not_running(stop_reason)
        left = retry_remaining(platform, account_id)
        if left is not None:
            # The mark runs out on its own; the window reads again then.
            return not_running("reconnecting", recheck_in=round(left, 1))
        last = get_last_seen(platform, account_id)
        if last is None:
            # Usable account with no thread yet: the worker starts it
            # on its next sync, or the worker is not running.
            return not_running("unknown")
        # The mark is set when the adapter thread starts and cleared when it
        # ends (the thread says so), so a mark present is a live adapter.
        return JSONResponse(
            content={
                "alive": True,
                "state": "alive",
                "last_seen_at": last,
                "age_seconds": time.time() - last,
            }
        )

    # ----- accounts CRUD ----------------------------------------------------
    @app.get("/api/channels/accounts")
    def list_accounts():
        from openprogram.interfaces.channels import accounts as _acc
        rows = [
            {
                "channel": a.channel,
                "account_id": a.account_id,
                "name": a.name,
                "enabled": _acc.is_enabled(a.channel, a.account_id),
                "configured": _acc.is_configured(a.channel, a.account_id),
            }
            for a in _acc.list_all_accounts()
        ]
        return JSONResponse(content={"accounts": rows})

    @app.post("/api/channels/accounts")
    def add_account(request: Request, req: AddAccountRequest):
        _require_local_request(request)
        from openprogram.interfaces.channels import accounts as _acc
        from openprogram.interfaces.server.request_validation import (
            validate_channel_account_credentials,
        )

        try:
            ch, acct_id, creds = validate_channel_account_credentials(
                req.channel, req.account_id, req.token, req.app_token,
            )
        except ValueError as exc:
            raise HTTPException(400, said(exc)) from exc
        try:
            _acc.create(ch, acct_id)
        except ValueError:
            # already exists — fall through to credential update
            pass
        try:
            _acc.save_credentials(ch, acct_id, creds)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"{type(e).__name__}: {e}")
        return JSONResponse(
            content={"ok": True, "channel": ch, "account_id": acct_id},
        )

    @app.delete("/api/channels/accounts/{channel}/{account_id}")
    def remove_account(request: Request, channel: str, account_id: str):
        _require_local_request(request)
        from openprogram.interfaces.server import server as _s
        from openprogram.interfaces.server.websocket_actions.chat.conversation_channel import (
            remove_channel_account_and_unbind,
        )
        try:
            ch, acct_id, _ = remove_channel_account_and_unbind(_s, channel, account_id)
        except ValueError as exc:
            raise HTTPException(400, said(exc)) from exc
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"{type(e).__name__}: {e}")
        return JSONResponse(
            content={"ok": True, "channel": ch, "account_id": acct_id},
        )

    # ----- bindings CRUD ----------------------------------------------------
    @app.get("/api/channels/bindings")
    def list_bindings():
        from openprogram.interfaces.channels import bindings as _bindings_mod
        rows = _bindings_mod.list_all()
        return JSONResponse(content={"bindings": rows})

    @app.post("/api/channels/bindings")
    def add_binding(request: Request, req: AddBindingRequest):
        _require_local_request(request)
        from openprogram.interfaces.channels import bindings as _bindings_mod
        from openprogram.interfaces.server import server as _s
        from openprogram.interfaces.server.request_validation import (
            validate_channel_binding_payload,
        )
        from openprogram.interfaces.server.websocket_actions.chat.conversation_channel import (
            broadcast_binding_changed,
        )
        from openprogram.operations.worker import current_worker_pid, spawn_detached

        try:
            agent_id, match = validate_channel_binding_payload(
                req.agent_id,
                req.channel,
                account_id=req.account_id,
                peer=req.peer,
                peer_kind=req.peer_kind,
            )
            entry = _bindings_mod.add(agent_id, match)
        except ValueError as exc:
            raise HTTPException(400, said(exc)) from exc
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f"{type(e).__name__}: {e}")
        if current_worker_pid() is None:
            spawn_detached()
        try:
            broadcast_binding_changed(_s, "added", entry)
        except Exception:  # noqa: BLE001 - the binding is saved; only its notice is missing
            _log.warning("binding_changed notice not sent for %s", entry, exc_info=True)
        return JSONResponse(content={"ok": True, "binding": entry})

    @app.delete("/api/channels/bindings/{binding_id}")
    def remove_binding(request: Request, binding_id: str):
        _require_local_request(request)
        from openprogram.interfaces.channels import bindings as _bindings_mod
        from openprogram.interfaces.server import server as _s
        from openprogram.interfaces.server.websocket_actions.chat.conversation_channel import (
            broadcast_binding_changed,
        )
        removed = _bindings_mod.remove(binding_id)
        if not removed:
            raise HTTPException(404, f"no binding {binding_id!r}")
        try:
            broadcast_binding_changed(_s, "removed", removed)
        except Exception:  # noqa: BLE001 - removal already persisted
            _log.warning("binding_changed notice not sent for removed %s", binding_id, exc_info=True)
        return JSONResponse(content={"ok": True, "binding_id": binding_id})

    # ----- paired senders --------------------------------------------------
    @app.get("/api/channels/access")
    def list_access(request: Request):
        _require_local_request(request)
        from openprogram.interfaces.channels.inbound import _access
        from openprogram.interfaces.channels import accounts as _acc

        rows = []
        for account in _acc.list_all_accounts():
            data = _access.describe(account.channel, account.account_id)
            rows.append({
                "channel": account.channel,
                "account_id": account.account_id,
                "paired": [
                    {"user_id": user_id, **entry}
                    for user_id, entry in sorted(data["allowlist"].items())
                ],
                "pending": [
                    {"user_id": user_id, **entry}
                    for user_id, entry in sorted(data["pending"].items())
                ],
                "group_full_access": [
                    {"user_id": user_id, **entry}
                    for user_id, entry in sorted(data["group_full_access"].items())
                ],
                "group_chat_only": [
                    {"user_id": user_id, **entry}
                    for user_id, entry in sorted(data["group_chat_only"].items())
                ],
            })
        return JSONResponse(content={"accounts": rows})

    @app.post("/api/channels/access/group-users")
    def add_group_user(request: Request, body: AddGroupUserRequest):
        _require_local_request(request)
        from openprogram.interfaces.channels.inbound import _access
        from openprogram.interfaces.channels import accounts as _acc

        channel = body.channel.strip().lower()
        account_id = body.account_id.strip() or "default"
        if channel not in _access.GROUP_CHANNELS or _acc.get(channel, account_id) is None:
            raise HTTPException(status_code=404, detail=tr("no such group-capable account", "没有这个支持群组的账号"))
        try:
            user_id = _access.add_group_user(channel, account_id, body.user_id, body.access)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=said(exc)) from exc
        return JSONResponse(content={"ok": True, "user_id": user_id})

    @app.delete("/api/channels/access/group-users/{channel}/{account_id}/{user_id}")
    def remove_group_user(
        request: Request,
        channel: str,
        account_id: str,
        user_id: str,
    ):
        _require_local_request(request)
        from openprogram.interfaces.channels.inbound import _access

        try:
            removed = _access.remove_group_user(channel, account_id, user_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=said(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail=tr("group user not found", "没有这个群组用户"))
        return JSONResponse(content={"ok": True, "user_id": user_id})

    @app.post("/api/channels/access/approve")
    def approve_pairing(request: Request, body: ApprovePairingRequest):
        _require_local_request(request)
        from openprogram.interfaces.channels.inbound import _access

        try:
            user_id = _access.approve(
                body.channel.strip().lower(),
                body.account_id.strip() or "default",
                body.code,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=said(exc)) from exc
        if user_id is None:
            raise HTTPException(
                status_code=404,
                detail=tr("pending pairing code not found or expired", "配对码不存在或已过期"),
            )
        return JSONResponse(content={"ok": True, "user_id": user_id})

    @app.post("/hooks/channels/{platform}/{account_id}")
    async def channel_webhook(platform: str, account_id: str, request: Request):
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > _MAX_CHANNEL_WEBHOOK_BYTES:
                return JSONResponse({"error": "payload_too_large"}, status_code=413)
            chunks.append(chunk)
        body = b"".join(chunks)
        headers = {k.lower(): v for k, v in request.headers.items()}
        status_code, payload = await asyncio.to_thread(
            _dispatch_channel_webhook, platform, account_id, headers, body,
        )
        return JSONResponse(content=payload, status_code=status_code)

    @app.delete("/api/channels/access/{channel}/{account_id}/{user_id}")
    def revoke_pairing(
        request: Request,
        channel: str,
        account_id: str,
        user_id: str,
    ):
        _require_local_request(request)
        from openprogram.interfaces.channels.inbound import _access

        try:
            removed = _access.revoke(channel, account_id, user_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=said(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail=tr("paired sender not found", "没有这个已配对的发送者"))
        return JSONResponse(content={"ok": True, "user_id": user_id})
