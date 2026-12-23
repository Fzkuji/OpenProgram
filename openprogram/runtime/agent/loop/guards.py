"""Loop bounds and control signals: the iteration cap, steer/safe-point markers and the repeated-text guard."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from openprogram.host.errors import OpenProgramError
from openprogram.models.providers.types import AssistantMessage


# Chat turns follow Codex / DeepSeek: loop until the model returns
# text, the user cancels, or a caller-set ``max_iterations`` is hit.
# Codex compacts context instead of capping tool rounds; DeepSeek's
# ReactLoopAgent has no maxSteps and uses repeat-tool reminders.
# Identical failed tools are already skipped after two repeats.
# runtime.exec still defaults to 20.
MAX_INNER_ITERATIONS = None


@dataclass
class _SteeredResponse:
    message: AssistantMessage


class _SafePointStop(BaseException):
    """The durable owner paused before an external operation started."""


# Repetition recovery is deliberately narrow.  It applies only to a
# tool-enabled response and only after the provider has emitted one exact,
# sufficiently large text suffix repeatedly.  There is no total output or
# wall-clock quota here: healthy long responses take the normal path, while
# an exact repeated segment is treated as a failed response.
_REPETITION_MIN_PERIOD_CHARS = 32
_REPETITION_MAX_PERIOD_CHARS = 1024
_REPETITION_MIN_TOTAL_BYTES = 2048
_REPETITION_MIN_COUNT = 8
_REPETITION_TAIL_CHARS = 16 * 1024
_REPETITION_CHECK_BYTES = 128


class RepetitiveOutputError(OpenProgramError, RuntimeError):
    """The current provider response repeated one text segment without progress."""

    code = "repetitive_output"

    def __init__(self) -> None:
        super().__init__(self.code)
        # Agent-loop recovery handles this error in the same logical session.
        # If the shared allowance is exhausted, Runtime.exec must not create a
        # second session and replay already completed tool effects.
        self.retryable = False
        self.transport_exhausted = False


class _RepeatedTextGuard:
    """Detect one exact, long suffix period repeated consecutively.

    The provider may split one repeated sentence at arbitrary token/delta
    boundaries.  Keep a bounded tail and inspect the suffix as a repeated
    period instead of comparing individual deltas.  The detector has no
    aggregate output limit: it only retains the tail needed for this check.
    """

    def __init__(
        self,
        *,
        min_period_chars: int = _REPETITION_MIN_PERIOD_CHARS,
        max_period_chars: int = _REPETITION_MAX_PERIOD_CHARS,
        min_total_bytes: int = _REPETITION_MIN_TOTAL_BYTES,
        min_count: int = _REPETITION_MIN_COUNT,
        tail_chars: int = _REPETITION_TAIL_CHARS,
        check_bytes: int = _REPETITION_CHECK_BYTES,
    ) -> None:
        self._min_period_chars = min_period_chars
        self._max_period_chars = max_period_chars
        self._min_total_bytes = min_total_bytes
        self._min_count = min_count
        self._tail_chars = tail_chars
        self._check_bytes = check_bytes
        self._tail = ""
        self._pending_check_bytes = 0

    def observe(self, delta: Any) -> bool:
        if not isinstance(delta, str) or not delta:
            return False
        self._tail += delta
        if len(self._tail) > self._tail_chars:
            self._tail = self._tail[-self._tail_chars :]
        self._pending_check_bytes += len(delta.encode("utf-8"))
        if self._pending_check_bytes < self._check_bytes:
            return False
        self._pending_check_bytes = 0
        return self._is_repeated_suffix()

    def reset(self) -> None:
        self._tail = ""
        self._pending_check_bytes = 0

    def _is_repeated_suffix(self) -> bool:
        """Whether the tail ends in one period repeated often enough.

        A period of ``p`` characters puts a copy of the last ``min_period``
        characters ``p`` before them, so only those distances are candidates.
        Text that does not repeat has none and costs one string search.
        """
        tail = self._tail
        n = len(tail)
        shortest = self._min_period_chars
        longest = min(self._max_period_chars, n // self._min_count)
        if longest < shortest:
            return False
        end = tail[-shortest:]
        first = max(0, n - shortest - longest)
        at = tail.rfind(end, first, n - shortest)
        while at >= 0:
            period_chars = n - shortest - at
            unit = tail[-period_chars:]
            count = max(self._min_count, -(-self._min_total_bytes // len(unit.encode("utf-8"))))
            if count * period_chars <= n and tail.endswith(unit * count):
                return True
            at = tail.rfind(end, first, at + shortest - 1)
        return False


def iteration_cap_for(max_iterations: int | None) -> int | None:
    """Return a caller cap, or ``None`` for an unbounded chat turn."""
    if max_iterations is None:
        return None
    return max(1, int(max_iterations))
