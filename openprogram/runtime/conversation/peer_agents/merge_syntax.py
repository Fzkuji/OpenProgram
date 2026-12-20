"""Peer-branch syntax of the ``/merge`` command: ``[*]<sid>[:<head_id>] ... [-- | :] [message]``.

The chat-input parser (interfaces/server/chat_input.py) and the slash-command
runtime (runtime/conversation/turn_runtime/slash_actions.py) both read it here.
"""
from __future__ import annotations

import re

_PEER_SPEC_RE = re.compile(r"^\*?[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?$")
_PEER_TWO_SEG_TAIL_RE = re.compile(
    r"^(?P<peer>\*?[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+):(?P<tail>.+)$",
    re.S,
)
_PEER_ONE_SEG_TAIL_RE = re.compile(
    r"^(?P<peer>\*?[A-Za-z0-9_.-]+):(?P<tail>.+)$",
    re.S,
)


def parse_merge_args(rest: str) -> tuple[list[str], str]:
    """Scan ``[*]<sid>[:<head_id>]`` peer tokens and optional merge message.

    Supports:
      - ``/merge *sid_a:head_a sid_b:head_b: message`` (trailing ``:`` on last peer)
      - ``/merge sid_a:head_a sid_b:head_b : message`` (standalone ``:`` separator)
      - ``/merge sid_a:head_a sid_b:head_b -- message`` (explicit ``--`` separator)
      - ``/merge sid_a:head_a sid_b:head_b`` (no message)
    """
    rest = (rest or "").strip()
    if not rest:
        return [], ""
    sub_sessions: list[str] = []
    message = ""
    for match in re.finditer(r"\S+", rest):
        tok = match.group(0)
        if tok in ("--", ":"):
            message = rest[match.end():].strip()
            break
        if tok.startswith(":"):
            message = (tok[1:] + rest[match.end():]).strip()
            break
        if tok.endswith(":") and _PEER_SPEC_RE.fullmatch(tok[:-1]):
            sub_sessions.append(tok[:-1])
            message = rest[match.end():].strip()
            break
        if _PEER_SPEC_RE.fullmatch(tok):
            sub_sessions.append(tok)
            continue
        m_two = _PEER_TWO_SEG_TAIL_RE.fullmatch(tok)
        if m_two is not None:
            sub_sessions.append(m_two.group("peer"))
            message = (m_two.group("tail") + rest[match.end():]).strip()
            break
        m_one = _PEER_ONE_SEG_TAIL_RE.fullmatch(tok)
        if m_one is not None:
            sub_sessions.append(m_one.group("peer"))
            message = (m_one.group("tail") + rest[match.end():]).strip()
            break
        message = rest[match.start():].strip()
        break
    return sub_sessions, message
