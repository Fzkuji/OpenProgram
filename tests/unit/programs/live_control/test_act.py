"""Several steps of one ``act`` call on the screen, without the model in between."""
from __future__ import annotations

import asyncio
import io

import pytest

from openprogram.programs.applications.live_control import pointing
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.ocr import TextBox

Image = pytest.importorskip("PIL.Image")


def _picture(*boxes: tuple[int, int, int, int]) -> bytes:
    image = Image.new("L", (640, 400), 30)
    for box in boxes:
        image.paste(230, box)
    out = io.BytesIO()
    image.save(out, "JPEG")
    return out.getvalue()


class _Screen:
    """The session with a screen that ``shows`` one picture, and changes it after the steps named in ``after``."""

    def __init__(self) -> None:
        self.rt = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=LiveExecutor(mode="background"),
                                      on_event=lambda kind, data: self.events.append((kind, data)))
        self.events: list[tuple[str, dict]] = []
        self.sent: list[str] = []
        self.after: dict[str, object] = {}
        self.shows = _picture()
        self.views = 0
        self.rt.executor.execute = self.execute
        self.rt.executor.bind_direct_keys = lambda _cmd: True
        self.rt._look = self.look
        self.rt._picture = self.picture
        self.rt._fresh_view = self.fresh
        self.rt._last_screen = self.look()

    def look(self):
        return self.rt.ring.push(jpeg=self.shows, width=640, height=400)

    async def picture(self):
        return self.look()

    async def fresh(self, *_args, **_kw):
        self.views += 1
        self.rt._last_screen = self.look()
        return True

    async def execute(self, cmd, _frame):
        self.sent.append(cmd.raw)
        change = self.after.get(cmd.raw)
        if callable(change):
            change()
        elif change is not None:
            self.shows = change
        return ExecResult(ok=cmd.raw != "press f5", error="refused" if cmd.raw == "press f5" else None, via="test")

    def act(self, *lines: str) -> dict:
        return asyncio.run(self.rt._handle_tool("act", {"lines": list(lines)}))


def test_known_steps_run_in_one_call_with_one_new_picture():
    screen = _Screen()
    screen.after = {"click 100 100": _picture((80, 80, 120, 120))}  # the button shows that it was clicked
    out = screen.act("click 100 100", 'type "secret"', "press return", "click 400 300", "click 100 100")
    assert out["ok"] and out["ran"] == 5 and out["view_sent"] and screen.views == 1
    assert screen.sent == ["click 100 100", 'type "secret"', "press return", "click 400 300", "click 100 100"]
    assert "secret" not in str(screen.events)


def test_the_first_line_that_fails_stops_the_rest_and_shows_the_screen():
    screen = _Screen()
    out = screen.act("press a", "press f5", "press b")
    assert not out["ok"] and (out["ran"], out["line"], out["error"]) == (1, 2, "refused") and out["view_sent"]
    assert screen.sent == ["press a", "press f5"]
    screen.sent.clear()
    out = screen.act("press a", "press the button")
    assert not out["ok"] and (out["ran"], out["line"]) == (0, 2) and screen.sent == []


def test_a_target_that_changed_meanwhile_is_not_clicked():
    screen = _Screen()
    screen.after = {"click 100 100": _picture((380, 280, 420, 320))}  # something opened over the next target
    out = screen.act("click 100 100", "click 400 300", "press return")
    assert not out["ok"] and (out["ran"], out["line"]) == (1, 2) and "View changed" in out["error"]
    assert screen.sent == ["click 100 100"]


def test_the_user_speaking_ends_the_batch():
    screen = _Screen()
    screen.after = {"press a": lambda: screen.rt._windows.interrupt()}
    out = screen.act("press a", "press b")
    assert not out["ok"] and "interrupted" in out["error"] and screen.sent == ["press a"]


def test_a_label_that_appears_after_an_earlier_line_is_found_in_a_new_picture(monkeypatch):
    screen, menu = _Screen(), _picture((200, 200, 300, 230))
    screen.after = {"click 100 100 right": menu}
    monkeypatch.setattr(pointing, "_read", lambda frame: [TextBox("Rename", 200, 200, 100, 30)] if frame.jpeg == menu else [])
    out = screen.act("click 100 100 right", 'click "Rename"', 'type "x"')
    assert out["ok"] and out["ran"] == 3, out
    assert screen.sent[1] == 'click "Rename"'


def test_a_label_is_looked_up_in_a_new_picture_after_a_wait(monkeypatch):
    screen, loaded = _Screen(), _picture((200, 200, 300, 230))
    monkeypatch.setattr(screen.rt.executor, "execute", screen.execute)
    monkeypatch.setattr(pointing, "_read", lambda frame: [TextBox("Done", 200, 200, 100, 30)] if frame.jpeg == loaded else [])
    screen.after = {"wait 10": loaded}
    out = screen.act("wait 10", 'click "Done"')
    assert out["ok"] and screen.sent == ["wait 10", 'click "Done"'], out


def test_keys_do_not_go_to_the_old_window_once_a_step_has_opened_another():
    screen, looked = _Screen(), []
    executor = screen.rt.executor

    async def settled():  # the picture is what finds the new window
        looked.append(True)

    screen.rt._settled = settled
    executor.bind_direct_keys = lambda _cmd: not looked
    executor.bind_visible_keys = lambda *_: False
    out = screen.act("press cmd+n", 'type "hello"')
    assert not out["ok"] and out["ran"] == 1 and screen.sent == ["press cmd+n"]
