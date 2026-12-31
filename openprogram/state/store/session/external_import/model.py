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


#: Its conversations are not brought in.
GEMINI_CLI = "gemini-cli"
#: The agent whose sessions each engine here runs its turns in.
PROVIDER_TO_AGENT = {
    "codex-harness": CODEX, "antigravity-harness": ANTIGRAVITY, "claude-code-harness": CLAUDE_CODE,
    "deepseek-harness": DEEPSEEK_HARNESS, "cursor-harness": CURSOR, "hermes-harness": HERMES,
    "gemini-cli-harness": GEMINI_CLI,
}


def agent_of(provider: str) -> str:
    """The agent of an engine's provider: an ACP agent goes by its harness id (``opencode-harness`` → ``opencode``)."""
    return PROVIDER_TO_AGENT.get(provider) or provider.removesuffix("-harness")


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
    # Fingerprint of the message as an earlier rule read it, where what it
    # shows is something else (``claude_code._Fold``).
    source_fingerprint: Optional[str] = None
    # The agent's own id of the turn this message belongs to (Codex's
    # ``turn_id``), when the transcript records one.
    turn_id: Optional[str] = None
    # The pictures the message carried, in order: (base64 bytes, mime type, the
    # placeholder the text holds for it: ``[image]``, Codex's ``[Image #1]``; None
    # for one that follows the picture before it). No bytes: the transcript lacks them.
    images: list[tuple[str, str, Optional[str]]] = field(default_factory=list)
    #: The agent's own id of the message, the same for as long as the message is that one: a turn
    #: whose id is here already is that turn, whatever its text and its reply say now.
    message_id: Optional[str] = None
    #: How it is written here (``shown.Shown``), as far as that was asked for.
    shown: Any = field(default=None, repr=False, compare=False)
    #: What tells it as read from any other (``shown.mark_of``), once it was asked for.
    mark: Optional[bytes] = field(default=None, repr=False, compare=False)

    def reply_text(self) -> str:
        parts = [b["text"].strip() for b in self.blocks
                 if isinstance(b, dict) and b.get("type") == "text"]
        return "\n\n".join(p for p in parts if p)

    def tools(self) -> list[ToolBlock]:
        return [b for b in self.blocks if isinstance(b, ToolBlock)]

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
    #: True when ``title`` was synthesized from the first user message rather than an explicit app title.
    title_is_fallback: bool = False
    turns: list[Turn] = field(default_factory=list)
    model: str = ""
    #: The provider the agent ran ``model`` on, where the agent names one.
    model_provider: str = ""
    #: The thinking/reasoning effort the agent used, where recorded (e.g. "high", "xhigh").
    thinking_effort: str = ""
    #: Turns were taken back in the app (Codex's ``thread_rolled_back``), so it may hold none.
    rolled_back: bool = False
    #: This file is a paginated continuation segment (e.g. Codex ``history_mode="paginated"`` with
    #: non-null ``history_base``), so a fresh file whose turns follow the prior segment is NOT a rewind.
    continuation: bool = False
    #: Later turns follow: this is the conversation up to where it was cut (``reading``).
    more: bool = False
    #: How many turns come before ``turns``: they were let go, or were not asked for.
    first: int = 0
    #: What tells the turns before each of ``turns`` from any others (``shown.before``), as far
    #: as it was asked for. The first is of those before ``turns``.
    chain: list[bytes] = field(default_factory=list, repr=False)

    @property
    def started_at(self) -> Optional[float]:
        return next((t.timestamp for t in self.turns if t.timestamp), None)

    @property
    def updated_at(self) -> Optional[float]:
        for t in reversed(self.turns):
            if t.ended_at or t.timestamp:
                return t.ended_at or t.timestamp
        return None


def is_control(turn: Turn) -> bool:
    """A built-in command (/clear, /model …) with nothing after it is a control action, not a turn."""
    return turn.command and not turn.blocks


def changed(session: ExternalSession, turn: Turn) -> None:
    """An earlier turn says something else than when it was last asked for. One that was let go is
    not among ``turns``: the session has to be read again (``first`` below zero says so)."""
    turn.mark = None
    at = next((at for at, held in enumerate(session.turns) if held is turn), None)
    if at is None:
        session.first = -1
    else:
        del session.chain[at + 1:]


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
