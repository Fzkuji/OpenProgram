"""Which programs Live Control may not operate: the permission rules of ``computer_use``.

It never asks. The user speaks to it, and a question that has to be clicked
would take their hands to what they gave away. What a rule denies stays
denied, in every permission mode, and so does what a rule wants asked: the
model says so aloud. A rule is matched as for a ``computer_use`` call on the
same program (``computer_use(window notepad)``), so one rule holds in both.
"""
from __future__ import annotations

from dataclasses import dataclass

TOOL = "computer_use"


@dataclass(frozen=True)
class Program:
    """A running program a step is about to operate."""

    pid: int
    name: str          # what the user knows it as ("Notepad")
    query: str         # how computer_use names it: its process id
    names: tuple[str, ...] = ()

    @property
    def aliases(self) -> frozenset[str]:
        return frozenset(s.strip().casefold() for s in (self.name, self.query, *self.names) if s)

    @property
    def call(self) -> dict[str, str]:
        """A ``computer_use`` call on this program, which permission rules are matched against."""
        return {"type": "window", "app": self.query, "action": "click"}


class ProgramRules:
    """The programs a session may operate, by the rules of the conversation it was started in."""

    def __init__(self, conversation: str = "") -> None:
        self._conversation = conversation

    def allowed(self, program: Program) -> bool:
        """Reads the configuration, so not for the event loop."""
        from openprogram.runtime.permissions.policy import match_rule
        from openprogram.runtime.permissions.rule import load_merged_rules
        return match_rule(load_merged_rules(self._conversation), TOOL, program.call)[0] not in ("deny", "ask")


__all__ = ["Program", "ProgramRules", "TOOL"]
