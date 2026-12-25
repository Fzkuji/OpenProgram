"""One thing another app has that can be brought over."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from openprogram.state.secrets.removal import remove_secrets
from openprogram.state.store.session.external_import.model import (
    AGENT_LABELS, ANTIGRAVITY, CLAUDE_CODE, CODEX, CURSOR, HERMES,
)

CLAUDE_DESKTOP = "claude-desktop"
#: What the folders of projects hold for whichever agent works there.
PROJECTS = "projects"
APPS = {CLAUDE_CODE: AGENT_LABELS[CLAUDE_CODE], CLAUDE_DESKTOP: "Claude Desktop",
        **{app: AGENT_LABELS[app] for app in (CODEX, CURSOR, ANTIGRAVITY, HERMES)}, PROJECTS: "Projects"}

MCP, SKILL, COMMAND, PLUGIN, HOOK = "mcp", "skill", "command", "plugin", "hook"
INSTRUCTIONS, RULE_FILE, MEMORY, SETTING = "instructions", "rule_file", "memory", "setting"
KINDS = (MCP, SKILL, COMMAND, PLUGIN, HOOK, INSTRUCTIONS, RULE_FILE, MEMORY, SETTING)

#: Not here yet; here already; its name is taken here by something else;
#: brought over before and changed there since.
NEW, PRESENT, TAKEN, UPDATE = "new", "present", "taken", "update"

#: Stands for a secret that is not copied.
SECRET_PLACEHOLDER = "[secret removed]"

_NAMED_SECRET = re.compile(
    r"(?i)\b([A-Za-z0-9_-]*(?:api[_-]?key|secret(?:[_-]?key)?|password|passwd|pwd|access[_-]?token|auth[_-]?token))\b"
    r"[\"']?\s*[:=]\s*[\"']?\[secret removed\]")


@dataclass
class Found:
    app: str
    kind: str
    #: Names the item within its app and kind; the same on every scan.
    key: str
    name: str
    #: The file or folder it is read from.
    source: str
    detail: str = ""
    #: What is copied. Never shown.
    payload: Any = field(default=None, repr=False)
    #: The names of the secrets in it, never a value.
    secrets: list[str] = field(default_factory=list)
    #: Variables it needs that have no value on this computer.
    missing: list[str] = field(default_factory=list)
    #: What the person should know, as ``{"code": …}`` and its values.
    notes: list[dict[str, Any]] = field(default_factory=list)
    #: Whether it is ticked before the person chooses.
    suggested: bool = True
    state: str = NEW
    #: The name it gets here.
    target: str = ""
    #: What is called differently here, as ``{"from": …, "to": …}``: the copy
    #: itself, or for a plugin the commands, skills and Agents in it.
    renamed: list[dict[str, str]] = field(default_factory=list)
    #: The app whose copy of the same thing is listed before this one.
    same_as: str = ""
    #: The folder of the project it is for; "" for every project.
    folder: str = ""

    @property
    def id(self) -> str:
        return f"{self.app}/{self.kind}/{self.key}"

    def shown(self) -> dict[str, Any]:
        return {
            "id": self.id, "app": self.app, "app_label": APPS[self.app], "kind": self.kind,
            "name": self.name, "source": self.source, "detail": self.detail,
            "secrets": self.secrets, "missing": self.missing, "notes": self.notes,
            "state": self.state, "target": self.target, "renamed": self.renamed, "same_as": self.same_as, "folder": self.folder,
            "suggested": self.suggested and self.state in (NEW, UPDATE) and not self.same_as,
        }


class NotImported(ValueError):
    """Why an item was not copied, with ``zh`` in Chinese. ``code`` and ``values`` let a client word it itself."""

    def __init__(self, code: str, text: str, zh: str, **values: str) -> None:
        super().__init__(text)
        self.code = code
        self.zh = zh
        self.values = values


class PartlyImported(NotImported):
    """Something of the item was copied before the rest failed; ``undo`` takes that back."""

    def __init__(self, undo: dict[str, Any], code: str, text: str, zh: str, **values: str) -> None:
        super().__init__(code, text, zh, **values)
        self.undo = undo


def without_secrets(text: str) -> tuple[str, list[str]]:
    """``text`` with credentials replaced, and what each is called there."""
    cleaned = remove_secrets(text, SECRET_PLACEHOLDER)
    added = cleaned.count(SECRET_PLACEHOLDER) - text.count(SECRET_PLACEHOLDER)
    if added <= 0:
        return text, []
    names = list(dict.fromkeys(_NAMED_SECRET.findall(cleaned)))
    return cleaned, names or [f"{added} ×"]
