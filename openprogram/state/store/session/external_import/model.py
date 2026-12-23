"""The source-neutral shape every external transcript parses into.

A parser reads one Claude Code or Codex transcript file and returns an
:class:`ExternalSession`: the conversation as user turns, each holding
the assistant's reply as ordered blocks (text / thinking / tool). The
writer turns that into the same DAG a native turn produces, so nothing
downstream needs to know where a conversation came from.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

CLAUDE_CODE = "claude-code"
CODEX = "codex"
DEEPSEEK_HARNESS = "deepseek-harness"
#: Google's Antigravity: the desktop app and its ``agy`` command keep conversations alike.
ANTIGRAVITY = "antigravity"
#: Cursor: the editor's agent chats and ``cursor-agent``'s.
CURSOR = "cursor"
#: Nous Research's Hermes Agent.
HERMES = "hermes"
#: The agents ``openprogram sessions import`` reads; DeepSeek Harness
#: conversations come in only by the app sync (``app_sync``).
AGENTS = (CLAUDE_CODE, CODEX)

AGENT_LABELS = {CLAUDE_CODE: "Claude Code", CODEX: "Codex", DEEPSEEK_HARNESS: "DeepSeek Harness",
                ANTIGRAVITY: "Antigravity", CURSOR: "Cursor", HERMES: "Hermes"}


@dataclass
class Activity:
    """What a conversation being answered in its app is doing now: ``thinking`` (the model
    is working), ``tool`` (``tool`` names the one running), or ``waiting`` (waiting on
    background commands/timers listed in ``tasks``), since when its turn began."""
    state: str
    tool: Optional[str] = None
    since: Optional[float] = None
    tasks: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            **({"tool": self.tool} if self.tool else {}),
            **({"since": self.since} if self.since else {}),
            **({"tasks": list(self.tasks)} if self.tasks else {}),
        }


@dataclass
class ToolBlock:
    call_id: str
    name: str
    arguments: Any
    result: Optional[str] = None
    is_error: bool = False
    timestamp: Optional[float] = None


def text_fingerprint(timestamp: Optional[float], text: str) -> str:
    """What a turn sent at ``timestamp`` with ``text`` is known by."""
    key = f"{timestamp or 0:.3f}\0{text}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


@dataclass
class Turn:
    """One user message and everything the agent did in answer to it."""
    user_text: str
    timestamp: Optional[float] = None
    # Ordered reply: {"type": "text"|"thinking", "text": str} dicts and
    # ToolBlock instances, in emission order.
    blocks: list[Any] = field(default_factory=list)
    model: str = ""
    ended_at: Optional[float] = None
    # The user line was a slash command (``/review …``), not prose.
    command: bool = False
    # Fingerprint of the turn as read, kept when its text is redacted so
    # the turn's identity does not depend on what redaction removed.
    source_fingerprint: Optional[str] = None
    # The agent's own id of the turn this message belongs to (Codex's
    # ``turn_id``), when the transcript records one.
    turn_id: Optional[str] = None
    # The pictures the message carried, in order: (base64 bytes, mime type, the
    # placeholder the text holds for it: ``[image]``, Codex's ``[Image #1]``; None
    # for one that follows the picture before it). No bytes: the transcript lacks them.
    images: list[tuple[str, str, Optional[str]]] = field(default_factory=list)
    #: An earlier turn of a session read as it grows, kept only by what tells it apart
    #: (its fingerprint, ids and times): its reply and pictures were let go once a later
    #: turn began. Only a whole reading writes it (``claude_code.LiveTranscripts``).
    stub: bool = False
    #: Its secrets were removed (``sanitize.remove_secrets``). Only such a turn's text may
    #: leave the process that read it (``reading``).
    redacted: bool = False
    #: The digest of a stub's reply, taken before it was let go, where that is known.
    source_digest: Optional[str] = None

    def let_go(self) -> None:
        """Become a stub: what the reply and the pictures held is no longer kept."""
        if self.stub:
            return
        self.source_fingerprint = self.fingerprint()
        # Taken after secrets were removed; of a turn that was not cleaned it is not known.
        self.source_digest = self.digest() if self.redacted else None
        if self.blocks:
            self.blocks = [{"type": "stub"}]
        self.images, self.stub = [], True

    def reply_text(self) -> str:
        parts = [b["text"].strip() for b in self.blocks
                 if isinstance(b, dict) and b.get("type") == "text"]
        return "\n\n".join(p for p in parts if p)

    def tools(self) -> list[ToolBlock]:
        return [b for b in self.blocks if isinstance(b, ToolBlock)]

    def digest(self) -> str:
        """Changes whenever the reply grows: more text, a call, a result."""
        if self.source_digest is not None:
            return self.source_digest
        h = hashlib.sha256()
        for b in self.blocks:
            if isinstance(b, ToolBlock):
                result_sig = "" if b.result is None else f"1\0{b.result}"
                h.update(f"tool\0{b.call_id}\0{b.is_error}\0{result_sig}".encode("utf-8", "replace"))
            else:
                h.update(f"{b.get('type')}\0{b.get('text')}".encode("utf-8"))
        return h.hexdigest()[:16]

    def fingerprint(self) -> str:
        """Stable identity of this turn, for detecting a grown source."""
        if self.source_fingerprint:
            return self.source_fingerprint
        return text_fingerprint(self.timestamp, self.user_text)


@dataclass
class ExternalSession:
    agent: str
    source_id: str
    path: Path
    cwd: Optional[str] = None
    title: str = ""
    turns: list[Turn] = field(default_factory=list)
    model: str = ""
    #: The provider the agent ran ``model`` on, where the agent names one.
    model_provider: str = ""
    #: Turns were taken back in the app (Codex's ``thread_rolled_back``), so it may hold none.
    rolled_back: bool = False
    #: Later turns follow: this is the conversation up to where it was cut (``reading``).
    more: bool = False

    @property
    def started_at(self) -> Optional[float]:
        return next((t.timestamp for t in self.turns if t.timestamp), None)

    @property
    def updated_at(self) -> Optional[float]:
        for t in reversed(self.turns):
            if t.ended_at or t.timestamp:
                return t.ended_at or t.timestamp
        return None


@dataclass
class Candidate:
    """A transcript found on disk, summarised without a full parse."""
    agent: str
    source_id: str
    path: Path
    cwd: Optional[str]
    title: str
    updated_at: float
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "source_id": self.source_id,
            "path": str(self.path),
            "cwd": self.cwd,
            "title": self.title,
            "updated_at": self.updated_at,
            "size": self.size,
        }
