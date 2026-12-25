"""The ``chat`` action's local builtin command phase.

Local builtin commands execute backend-side. Status/clear return a
local reply and stop. A command may instead return one ``invoke``
descriptor: dispatch that registered Agent method through the
same forced-call boundary as Programs. A Goal starts or resumes through
an ordinary chat turn and its acknowledgement.
"""
from __future__ import annotations

import json

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.server.caller import authority_of
from openprogram.state.store.session.conversation_work import run_for_conversation

from .turn_request import _ChatRequest
from .turn_request import _send_chat_error
from .turn_repeat import run_admission
from .turn_request import _client_request_id
from .turn_request import _with_client_request_id
from .turn_request import request_receipt_fields

# ``_validate_local_surface`` result when the Page context was rejected.
_STALE = object()


def _resolve_local_command(text: str, session_id: str):
    # One resolver for every surface (``--print`` runs the same commands).
    from openprogram.runtime.conversation.turn_admission import local_commands
    return local_commands.resolve(text, session_id)


def _is_scoped(ws) -> bool:
    """Whether the socket belongs to someone else than the owner."""
    from openprogram.state.authority import is_scoped_principal

    state = (getattr(ws, "scope", None) or {}).get("state")
    return is_scoped_principal(state.get("authority") if isinstance(state, dict) else None)


async def _validate_local_surface(ws, surface_ref: dict | None, session_id: str):
    """The Page context a local command may run against.

    ``None`` when no surface was sent, the validated binding otherwise, or
    ``_STALE`` after sending the error frame for a stale or foreign one.
    """
    _validated_surface = None
    if surface_ref is not None:
        _surface_window = surface_ref.get("window_id")
        _surface_tab = surface_ref.get("tab_id")
        from openprogram.interfaces.server.websocket_actions import webtab
        _surface_version_valid = (
            type(surface_ref.get("version")) is int
            and surface_ref.get("version") == 1
        )
        _surface_tab_valid = (
            _surface_tab is None
            or (
                isinstance(_surface_tab, str)
                and bool(_surface_tab)
            )
        )
        _surface_window_owned = (
            isinstance(_surface_window, str)
            and bool(_surface_window)
            and any(
                owner is ws and window_id == _surface_window
                for owner, window_id, _revision
                in webtab.registered_desktop_windows()
            )
        )
        if not (
            _surface_version_valid
            and _surface_tab_valid
            and _surface_window_owned
        ):
            await _send_chat_error(
                ws, session_id, "page_context_stale",
                tr("The submitted Page context is stale or belongs to another desktop window.",
                   "提交的页面上下文已失效，或属于另一个桌面窗口。"),
            )
            return _STALE
        _validated_surface = {
            "version": 1,
            "window_id": _surface_window,
        }
        if _surface_tab:
            _validated_surface["tab_id"] = _surface_tab
    return _validated_surface


async def _send_local_error(ws, session_id: str, code: str, content: str) -> None:
    await _send_chat_error(ws, session_id, code, content)


async def _run_local_invocation(ws, _invoke: dict, session_id: str,
                                _validated_surface, *, chat_request_fingerprint: str | None = None) -> None:
    """Dispatch the Agent method a local command returned, then ack it."""
    _name = str(_invoke.get("name") or "")
    _kwargs = _invoke.get("kwargs")
    if not _name or not isinstance(_kwargs, dict):
        await _send_local_error(
            ws, session_id, "invalid_local_invocation",
            tr("Local command returned an invalid invocation.", "本地命令返回了无效的调用。"),
        )
        return
    from openprogram.interfaces.server.routes.chat import (
        run_agent_method_call,
    )
    _run_options = {"authority": authority_of(getattr(ws, "scope", None))}
    if _validated_surface:
        _run_options["origin_window_id"] = _validated_surface[
            "window_id"
        ]
        _run_options["surface_ref"] = _validated_surface
    _request_id = _client_request_id.get()
    if _request_id:
        _run_options["client_request_id"] = _request_id
        if chat_request_fingerprint:
            _run_options["chat_request_fingerprint"] = chat_request_fingerprint
    # The chat handler already owns the send key. Keep it until this
    # thread has finished, even when the socket disconnects.
    _run = await run_admission(
        session_id, run_agent_method_call, _name, _kwargs, session_id, **_run_options,
    )
    if "error" in _run:
        await _send_chat_error(
            ws, session_id, _run.get("code") or "function_call_failed",
            said(_run.get("error") or tr("Function call failed.", "函数调用失败。")),
            **request_receipt_fields(_run),
        )
        return
    if not _run.get("execution_id"):
        await _send_local_error(
            ws, session_id, "execution_admission_failed",
            tr("Function execution was not admitted.", "函数的执行没有被接受。"),
        )
        return
    from .turn import _join_and_read
    _first_read, _end_parking = await _join_and_read(ws, _run.get("session_id", session_id))
    try:
        await ws.send_text(json.dumps({
            "type": "chat_ack",
            "data": _with_client_request_id({
                **_first_read,
                "session_id": _run.get("session_id", session_id),
                "msg_id": _run.get("msg_id", ""),
                "execution_id": _run["execution_id"],
                "function_run": True,
            }),
        }))
    finally:
        _end_parking()


def _may_run_commands(ws) -> bool:
    """Whether the sender may run the commands that act here, not in a turn: ``/references``
    and ``/keybindings`` change the owner's settings. A turn, ``/goal``'s too, has its sender's authority."""
    from openprogram.runtime.permissions.authority import restricted_mesh_peer_authority

    return (restricted_mesh_peer_authority() is not None
            or authority_of(getattr(ws, "scope", None))["authority_tier"] == "owner")


async def _run_local_command(ws, req: _ChatRequest) -> bool:
    """Run a local builtin command, if the text is one.

    Returns ``False`` when the command finished the turn; ``True`` to go on
    with a model turn (``req.text`` may now be the command's ``send_text``).
    """
    text = req.text
    session_id = req.session_id
    if not text.startswith("/"):
        return True
    _local_res = await run_for_conversation(session_id, _resolve_local_command, text, session_id)
    if _local_res is None:
        # A missing registry entry must never send a Goal control to the model.
        if text.split(maxsplit=1)[0].lower() == "/goal":
            await _send_local_error(ws, session_id, "goal_command_unavailable",
                                    tr("The Goal command is unavailable. No turn was started.",
                                       "Goal 命令不可用，没有开始新的回合。"))
            return False
        return True
    if _local_res.command_name != "goal" and not _may_run_commands(ws):
        await _send_local_error(ws, session_id, "forbidden",
                                tr(f"Only the owner of this computer may run /{_local_res.command_name}.",
                                   f"只有这台电脑的所有者可以运行 /{_local_res.command_name}。"))
        return False
    _validated_surface = await _validate_local_surface(
        ws, req.surface_ref, session_id,
    )
    if _validated_surface is _STALE:
        return False
    from openprogram.runtime.conversation.turn_admission import local_commands
    # The command runs on the branch it was sent on.
    _outcome = await run_admission(
        session_id, local_commands.run, _local_res, session_id, branch_id=req.side_branch_id,
        scoped=_is_scoped(ws),
    )
    if _outcome.refused:
        # ``--print`` reports the kind of a failure, as its own process does.
        await _send_chat_error(ws, session_id, "command_untrusted", _outcome.text, kind="command_untrusted")
        return False
    _out = {"text": _outcome.text, "invoke": _outcome.invoke, "send_text": _outcome.send_text}
    _reply_text = str(_out.get("text") or "")
    if _outcome.starts_goal:
        # The message that sets a Goal is labelled Goal in the transcript;
        # it says what a reply line would, so none is sent.
        req.starts_goal = True
        _reply_text = ""
    elif not (_reply_text or _outcome.invoke or _outcome.send_text):
        # Nothing follows this frame: without it the sender waits for good.
        _reply_text = tr(f"/{_local_res.command_name} finished without output.", f"/{_local_res.command_name} 已完成，没有输出。")
    elif _outcome.command == "goal" and _outcome.send_text:
        # Resume is an ordinary turn. A local_command reply would tell
        # the client to release this send before its chat_ack arrives.
        _reply_text = ""
    if _reply_text:
        await ws.send_text(json.dumps({
            "type": "chat_response",
            "data": _with_client_request_id({"type": "local_command",
                                             "session_id": session_id,
                                             "command": _local_res.command_name,
                                             "content": _reply_text}),
        }))
    _invoke = _out.get("invoke")
    if isinstance(_invoke, dict):
        await _run_local_invocation(
            ws, _invoke, session_id, _validated_surface, chat_request_fingerprint=req.client_request_fingerprint)
        return False
    _send_text = _out.get("send_text")
    if not _send_text:
        return False
    req.text = str(_send_text)
    return True
