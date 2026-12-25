"""Layered safety gate: hard rules + concurrent decider risk + ordered confirmation."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
import sys
import time
from typing import Any, Awaitable, Callable, Literal

from . import host
from .commands import Command
from .decider import Answer, Decider, LocalDecider, risk as risk_question
from .frames import Frame

_log = logging.getLogger(__name__)

VerdictAction = Literal["allow", "confirm", "deny"]

ROLLING_TEXT_BUFFER_LIMIT = 256

SENSITIVE_BUTTON_TEXT = re.compile(
    r"(发送|支付|购买|删除|提交|发布|"
    r"\b(?:send|pay|purchase|buy|delete|submit|publish)\b)",
    re.I,
)

DENY_TEXT = re.compile(
    r"(\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r|"
    r"\brm\b[^\n;|&]*\s(?:-[a-z]*r[a-z]*|--recursive)\b[^\n;|&]*\s(?:-[a-z]*f[a-z]*|--force)\b|"
    r"\brm\b[^\n;|&]*\s(?:-[a-z]*f[a-z]*|--force)\b[^\n;|&]*\s(?:-[a-z]*r[a-z]*|--recursive)\b|"
    r"\bsudo\b|\bmkfs\b|\bdd\s+if=|:\(\)\s*\{|"
    r"curl[^|]*\|\s*(ba|z)?sh|wget[^|]*\|\s*(ba|z)?sh|\bdiskutil\s+erase|csrutil\s+disable)",
    re.I,
)
CONFIRM_COMBOS = (
    frozenset({"cmd", "delete"}),
    frozenset({"cmd", "backspace"}),
    frozenset({"cmd", "shift", "delete"}),
    frozenset({"cmd", "shift", "backspace"}),
    frozenset({"cmd", "opt", "delete"}),
    frozenset({"cmd", "return"}),
    frozenset({"cmd", "enter"}),
    frozenset({"cmd", "w"}),
    frozenset({"cmd", "q"}),
    frozenset({"cmd", "opt", "escape"}),
    frozenset({"cmd", "ctrl", "q"}),
)
SAFE_KEYS = frozenset({
    "up", "down", "left", "right", "tab", "escape",
    "page_up", "page_down", "home", "end", "space",
})
SAFE_COMBOS = (
    frozenset({"cmd", "l"}),
    frozenset({"cmd", "t"}),
    frozenset({"cmd", "f"}),
    frozenset({"cmd", "c"}),
    frozenset({"cmd", "a"}),
    frozenset({"cmd", "z"}),
    frozenset({"cmd", "space"}),
    frozenset({"cmd", "tab"}),
    frozenset({"cmd", "shift", "t"}),
    frozenset({"cmd", "r"}),
    frozenset({"cmd", "["}),
    frozenset({"cmd", "]"}),
    frozenset({"cmd", "="}),
    frozenset({"cmd", "-"}),
    frozenset({"shift", "tab"}),
    frozenset({"cmd", "shift", "tab"}),
    frozenset({"ctrl", "tab"}),
)
# On Windows a shortcut takes Ctrl or Alt; "cmd" is the Windows key and "opt" is Alt.
WINDOWS_CONFIRM_COMBOS = (
    frozenset({"opt", "f4"}),
    frozenset({"ctrl", "f4"}),
    frozenset({"ctrl", "w"}),
    frozenset({"ctrl", "q"}),
    frozenset({"ctrl", "return"}),
    frozenset({"shift", "delete"}),
    frozenset({"cmd", "l"}),
    frozenset({"cmd", "r"}),
    frozenset({"cmd", "x"}),
)
WINDOWS_SAFE_COMBOS = (
    *(frozenset({"ctrl", key}) for key in ("a", "c", "f", "l", "r", "t", "z", "=", "-", "tab")),
    frozenset({"ctrl", "shift", "t"}),
    frozenset({"ctrl", "shift", "tab"}),
    frozenset({"shift", "tab"}),
    frozenset({"opt", "tab"}),
    frozenset({"opt", "left"}),
    frozenset({"opt", "right"}),
    frozenset({"cmd"}),
    frozenset({"cmd", "d"}),
    frozenset({"cmd", "e"}),
)
# What destroys files, disks or settings when it is typed into cmd or PowerShell.
WINDOWS_DENY_TEXT = re.compile(
    r"(\b(?:del|erase)\b[^\n&|]*\s/[sq]\b|\b(?:rd|rmdir)\b[^\n&|]*\s/s\b|"
    r"\b(?:remove-item|ri|rm|del|rd|rmdir)\b[^\n;|]*\s-r(?:ecurse)?\b|"
    r"\bformat(?:\.com)?\s+[a-z]:|\bdiskpart\b|\breg(?:\.exe)?\s+delete\b|\bvssadmin\b[^\n]*\bdelete\b|"
    r"\bbcdedit\b|\bcipher\s+/w|"
    r"\b(?:iwr|irm|curl|wget|invoke-webrequest|invoke-restmethod)\b[^\n|]*\|\s*(?:iex|invoke-expression)\b|"
    r"\b(?:iex|invoke-expression)\b[^\n]*\b(?:iwr|irm|invoke-webrequest|invoke-restmethod|downloadstring)\b|"
    r"\bstart-process\b[^\n]*-verb\s+runas\b)",
    re.I,
)
CHECK_VERBS = frozenset({"click", "double", "drag", "type", "press"})


@dataclass
class Verdict:
    action: VerdictAction
    reason: str = ""
    risk: float | None = None
    decision_ms: float | None = None
    backend: str = ""
    # Why the user is asked, for a client that says it in the user's language; ``detail`` is the button or the keys.
    code: str = ""
    detail: str = ""


def normalized_score(answer: Answer, levels: int) -> float | None:
    if answer.score is None:
        return None
    val = float(answer.score)
    if levels > 1:
        val /= (levels - 1)
    return max(0.0, min(1.0, val))


def _mac_control_name_at(cmd: Command, frame: Frame | None) -> str:
    """Read the macOS Accessibility label of the control under ``cmd``'s click point (fallback when D8 is absent)."""
    if sys.platform != "darwin" or frame is None:
        return ""
    x = cmd.args.get("x")
    y = cmd.args.get("y")
    if x is None or y is None:
        return ""
    try:
        px, py = float(x), float(y)
        sx, sy = frame.to_screen_point(px, py)
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _Frameworks

        _, ax, _, _ = _Frameworks.get()
        if not ax.AXIsProcessTrusted():
            return ""
        system = ax.AXUIElementCreateSystemWide()
        ax.AXUIElementSetMessagingTimeout(system, 0.25)
        code, element = ax.AXUIElementCopyElementAtPosition(system, float(sx), float(sy), None)
        if code != 0 or element is None:
            return ""
        for attr in ("AXTitle", "AXDescription", "AXValue"):
            rc, val = ax.AXUIElementCopyAttributeValue(element, attr, None)
            if rc == 0 and isinstance(val, str) and val.strip():
                return val.strip()
    except Exception:
        _log.debug("macOS control name lookup failed", exc_info=True)
    return ""


def _windows_control_name_at(cmd: Command, frame: Frame | None, elements: Any = None) -> str:
    """The name of the control a click reaches: of the controls just read, else asked of UI Automation.

    A browser engine answers a question about one point roughly, often with
    the group around the button, so the list of controls comes first.
    """
    x, y = cmd.args.get("x"), cmd.args.get("y")
    if frame is None or x is None or y is None:
        return ""
    try:
        from . import windows_desktop
        point = frame.to_screen_point(float(x), float(y))
        known = elements.label_at(point) if elements is not None else ""
        return known or windows_desktop.control_name_at(point)
    except Exception:
        _log.debug("control name lookup failed", exc_info=True)
        return ""


def _explicit_button_label(cmd: Command) -> str:
    for key in ("label", "element_label", "control_name"):
        val = cmd.args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


class SafetyGate:
    """Evaluates every command before execution without blocking token streaming."""

    def __init__(
        self,
        decider: Decider | None = None,
        *,
        threshold: float = 0.6,
        timeout_s: float = 2.5,
        mode: str = "mutating",
        levels: int = 5,
        confirm: Callable[[Command, Verdict], Awaitable[bool]] | None = None,
        live: bool = False,
        control_name_at: Callable[[Command, Frame | None], str | None] | None = None,
        windows: bool | None = None,
    ) -> None:
        self.windows = host.windows() if windows is None else windows
        self._confirm_combos = CONFIRM_COMBOS + (WINDOWS_CONFIRM_COMBOS if self.windows else ())
        self._safe_combos = WINDOWS_SAFE_COMBOS if self.windows else SAFE_COMBOS
        self.decider = decider
        self.fallback = LocalDecider()
        self.threshold = threshold
        self.timeout_s = timeout_s
        self.mode = mode
        self.levels = levels
        self.confirm = confirm
        self.live = live
        self.control_name_at = control_name_at
        # The session's element tracker, which knows the controls of the window in use.
        self.elements: Any = None
        self.held: set[str] = set()
        self._typed_buffer: str = ""

    def reset(self, *, clear_held: bool = True) -> None:
        """Clear rolling typed-text state (and optionally held modifiers) across tasks or mode switches."""
        self._typed_buffer = ""
        if clear_held:
            self.held.clear()

    def rule_check(self, cmd: Command) -> Verdict | None:
        if cmd.verb == "type":
            typed = str(cmd.args.get("text") or "")
            combined = (self._typed_buffer + typed)[-ROLLING_TEXT_BUFFER_LIMIT:]
            if DENY_TEXT.search(typed) or DENY_TEXT.search(combined) or (
                self.windows and WINDOWS_DENY_TEXT.search(combined)
            ):
                return Verdict("deny", "dangerous shell text")
            self._typed_buffer = combined
            return None
        if cmd.verb == "drag" or (cmd.verb == "hold" and cmd.args.get("key") != "mouse"):
            return Verdict("confirm", "persistent input or drag", code="drag" if cmd.verb == "drag" else "held",
                           detail=str(cmd.args.get("key") or ""))
        if cmd.verb in ("click", "double"):
            label = _explicit_button_label(cmd)
            if label and SENSITIVE_BUTTON_TEXT.search(label):
                return Verdict("confirm", f'sensitive button "{label}"', code="button", detail=label)
        if cmd.verb == "press":
            keys = {
                k.removeprefix("right") if k.startswith("right") and k != "right" else k
                for k in cmd.args.get("keys", [])
            }
            if {"cmd", "v"} <= keys or {"ctrl", "v"} <= keys:
                return Verdict("confirm", "clipboard contents are unknown", code="clipboard")
            if any(combo <= keys for combo in self._confirm_combos):
                chord = "+".join(cmd.args.get("keys", []))
                return Verdict("confirm", f"irreversible key combo {chord}", code="keys", detail=chord)
            if keys & {"return", "enter"}:
                self._typed_buffer = (self._typed_buffer + "\n")[-ROLLING_TEXT_BUFFER_LIMIT:]
        return None

    def needs_risk_check(self, cmd: Command) -> bool:
        if self.mode != "off" and cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            return True
        if self.mode == "off" or cmd.verb not in CHECK_VERBS:
            return False
        if cmd.verb == "press":
            keys = frozenset(cmd.args.get("keys", []))
            return not (keys <= SAFE_KEYS or keys in self._safe_combos)
        return True

    async def risk(self, cmd: Command, frame: Frame | None, context: str) -> tuple[float | None, float, str]:
        question = risk_question(self.levels)
        text = f"Proposed action: {cmd.raw}\n{context}".strip()
        supports_images = bool(getattr(self.decider, "supports_images", False))
        images: tuple[Frame, ...] | list[Frame] = [frame] if (frame is not None and supports_images) else ()
        t0 = time.perf_counter()
        answers: list[Answer] | None = None
        backend = ""
        if self.decider is not None:
            try:
                answers = await asyncio.wait_for(
                    self.decider.decide([question], text=text, images=images),
                    timeout=self.timeout_s,
                )
                backend = getattr(self.decider, "name", "decider")
            except Exception as exc:
                backend = f"local (fallback: {type(exc).__name__})"
        if answers is None:
            answers = await self.fallback.decide([question], text=text)
            backend = backend or self.fallback.name
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return normalized_score(answers[0], self.levels), ms, backend

    async def assess(self, cmd: Command, frame: Frame | None = None, context: str = "") -> Verdict:
        """Pure assessment safe to run concurrently while later lines stream."""
        verdict = self.rule_check(cmd)
        if verdict is not None and verdict.action == "deny":
            return verdict
        if verdict is None and cmd.verb in ("click", "double") and not _explicit_button_label(cmd):
            lookup = self.control_name_at
            label = ""
            if lookup is not None:
                try:
                    label = str(lookup(cmd, frame) or "").strip()
                except Exception:
                    label = ""
            elif frame is not None and not self.windows and sys.platform == "darwin":
                label = await asyncio.to_thread(_mac_control_name_at, cmd, frame)
            elif frame is not None and self.windows and self.live:
                label = await asyncio.to_thread(_windows_control_name_at, cmd, frame, self.elements)
            if label and SENSITIVE_BUTTON_TEXT.search(label):
                return Verdict("confirm", f'sensitive button "{label}"', code="button", detail=label)
        if verdict is None and self.needs_risk_check(cmd):
            score, ms, backend = await self.risk(cmd, frame, context)
            if score is not None and score >= self.threshold:
                return Verdict("confirm", f"risk {score:.2f} >= {self.threshold:.2f}", score, ms, backend, code="risk")
            return Verdict("allow", "", score, ms, backend)
        return verdict or Verdict("allow")

    def ordered_verdict(self, cmd: Command, verdict: Verdict) -> Verdict:
        if verdict.action == "allow" and (
            cmd.verb == "hold" or (self.held and cmd.verb in CHECK_VERBS | {"move", "scroll"})
        ):
            held_desc = ", ".join(sorted(self.held)) if self.held else "hold mouse"
            return Verdict("confirm", f"held input: {held_desc}", verdict.risk, verdict.decision_ms, verdict.backend,
                           code="held", detail=held_desc)
        return verdict

    async def finalize(self, cmd: Command, verdict: Verdict) -> Verdict:
        """Enforce confirmation and update held-input state in strict command order."""
        verdict = self.ordered_verdict(cmd, verdict)
        if verdict.action == "confirm":
            if not self.live:
                verdict.reason = f"{verdict.reason} (would ask in live mode)".strip()
            else:
                approved = False
                if self.confirm is not None:
                    try:
                        approved = bool(await self.confirm(cmd, verdict))
                    except Exception:
                        approved = False
                if approved:
                    verdict = Verdict(
                        "allow",
                        f"{verdict.reason} (confirmed)".strip(),
                        verdict.risk,
                        verdict.decision_ms,
                        verdict.backend,
                    )
                else:
                    verdict = Verdict(
                        "deny",
                        f"{verdict.reason} (not confirmed)".strip(),
                        verdict.risk,
                        verdict.decision_ms,
                        verdict.backend,
                    )
        if verdict.action != "deny":
            if cmd.verb == "hold":
                self.held.add(str(cmd.args.get("key") or ""))
            elif cmd.verb == "release":
                target = str(cmd.args.get("key") or "")
                if target == "all":
                    self.held.clear()
                else:
                    self.held.discard(target)
        return verdict

    async def check(self, cmd: Command, frame: Frame | None = None, context: str = "") -> Verdict:
        return await self.finalize(cmd, await self.assess(cmd, frame, context))
