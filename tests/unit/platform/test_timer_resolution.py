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
