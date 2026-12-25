"""Channel & session-alias WS actions.

list_channel_accounts / start_channel_login / add_channel_account /
list_channel_bindings / add_binding / remove_binding /
list_session_aliases / attach_session / detach_session
"""
from __future__ import annotations

import logging
import asyncio
import contextvars
import json
import threading
from typing import Optional

from openprogram.host._platform.language import said, tr

_log = logging.getLogger(__name__)


def _require_local_ws(ws) -> bool:
    """Allow local loopback sockets (or in-process unit fakes lacking .client)."""
    if getattr(ws, "client", None) is None:
        return True
    from openprogram.interfaces.server.owner_auth import is_local_loopback_request
    return is_local_loopback_request(ws)


async def handle_list_channel_accounts(ws, cmd: dict):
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
    await ws.send_text(json.dumps({
        "type": "channel_accounts", "data": rows,
    }, default=str))


async def handle_start_channel_login(ws, cmd: dict):
    """QR-based login (wechat only) — spawns iLink flow on worker thread."""
    if not _require_local_ws(ws):
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": tr("channel management requires a local owner connection", "只能由所有者在这台电脑上管理渠道")},
        }))
        return
    ch = (cmd.get("channel") or "").strip().lower()
    acct_id = (cmd.get("account_id") or "default").strip()
    if ch != "wechat":
        await ws.send_text(json.dumps({
            "type": "qr_login",
            "data": {"phase": "error",
                      "channel": ch, "account_id": acct_id,
                      "message": tr(f"QR login not supported for {ch!r}", f"{ch!r} 不支持扫码登录")},
        }))
        return
    target_loop = asyncio.get_running_loop()
    target_ws = ws
    stop_event = threading.Event()

    def _push(env: dict) -> None:
        safe_env = {k: v for k, v in env.items() if k != "credentials"}
        if env.get("message"):
            safe_env["message"] = said(env["message"])
        env_full = {"type": "qr_login",
                     "data": {"channel": ch,
                               "account_id": acct_id,
                               **safe_env}}
        payload = json.dumps(env_full, default=str)

        async def _send():
            try:
                await target_ws.send_text(payload)
            except Exception:
                # Socket closed: stop background QR polling instead of leaking the thread.
                stop_event.set()
                _log.debug("qr_login frame not delivered for %s", ch, exc_info=True)

        target_loop.call_soon_threadsafe(
            lambda: asyncio.ensure_future(_send()))

    def _runner():
        try:
            from openprogram.interfaces.channels.implementations.wechat import (
                login_account_event_driven,
            )
            login_account_event_driven(acct_id, _push, stop_event=stop_event)
        except Exception as e:
            _push({"phase": "error",
                    "message": f"{type(e).__name__}: {said(e)}"})

    # In the context of the command, which has the language of whoever scans the code.
    threading.Thread(target=contextvars.copy_context().run, args=(_runner,), daemon=True).start()


async def handle_add_channel_account(ws, cmd: dict):
    """Token-based registration for discord / telegram / slack."""
    if not _require_local_ws(ws):
        await ws.send_text(json.dumps({
            "type": "channel_account_added",
            "data": {"ok": False, "error": tr("channel management requires a local owner connection", "只能由所有者在这台电脑上管理渠道")},
        }))
        return
    from openprogram.interfaces.channels import accounts as _acc
    from openprogram.interfaces.server.request_validation import (
        validate_channel_account_credentials,
    )

    try:
        ch, acct_id, creds = validate_channel_account_credentials(
            cmd.get("channel"), cmd.get("account_id"), cmd.get("token"), cmd.get("app_token"),
        )
    except ValueError as exc:
        await ws.send_text(json.dumps({
            "type": "channel_account_added",
            "data": {"ok": False, "error": said(exc)},
        }))
        return
    try:
        _acc.create(ch, acct_id)
    except ValueError:
        # already exists — fall through to credential update
        pass
    _acc.save_credentials(ch, acct_id, creds)
    await ws.send_text(json.dumps({
        "type": "channel_account_added",
        "data": {"ok": True, "channel": ch, "account_id": acct_id},
    }))


async def handle_remove_channel_account(ws, cmd: dict):
    """删一个 channel account + 其所有 binding + 会话解绑."""
    if not _require_local_ws(ws):
        await ws.send_text(json.dumps({
            "type": "channel_account_removed",
            "data": {"ok": False, "error": tr("channel management requires a local owner connection", "只能由所有者在这台电脑上管理渠道")},
        }))
        return
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions.chat.conversation_channel import (
        remove_channel_account_and_unbind,
    )
    try:
        ch, acct_id, _ = await asyncio.to_thread(
            remove_channel_account_and_unbind, _s, cmd.get("channel") or "", cmd.get("account_id") or "",
        )
    except ValueError as exc:
        await ws.send_text(json.dumps({
            "type": "channel_account_removed",
            "data": {"ok": False, "error": said(exc)},
        }))
        return
    await ws.send_text(json.dumps({
        "type": "channel_account_removed",
        "data": {"ok": True, "channel": ch, "account_id": acct_id},
    }))


async def handle_list_channel_bindings(ws, cmd: dict):
    from openprogram.interfaces.channels import bindings as _bindings_mod
    rows = _bindings_mod.list_all()
    await ws.send_text(json.dumps({
        "type": "channel_bindings", "data": rows,
    }, default=str))


async def handle_add_binding(ws, cmd: dict):
    if not _require_local_ws(ws):
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": tr("channel management requires a local owner connection", "只能由所有者在这台电脑上管理渠道")},
        }))
        return
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.channels import bindings as _bindings_mod
    from openprogram.interfaces.server.request_validation import (
        validate_channel_binding_payload,
    )
    from openprogram.interfaces.server.websocket_actions.chat.conversation_channel import (
        broadcast_binding_changed,
    )
    from openprogram.operations.worker import current_worker_pid, spawn_detached

    try:
        agent_id, match = validate_channel_binding_payload(
            cmd.get("agent_id"),
            cmd.get("channel"),
            account_id=cmd.get("account_id"),
            peer=cmd.get("peer"),
            peer_kind=cmd.get("peer_kind"),
        )
        entry = _bindings_mod.add(agent_id, match)
    except ValueError as exc:
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": said(exc)},
        }, default=str))
        return
    if current_worker_pid() is None:
        spawn_detached()
    broadcast_binding_changed(_s, "added", entry)


async def handle_remove_binding(ws, cmd: dict):
    if not _require_local_ws(ws):
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": tr("channel management requires a local owner connection", "只能由所有者在这台电脑上管理渠道")},
        }))
        return
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.channels import bindings as _bindings_mod
    from openprogram.interfaces.server.websocket_actions.chat.conversation_channel import (
        broadcast_binding_changed,
    )
    removed = _bindings_mod.remove(cmd.get("binding_id") or "")
    broadcast_binding_changed(_s, "removed", removed)


async def handle_list_session_aliases(ws, cmd: dict):
    from openprogram.runtime.agent_registry import session_aliases as _sa
    rows = _sa.list_all()
    await ws.send_text(json.dumps({
        "type": "session_aliases", "data": rows,
    }, default=str))


async def handle_attach_session(ws, cmd: dict):
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.agent_registry import session_aliases as _sa
    from openprogram.interfaces.server import persistence as _p
    session_id = cmd.get("session_id") or ""
    if not session_id:
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": "session_id required"},
        }, default=str))
        return
    # The owner and the session row are read under the conversation's
    # lock: off the event loop, so a held conversation delays only this.
    await asyncio.to_thread(_attach_session, _s, _sa, _p, cmd, session_id)


def _sync_alias_session_memory(_s, _sa, session_id: str, channel: Optional[str],
                               account_id: Optional[str], peer_id: Optional[str]) -> None:
    """Keep ``_s._sessions`` aligned with session alias changes and broadcast to UI."""
    from openprogram.interfaces.server.websocket_actions.chat.conversation_channel import _broadcast_frame

    with _s._sessions_lock:
        conv = _s._sessions.get(session_id)
        if channel:
            if conv is not None:
                conv["channel"] = channel
                conv["account_id"] = account_id
                conv["peer"] = peer_id
                conv["peer_display"] = None
            data = {
                "session_id": session_id,
                "ok": True,
                "channel": channel,
                "account_id": account_id,
                "peer": peer_id,
                "peer_display": None,
            }
        else:
            nxt_ch: Optional[str] = None
            nxt_acct: Optional[str] = None
            nxt_peer: Optional[str] = None
            nxt_display: Optional[str] = None
            sess = None
            try:
                from openprogram.runtime.context.session_database import default_db
                sess = default_db().get_session(session_id)
            except Exception:
                _log.debug("failed reading session %s during alias sync", session_id, exc_info=True)
            if sess is not None:
                nxt_ch = (sess.get("channel") or "").strip().lower() or None
                nxt_acct = (sess.get("account_id") or "").strip() or None if nxt_ch else None
                raw_peer = sess.get("peer_id") or (
                    sess["peer"].get("id") if isinstance(sess.get("peer"), dict) else sess.get("peer")
                )
                nxt_peer = (str(raw_peer or "").strip() or None) if nxt_ch else None
                nxt_display = (str(sess.get("peer_display") or "").strip() or None) if nxt_ch else None
            else:
                remaining = [r for r in _sa.list_for_session(session_id) if r.get("channel")]
                if remaining:
                    nxt = remaining[0]
                    nxt_ch = nxt["channel"]
                    nxt_acct = nxt["account_id"]
                    nxt_peer = str((nxt.get("peer") or {}).get("id") or "") or None
            if conv is not None:
                conv["channel"] = nxt_ch
                conv["account_id"] = nxt_acct
                conv["peer"] = nxt_peer
                conv["peer_display"] = nxt_display
            data = {
                "session_id": session_id,
                "ok": True,
                "channel": nxt_ch,
                "account_id": nxt_acct,
                "peer": nxt_peer,
                "peer_display": nxt_display,
            }
    _broadcast_frame(_s, {"type": "session_channel_updated", "data": data})


def _attach_session(_s, _sa, _p, cmd: dict, session_id: str) -> None:
    from openprogram.operations.worker import current_worker_pid, spawn_detached
    owner = _p.resolve_agent_for_conv(session_id)
    if owner is None:
        owner = _s._default_agent_id()
        try:
            from openprogram.runtime.context.session_database import default_db
            db = default_db()
            if db.get_session(session_id) is None:
                db.create_session(
                    session_id, owner,
                    title="New conversation",
                    source="tui",
                )
        except Exception:
            # Session creation is best-effort.
            _log.warning("session row not created for %s", session_id, exc_info=True)
    row, replaced = _sa.attach(
        channel=cmd.get("channel") or "",
        account_id=cmd.get("account_id") or "default",
        peer_kind=cmd.get("peer_kind") or "direct",
        peer_id=cmd.get("peer_id") or "",
        agent_id=owner,
        session_id=session_id,
    )
    if current_worker_pid() is None:
        spawn_detached()
    _s._broadcast(json.dumps({
        "type": "session_alias_changed",
        "data": {
            "action": "attached",
            "alias": row,
            "replaced": replaced,
        },
    }, default=str))
    if isinstance(replaced, dict) and replaced.get("session_id") and replaced["session_id"] != session_id:
        _sync_alias_session_memory(_s, _sa, replaced["session_id"], None, None, None)
    _sync_alias_session_memory(
        _s, _sa, session_id, row["channel"], row["account_id"],
        str((row.get("peer") or {}).get("id") or "") or None,
    )


async def handle_detach_session(ws, cmd: dict):
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.agent_registry import session_aliases as _sa
    removed = await asyncio.to_thread(
        _sa.detach,
        channel=cmd.get("channel") or "",
        account_id=cmd.get("account_id") or "default",
        peer_kind=cmd.get("peer_kind") or "direct",
        peer_id=cmd.get("peer_id") or "",
    )
    _s._broadcast(json.dumps({
        "type": "session_alias_changed",
        "data": {"action": "detached", "alias": removed},
    }, default=str))
    if isinstance(removed, dict) and removed.get("session_id"):
        await asyncio.to_thread(_sync_alias_session_memory, _s, _sa, removed["session_id"], None, None, None)


ACTIONS = {
    "list_channel_accounts": handle_list_channel_accounts,
    "start_channel_login": handle_start_channel_login,
    "add_channel_account": handle_add_channel_account,
    "remove_channel_account": handle_remove_channel_account,
    "list_channel_bindings": handle_list_channel_bindings,
    "add_binding": handle_add_binding,
    "remove_binding": handle_remove_binding,
    "list_session_aliases": handle_list_session_aliases,
    "attach_session": handle_attach_session,
    "detach_session": handle_detach_session,
}
