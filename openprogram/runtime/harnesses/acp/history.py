"""The conversations an ACP agent keeps itself, listed and read through its own server.

How an agent stores its sessions is its own matter. An agent that offers ``session/list``
(``sessionCapabilities.list``) and ``session/load`` names them and replays one as the updates
a live turn sends (agentclientprotocol.com/protocol/session-list, .../session-setup). They
become conversations here as the transcripts of Claude Code and Codex do
(``external_import.service``): importing again adds only what is new, credentials in the text
are removed, and a session OpenProgram itself ran in the agent is already its conversation.

This happens only when the person asks for it, since the agent has to be started. Nothing is
sent to a model. ACP gives a session's last activity and no time for a message, so each message
shows that one.
"""
from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from openprogram.host._platform.language import Both
from openprogram.runtime.harnesses.acp import agents, client
from openprogram.runtime.harnesses.codex.client import AppServerError
from openprogram.runtime.harnesses.deepseek.engine import _content_text
from openprogram.runtime.harnesses.hermes.engine import _arguments, _result_text

_log = logging.getLogger(__name__)

#: The most sessions one listing takes, and the folders asked about beside the agent's own answer.
MOST = 1000
_FOLDERS = 40
_LOAD_SECONDS = 180.0


class HistoryError(RuntimeError):
    """Why an agent's conversations cannot be read; ``code``: ``unknown_harness``, ``not_installed``,
    ``not_supported``, ``not_signed_in`` or ``failed``."""

    def __init__(self, code: str, message: Both) -> None:
        super().__init__(message)
        self.code = code


@contextmanager
def _server(agent_id: str) -> Iterator[Any]:
    agent = agents.find(agent_id)
    if agent is None:
        raise HistoryError("unknown_harness", Both(f"{agent_id} is not an ACP agent.", f"{agent_id} 不是 ACP Agent。"))
    if client.binary_path(agent) is None:
        raise HistoryError("not_installed", Both(f"{agent.label} is not installed on this computer.",
                                                 f"这台电脑上没有安装 {agent.label}。"))
    try:
        server = client.start_acp_server(agent)
        try:
            if not (server.offers("list") and server.capabilities.get("loadSession")):
                raise HistoryError("not_supported", Both(f"{agent.label} does not list its conversations over ACP.",
                                                         f"{agent.label} 不支持通过 ACP 列出它的对话。"))
            yield server
        finally:
            server.close()
    except AppServerError as exc:
        code = "not_signed_in" if exc.code == client.AUTH_REQUIRED else "failed"
        raise HistoryError(code, Both.of(exc)) from exc


def _time(value: Any) -> float:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return 0.0


def _project_folders() -> list[str]:
    """The folders of the person's projects: an agent can answer without a folder for one folder only."""
    try:
        from openprogram.state.store.project.project_store import list_projects
        return [str(project.path) for project in list_projects() if project.path and not project.is_default][:_FOLDERS]
    except Exception:  # noqa: BLE001 - the agent's own answer remains
        _log.debug("project folders not read", exc_info=True)
        return []


def _listed(server: Any) -> list[dict]:
    """Every session the agent lists, each once."""
    found: dict[str, dict] = {}
    for folder in (None, *_project_folders()):
        cursor: Optional[str] = None
        while len(found) < MOST:
            params = {**({"cwd": folder} if folder else {}), **({"cursor": cursor} if cursor else {})}
            try:
                answer = server.request("session/list", params, timeout=60)
            except AppServerError as exc:
                if exc.exited or exc.code == client.AUTH_REQUIRED or folder is None:
                    raise
                break  # a folder it knows nothing of
            rows = answer.get("sessions") if isinstance(answer, dict) else None
            for row in rows or []:
                if isinstance(row, dict) and row.get("sessionId"):
                    found.setdefault(str(row["sessionId"]), row)
            following = answer.get("nextCursor") if isinstance(answer, dict) else None
            if not rows or not following or following == cursor:
                break
            cursor = str(following)
    return list(found.values())


def _candidates(agent_id: str, rows: Iterable[dict]) -> list[Any]:
    from openprogram.state.store.session.external_import.model import Candidate
    probe = client._probe_dir()
    label = agents.find(agent_id).label  # type: ignore[union-attr]
    return [Candidate(
        agent=agent_id, source_id=str(row["sessionId"]),
        # It has no file OpenProgram knows of; this only names it.
        path=Path("acp", agent_id, quote(str(row["sessionId"]), safe="")),
        cwd=str(row["cwd"]) if row.get("cwd") else None,
        title=" ".join(str(row.get("title") or "").split())[:200] or f"{label} conversation",
        updated_at=_time(row.get("updatedAt")), size=0,
    ) for row in rows if row.get("cwd") != probe]


def list_sessions(agent_id: str) -> list[dict[str, Any]]:
    """The agent's conversations with their import state, newest first."""
    from openprogram.state.store.session.external_import.service import with_state
    with _server(agent_id) as server:
        candidates = _candidates(agent_id, _listed(server))
        label = server.label
    return with_state(candidates, label)


def import_sessions(agent_id: str, ids: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
    """Import the conversations ``ids`` names, else every one that is new or went on, or may have; a row for each."""
    from openprogram.state.store.session.external_import.service import import_given, with_state
    wanted = None if ids is None else {str(one) for one in ids}
    with _server(agent_id) as server:
        candidates = [c for c in _candidates(agent_id, _listed(server)) if wanted is None or c.source_id in wanted]
        if wanted is None:
            pending = {row["source_id"] for row in with_state(candidates, server.label)
                       if row["state"] in ("new", "updated", "unchecked")}
            candidates = [c for c in candidates if c.source_id in pending]
        return import_given(candidates, lambda candidate: _read(server, candidate))


def _read(server: Any, candidate: Any) -> Any:
    """One conversation, as the updates ``session/load`` replays it with."""
    from openprogram.state.store.project.folder_trust import refused_elsewhere

    if candidate.cwd and (why := refused_elsewhere(candidate.cwd, f"{candidate.agent}-harness", server.label)):
        raise PermissionError(why["message"])    # it starts what the folder names as it opens the conversation
    updates: list[dict] = []
    came = threading.Event()

    def listen(message: dict) -> bool:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if message.get("method") != "session/update" or params.get("sessionId") != candidate.source_id:
            return False
        updates.append(params.get("update") or {})
        came.set()
        return True

    stop = server.listen(listen)
    try:
        server.request("session/load", {"sessionId": candidate.source_id, "cwd": candidate.cwd or str(Path.home()),
                                        "mcpServers": []}, timeout=_LOAD_SECONDS)
        while came.wait(0.2):  # an agent whose last updates come after its answer
            came.clear()
    finally:
        stop()
        if server.offers("close"):
            try:
                server.request("session/close", {"sessionId": candidate.source_id}, timeout=15)
            except AppServerError as exc:
                if exc.exited:
                    raise
    return parse(updates, candidate)


def parse(updates: Iterable[dict], candidate: Any) -> Any:
    """The conversation a list of ``session/update`` notifications says."""
    from openprogram.state.store.session.external_import.model import ExternalSession, ToolBlock, Turn
    session = ExternalSession(agent=candidate.agent, source_id=candidate.source_id, path=candidate.path,
                              cwd=candidate.cwd, title=candidate.title)
    at = candidate.updated_at or None
    calls: dict[str, ToolBlock] = {}
    before = ""
    speaking: Optional[str] = None  # the message id of the passage being written
    for update in updates:
        kind = str(update.get("sessionUpdate") or "")
        message_id = str(update.get("messageId") or "")
        if kind == "user_message_chunk":
            text = _content_text(update.get("content"))
            if before != kind or message_id and message_id != speaking:
                session.turns.append(Turn(user_text="", timestamp=at, ended_at=at, message_id=message_id or None))
            _picture(session.turns[-1], update.get("content"))
            session.turns[-1].user_text += text
        elif kind in ("agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"):
            if not session.turns:
                session.turns.append(Turn(user_text="", timestamp=at, ended_at=at))
            blocks = session.turns[-1].blocks
            if kind.endswith("_chunk"):
                _say(blocks, "text" if kind == "agent_message_chunk" else "thinking",
                     _content_text(update.get("content")), before == kind and message_id == (speaking or ""))
            else:
                _call(blocks, calls, update)
        else:
            continue  # its modes, commands and context use say nothing of the conversation
        before, speaking = kind, message_id
    for turn in session.turns:
        turn.user_text = _own_words(turn.user_text)
        # No message has a time of its own: what tells it is what it says, not when the session last moved.
        from openprogram.state.store.session.external_import.model import text_fingerprint
        turn.source_fingerprint = text_fingerprint(None, f"{turn.message_id or ''}\0{turn.user_text}")
    return session


def _own_words(text: str) -> str:
    """The message without what the agent's client put around it (a context block of its own)."""
    from openprogram.state.store.session.external_import.sanitize import clean_user_text
    return clean_user_text(text) or text.strip()


def _picture(turn: Any, content: Any) -> None:
    if isinstance(content, dict) and content.get("type") == "image" and isinstance(content.get("data"), str):
        turn.images.append((content["data"], str(content.get("mimeType") or "image/png"), None))


def _say(blocks: list, kind: str, text: str, goes_on: bool) -> None:
    last = blocks[-1] if blocks else None
    if goes_on and isinstance(last, dict) and last.get("type") == kind:
        last["text"] += text
    elif text:
        blocks.append({"type": kind, "text": text})


def _call(blocks: list, calls: dict, update: dict) -> None:
    from openprogram.state.store.session.external_import.model import ToolBlock
    call_id = str(update.get("toolCallId") or "")
    block = calls.get(call_id)
    if block is None:
        block = calls[call_id] = ToolBlock(
            call_id=re.sub(r"\s+", "_", call_id) or f"call-{len(calls)}", name=str(update.get("title") or "tool"),
            arguments=_arguments(update))
        blocks.append(block)
    elif not block.arguments:
        block.arguments = _arguments(update)
    if update.get("status") in ("completed", "failed"):
        block.is_error = update["status"] == "failed"
        block.result = _result_text(update) or block.result or ""
    elif update.get("content") or update.get("rawOutput") is not None:
        block.result = _result_text(update) or block.result


__all__ = ["HistoryError", "import_sessions", "list_sessions", "parse"]
