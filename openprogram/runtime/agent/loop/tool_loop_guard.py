"""Stop a turn whose tool rounds keep coming back the same.

A model can loop across rounds: it asks for one tool call, gets one
result, and asks for the same call again. Each round sends the whole
conversation again and changes nothing. Repeated *failures* are already
skipped by the tool executor after two (``failure_policy``); this guard
covers the successful loop: :data:`TOOL_LOOP_REPEATS` rounds in a row
that made the same calls with the same arguments and got the same results.

A round that got a different result (a poll whose answer moved, a file
that changed) is progress and starts the count again, as does anything
the user says mid-turn. A round whose calls are all waits (``sleep``,
``wait_for_ci``, or arguments that are only a duration) is never a loop:
the time it takes is the progress. Text an agent writes about the run
itself (elapsed time, wall time) is left out when results are compared.

After magpie's tool-loop guard (yetone/magpie, MIT).
"""
from __future__ import annotations

from collections import deque
import hashlib
import json
import math
import re
from dataclasses import dataclass

from openprogram.models.providers.types import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ToolCall,
    ToolResultMessage,
)
from openprogram.runtime.agent.loop.failure_policy import repeat_key

TOOL_LOOP_REPEATS = 8
"""Rounds in a row of the same calls and results that end the turn."""

_WAIT_WORDS = frozenset({"sleep", "wait", "delay", "pause", "poll"})
_DURATION_KEYS = frozenset({
    "duration", "duration_ms", "duration_s", "duration_seconds", "ms",
    "milliseconds", "seconds", "secs", "sec", "timeout", "timeout_ms",
    "delay", "delay_ms", "minutes",
})
# What a result says of the run rather than of what it found.
_RUN_NOISE = (
    (re.compile(r"(elapsed )[0-9.]+(\s*s)"), r"\1#\2"),
    (re.compile(r"(?m)^(Wall time:? )[0-9.]+( seconds?)"), r"\1#\2"),
    (re.compile(r'("duration_seconds"\s*:\s*)[0-9.eE+-]+'), r"\1#"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"), "<TS>"),
    (re.compile(r'("(?:timestamp|created_at|updated_at|ts)"\s*:\s*)[0-9.]+'), r"\1#"),
    (re.compile(r"\bpid[=:\s]+\d+\b", re.IGNORECASE), "pid=#"),
    (re.compile(r"\b0x[0-9a-fA-F]{6,16}\b"), "0x#"),
)
_NOTICE_ARGS_CHARS = 120


@dataclass(frozen=True)
class ToolLoop:
    """The round a turn kept repeating, and how many times in a row."""

    calls: tuple[ToolCall, ...]
    rounds: int
    recording: bool = False
    period: int = 1

    def called(self) -> str:
        names = []
        for call in self.calls:
            args = json.dumps(call.arguments, ensure_ascii=False, sort_keys=True, default=str)
            if len(args) > _NOTICE_ARGS_CHARS:
                args = args[:_NOTICE_ARGS_CHARS] + "…"
            names.append(f"{call.name} {args}")
        return "; ".join(names)

    def notice(self) -> str:
        if self.recording:
            return (
                f"Stopped after {self.rounds} repeated recording cycles on one application. "
                "The last recording has ended. Check the intended source and duration "
                "with the user before recording again."
            )
        if self.period > 1:
            return (
                f"Stopped after {self.rounds} repetitions of the same {self.period}-step sequence. "
                "The tool calls, arguments and results repeated without progress."
            )
        return (
            f"Stopped: the agent made the same tool call {self.rounds} times in a row "
            f"and got the same result every time ({self.called()}). The model is "
            "stuck repeating it, so the turn ended here instead of spending more "
            "requests. Tell the agent how to go on and the conversation continues."
        )


class ToolLoopGuard:
    """Counts identical and short-period alternating tool rounds within one agent turn."""

    def __init__(
        self,
        repeats: int = TOOL_LOOP_REPEATS,
        *,
        warn_after: int | None = None,
        error_streak_warn: int = 4,
    ) -> None:
        self._repeats = max(1, int(repeats))
        eff_warn = max(3, self._repeats // 2) if warn_after is None else int(warn_after)
        self._warn_after = max(2, min(max(2, self._repeats - 1), eff_warn))
        self._error_streak_warn = max(2, int(error_streak_warn))
        self._operations: deque[tuple[tuple[str, str], ...]] = deque(maxlen=12)
        self._cycle_warned = False
        self._recording: str | None = None
        self._last_source: str | None = None
        self._clips = 0
        self._history: deque[str] = deque(maxlen=max(24, self._repeats * 3))
        self._pending_warning: str | None = None
        self._repeat_warned_digest: str | None = None
        self._error_streak_tools: tuple[str, ...] = ()
        self._error_streak_count: int = 0
        self._error_streak_warned: bool = False

    def reset(self) -> None:
        self._recording = self._last_source = None
        self._clips = 0
        self._reset_repetition()

    def _reset_repetition(self) -> None:
        self._operations.clear()
        self._cycle_warned = False
        self._history.clear()
        self._pending_warning = None
        self._repeat_warned_digest = None
        self._error_streak_tools = ()
        self._error_streak_count = 0
        self._error_streak_warned = False

    def pop_warning(self) -> str | None:
        """Return and clear any pending self-correction nudge emitted by the last ``observe()``."""
        warn = self._pending_warning
        self._pending_warning = None
        return warn

    def _observe_operations(self, calls: list[ToolCall]) -> None:
        """A repeated sequence with changing inputs is evidence for a check,
        not proof of a loop. Never interrupt a productive batch on shape alone.
        """
        self._operations.append(tuple(sorted(
            (call.name, str(call.arguments.get("action", ""))[:64]
             if isinstance(call.arguments, dict) else "")
            for call in calls
        )))
        if len(self._operations) < 12:
            return
        recent = list(self._operations)
        cycling = len(set(recent)) > 1 and any(
            recent[period:] == recent[:-period] for period in (2, 3, 4)
        )
        if not cycling:
            self._cycle_warned = False
        elif not self._cycle_warned and self._pending_warning is None:
            self._cycle_warned = True
            self._pending_warning = (
                "The same sequence of operations has repeated for 12 rounds. Check progress "
                "against the user's goal. Continue a productive batch, but if only timestamps, "
                "temporary paths or poll responses change, stop and report the blocker. "
                "Use a bounded background task only for monitoring the user has requested."
            )

    def _observe_recording(self, calls: list[ToolCall], results: list[ToolResultMessage]) -> ToolLoop | None:
        """Track the lifetime of a capture, not its volatile paths or transcript."""
        for call in calls:
            if call.name != "computer_use" or not isinstance(call.arguments, dict):
                continue
            action, source = _window_step(call.arguments)
            if action not in ("start_audio_recording", "stop_audio_recording"):
                continue
            if not any(r.tool_call_id == call.id and not r.is_error for r in results):
                continue
            if action == "start_audio_recording":
                self._recording = source
            elif self._recording is not None:
                app, self._recording = self._recording, None
                self._clips = self._clips + 1 if app == self._last_source else 1
                self._last_source = app
                if self._clips == 2:
                    self._pending_warning = (
                        "Two recordings of the same app have finished. Report what you learned. "
                        "Do not keep polling with audio clips or move recording into a background job. "
                        "Ask the user for the source and duration if more capture is needed."
                    )
        if self._recording is None and self._clips >= 4:
            return ToolLoop(calls=(), rounds=self._clips, recording=True)
        return None

    def observe(
        self, message: AssistantMessage, results: list[ToolResultMessage]
    ) -> ToolLoop | None:
        """Inspect complete rounds for exact repetition within the retained history."""
        self._pending_warning = None
        calls = [block for block in message.content if isinstance(block, ToolCall)]
        if stopped := self._observe_recording(calls, results):
            return stopped
        if not calls or not results:
            self._reset_repetition()
            return None
        if all(_is_wait(call) for call in calls) and not any(r.is_error for r in results):
            self._reset_repetition()
            return None
        digest = _round_digest(calls, results)
        self._history.append(digest)
        hist = list(self._history)
        n = len(hist)
        # Period-1 exact repeat (preserves TOOL_LOOP_REPEATS threshold).
        if n >= self._repeats and all(item == digest for item in hist[-self._repeats:]):
            return ToolLoop(calls=tuple(calls), rounds=self._repeats)
        # A cycle can revisit a step (A-B-A-C). Require three complete
        # sequences and compare arguments and results as well as operations.
        for period in range(2, n // 3 + 1):
            cycles = max(3, (self._repeats + period - 1) // period)
            needed = period * cycles
            if n >= needed:
                window = hist[-needed:]
                pattern = window[:period]
                if len(set(pattern)) > 1 and window == pattern * cycles:
                    return ToolLoop(calls=tuple(calls), rounds=cycles, period=period)

        # Mid-streak exact-repeat / period-2 warning before hitting hard stop.
        matched_p2_warn = False
        if self._repeats > 2:
            if n >= self._warn_after and all(item == digest for item in hist[-self._warn_after:]):
                if self._repeat_warned_digest != digest:
                    self._repeat_warned_digest = digest
                    called = ToolLoop(calls=tuple(calls), rounds=self._warn_after).called()
                    self._pending_warning = (
                        f"Loop warning: you have made the exact same tool call(s) {self._warn_after} "
                        f"times in a row with identical results ({called}). Do NOT repeat the same "
                        "call again—change strategy, inspect different context, or explain what is blocking progress."
                    )
            elif n >= 4:
                window = hist[-4:]
                if window[:2] == window[2:] and len(set(window[:2])) == 2:
                    matched_p2_warn = True
                    cycle_key = "p2:" + ":".join(sorted(window[:2]))
                    if self._repeat_warned_digest != cycle_key:
                        self._repeat_warned_digest = cycle_key
                        called = ToolLoop(calls=tuple(calls), rounds=2).called()
                        self._pending_warning = (
                            "Loop warning: you are alternating between the same two tool calls with "
                            f"identical results ({called}). Break out of this cycle and try a different "
                            "approach or report the blocker."
                        )
            if not matched_p2_warn and n >= 2 and hist[-1] != hist[-2]:
                self._repeat_warned_digest = None

        # Consecutive all-error streak on the same tool(s) even when args vary slightly.
        all_errors = bool(results) and all(r.is_error for r in results)
        if all_errors:
            tool_names = tuple(sorted({c.name for c in calls}))
            if tool_names == self._error_streak_tools:
                self._error_streak_count += 1
            else:
                self._error_streak_tools = tool_names
                self._error_streak_count = 1
                self._error_streak_warned = False
            if (
                self._error_streak_count >= self._error_streak_warn
                and not self._error_streak_warned
                and self._pending_warning is None
            ):
                self._error_streak_warned = True
                joined = ", ".join(tool_names)
                self._pending_warning = (
                    f"Repeated failure warning: {joined} failed {self._error_streak_count} rounds in a row. "
                    "Stop retrying blindly—re-read the error details and target file/context carefully, "
                    "or switch to a different approach."
                )
        else:
            self._error_streak_tools = ()
            self._error_streak_count = 0
            self._error_streak_warned = False
        self._observe_operations(calls)
        return None


def _window_step(args: dict) -> tuple[str, str]:
    """Window capture accepts a single action, including a one-step array."""
    steps = args.get("actions")
    if steps and not (isinstance(steps, list) and len(steps) == 1 and isinstance(steps[0], dict)):
        return "", ""
    step = steps[0] if steps else args
    for block in (args, args.get("args"), step.get("args"), step):
        if isinstance(block, dict):
            app = " ".join(str(block.get("app") or "").split()).lower()
            if app:
                return str(step.get("action") or "").strip(), app
    return str(step.get("action") or "").strip(), ""


def _round_digest(calls: list[ToolCall], results: list[ToolResultMessage]) -> str:
    by_call: dict[str, list[str]] = {}
    for result in results:
        by_call.setdefault(result.tool_call_id, []).append(result_digest(result))
    keys = []
    for call in calls:
        got = by_call.pop(call.id, [])
        keys.append(repeat_key(call.name, call.arguments) + "\0" + "\1".join(got))
    for got in by_call.values():  # results of no call in this round
        keys.append("\0\0" + "\1".join(got))
    hasher = hashlib.sha256()
    for key in sorted(keys):
        hasher.update(key.encode("utf-8", "surrogatepass") + b"\xff")
    return hasher.hexdigest()


def result_digest(result: ToolResultMessage) -> str:
    parts = ["error" if result.is_error else "ok"]
    for block in result.content:
        if isinstance(block, TextContent):
            parts.append(_steady(block.text))
        elif isinstance(block, ImageContent):
            parts.append(block.mime_type + hashlib.sha256(block.data.encode()).hexdigest())
        else:
            parts.append(getattr(block, "type", "?") + hashlib.sha256(
                str(getattr(block, "data", "")).encode()).hexdigest())
    return "\0".join(parts)


def _steady(text: str) -> str:
    for pattern, replacement in _RUN_NOISE:
        text = pattern.sub(replacement, text)
    return text


def _name_words(name: str) -> list[str]:
    """``server__waitForCi`` → ``["wait", "for", "ci"]``: the tool's own name, in words."""
    for separator in ("__", ".", "/", ":"):
        name = name.rsplit(separator, 1)[-1]
    return [word.lower() for word in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name)]


def _is_wait(call: ToolCall) -> bool:
    args = call.arguments
    if not isinstance(args, dict):
        return False
    durations = [value for key, value in args.items() if key.lower() in _DURATION_KEYS]
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0
        or (isinstance(value, float) and not math.isfinite(value))
        for value in durations
    ):
        return False
    return (
        any(word in _WAIT_WORDS for word in _name_words(call.name))
        or bool(durations) and len(durations) == len(args)
    )
