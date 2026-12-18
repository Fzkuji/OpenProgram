"""The Worker asks Windows, and only Windows, for a one-millisecond timer."""
from __future__ import annotations

from openprogram.host._platform import timer_resolution


class _Winmm:
    def __init__(self, result: int = 0) -> None:
        self.asked: list[int] = []
        self._result = result

    def timeBeginPeriod(self, period: int) -> int:  # noqa: N802 - the Windows name
        self.asked.append(period)
        return self._result


def test_windows_is_asked_for_a_one_millisecond_timer():
    winmm = _Winmm()
    assert timer_resolution.use_fine_timer("win32", winmm) is True
    assert winmm.asked == [1]


def test_a_refusal_leaves_the_worker_on_the_coarse_timer():
    assert timer_resolution.use_fine_timer("win32", _Winmm(result=97)) is False

    class Broken:
        def timeBeginPeriod(self, _period: int) -> int:  # noqa: N802
            raise OSError("no multimedia timer")

    assert timer_resolution.use_fine_timer("win32", Broken()) is False


def test_other_systems_are_left_alone():
    winmm = _Winmm()
    assert timer_resolution.use_fine_timer("darwin", winmm) is False
    assert timer_resolution.use_fine_timer("linux", winmm) is False
    assert winmm.asked == []


def test_windows_gets_the_shortest_interpreter_wait_it_can_make():
    """A wait under a millisecond is a wait of zero on Windows: threads would spin for the interpreter."""
    from openprogram.operations.worker.runner import thread_switch_interval

    assert thread_switch_interval("win32") == 0.001
    assert thread_switch_interval("darwin") == thread_switch_interval("linux") == 0.0005
    assert int(thread_switch_interval("win32") * 1_000_000) // 1000 >= 1
