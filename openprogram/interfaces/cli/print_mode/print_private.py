"""``--print --private``: a conversation of one call, deleted once its output is written.

It is an ordinary private conversation (``interfaces/server/server_runtime/private_chats.py``):
no list, search, memory or backup has it while the call runs. The Worker deletes
it when it ran the turn, otherwise this process does. One that could not be
deleted is named on stderr; the Worker deletes it later by itself.

docs/reference/design/runtime/session/private-chat.html
"""
from __future__ import annotations

import logging
import sys
from typing import Any

from openprogram.host._platform.language import Both, said, tr

_log = logging.getLogger(__name__)


def session_fields(private: bool) -> dict[str, Any]:
    """What ``create_session`` takes for the conversation of a private call; nothing for any other."""
    if not private:
        return {}
    from openprogram.interfaces.server.server_runtime import private_chats

    return private_chats.session_fields(True)


def end(run) -> None:
    """Delete the conversation of ``run``, and say when that is not certain."""
    from openprogram.interfaces.cli.print_mode import print_turn

    if not run.private or not run.session_id or run.transport is None:
        return      # nothing was sent
    try:
        if run.transport == print_turn.TRANSPORT_WORKER:
            _on_worker(run.session_id)
        elif run.left_running:
            raise RuntimeError(Both("its turn has not ended", "它的这一轮还没有结束"))
        else:
            delete_here(run.session_id)
    except Exception as exc:  # noqa: BLE001 - the reply is already out
        _log.warning("private conversation %s was not deleted", run.session_id, exc_info=True)
        print(tr(f"[warning] the deletion of the private conversation was not confirmed ({exc}). OpenProgram deletes it "
                 "at the latest five minutes after its next start, or 24 hours after its last message; now: "
                 f"openprogram sessions delete {run.session_id} --yes",
                 f"[警告] 无法确认私密对话已删除（{said(exc)}）。OpenProgram 最迟在下次启动五分钟后，或在最后一条消息 24 小时后删除它；"
                 f"立即删除：openprogram sessions delete {run.session_id} --yes"), file=sys.stderr)


def _on_worker(session_id: str) -> None:
    from openprogram.interfaces.cli.commands.conversations.sessions import _session_http
    from openprogram.interfaces.cli.print_mode.worker_turn import resolve_worker

    endpoint = resolve_worker()
    if endpoint is None:
        raise RuntimeError(Both("OpenProgram is not running", "OpenProgram 未运行"))
    _session_http(endpoint, "POST", "/api/sessions/delete", {"session_id": session_id}, target=session_id, timeout=30.0)


def delete_here(session_id: str) -> None:
    """Delete a private conversation without a Worker, with its traces and the conversations started from it."""
    from openprogram.interfaces.server.server_runtime import private_chats
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    if not db.is_created(session_id):
        return
    children = private_chats.started_from(session_id)
    sessions = private_chats.engine_sessions(session_id)
    db.delete_session(session_id)
    private_chats.forget_traces(session_id, sessions)
    for child in children:
        delete_here(child)


__all__ = ["delete_here", "end", "session_fields"]
