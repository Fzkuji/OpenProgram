"""Which programs Live Control may operate: the rules of ``computer_use``, and the user's answers.

The first step in a program asks "Let Live Control operate Notepad?". What
the answer is written under is what a ``computer_use`` call on the same
program is checked against (``computer_use(window notepad)``), so a rule
made in one place holds in the other: a deny rule refuses without a
question, an allow rule, ``computer_use.allow_any_app`` and the conversation
being in Bypass permissions answer it, an ask rule asks in every session.
"Always allow" adds an allow rule to the permission rules, where Settings
lists it and removes it again. "Allow" holds until the session ends.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
from typing import Literal

_log = logging.getLogger(__name__)

TOOL = "computer_use"
Decision = Literal["allow", "ask", "deny"]


@dataclass(frozen=True)
class Program:
    """A running program a step is about to operate."""

    pid: int
    name: str          # what the user knows it as ("Notepad")
    query: str         # how computer_use names it: its process id
    names: tuple[str, ...] = ()

    @property
    def call(self) -> dict[str, str]:
        """A ``computer_use`` call on this program, which permission rules are matched against."""
        return {"type": "window", "app": self.query, "action": "click"}


class ProgramApprovals:
    """The programs one session may operate, by the rules and the mode of the conversation it was started in."""

    def __init__(self, conversation: str = "") -> None:
        self._conversation = conversation
        self._lock = threading.Lock()
        self._allowed: set[str] = set()
        self._declined: set[str] = set()

    @staticmethod
    def _key(program: Program) -> str:
        return program.name.strip().lower() or program.query

    def decide(self, program: Program) -> Decision:
        """What to do before a step in ``program``. Reads the configuration, so not for the event loop."""
        from openprogram.runtime.permissions.policy import match_rule
        from openprogram.runtime.permissions.rule import load_merged_rules
        verdict = match_rule(load_merged_rules(self._conversation), TOOL, program.call)[0]
        if verdict == "deny":
            return "deny"
        with self._lock:
            if self._key(program) in self._allowed:
                return "allow"
            if self._key(program) in self._declined:
                return "deny"
        if verdict == "ask":
            return "ask"
        from openprogram.runtime.permissions.state import permission_state
        if verdict == "allow" or permission_state(self._conversation)["mode"] == "bypass":
            return "allow"
        from openprogram.programs.tools.computer_use.computer_use.providers.window.provider import any_app_waived
        return "allow" if any_app_waived(program.name, *program.names) else "ask"

    def allowed(self, program: Program) -> bool:
        return self.decide(program) == "allow"

    def answer(self, program: Program, allowed: bool) -> None:
        with self._lock:
            (self._allowed if allowed else self._declined).add(self._key(program))

    def adopt(self, other: ProgramApprovals) -> None:
        """Keep what the user answered in the session this one takes the place of."""
        with other._lock:
            allowed = set(other._allowed)
        with self._lock:
            self._allowed |= allowed

    def forget_declined(self) -> None:
        """A new instruction may ask again about a program the user declined before."""
        with self._lock:
            self._declined.clear()

    @staticmethod
    def rule(program: Program) -> str:
        """The allow rule "Always allow" writes, or "" when the program's name cannot be written as one."""
        from openprogram.runtime.permissions.rule import exact_rule_for_call, rule_to_string
        value = exact_rule_for_call(TOOL, program.call)
        return rule_to_string(value) if value is not None else ""

    def always_allow(self, program: Program) -> bool:
        """Allow a program in this and every later session; False when only this session keeps the answer."""
        self.answer(program, True)
        try:
            from openprogram.state.user import config as user_config
            rule = self.rule(program)
            if not rule:
                return False
            cfg = user_config.read_config()
            allow = cfg.setdefault("tools", {}).setdefault("permission_rules", {}).setdefault("allow", [])
            if rule not in allow:
                allow.append(rule)
                user_config.write_config(cfg)
            return True
        except Exception:
            _log.warning("the permission rule for %s could not be saved", program.name, exc_info=True)
            return False


__all__ = ["Decision", "Program", "ProgramApprovals", "TOOL"]
