"""What ``openprogram --print`` shows on a terminal, read off a small screen."""
from __future__ import annotations

import io
import re

import pytest

from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands.conversations import targets
from openprogram.interfaces.cli.print_mode import print_progress
from openprogram.interfaces.cli.print_mode.print_progress import Progress
from openprogram.interfaces.cli.print_mode.print_turn import PrintRun


class Screen(io.StringIO):
    """Both streams of a terminal: carriage return and erase-line work."""

    encoding = "utf-8"

    def isatty(self):
        return True

    def lines(self) -> list[str]:
        rows, at = [""], 0
        for part in re.findall(r"\x1b\[[0-9;?]*[A-Za-z]|\r|\n|[^\x1b\r\n]+", self.getvalue()):
            if part == "\n":
                rows.append("")
                at = 0
            elif part == "\r":
                at = 0
            elif part == "\x1b[K":
                rows[-1] = rows[-1][:at]
            elif not part.startswith("\x1b"):
                rows[-1] = rows[-1][:at] + part + rows[-1][at + len(part):]
                at += len(part)
        return [row.rstrip() for row in rows]


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(terminal, "TICK", 60)
    monkeypatch.setattr(targets, "short_id", lambda _sid: "7c1e")
    monkeypatch.setattr(Progress, "_spent", lambda _self: 18_400)
    monkeypatch.setenv("COLUMNS", "84")


    made = []
    yield made
    for shown in made:
        shown.live.close()


@pytest.fixture
def progress(quiet):
    def make(**options):
        screen = Screen()
        quiet.append(Progress(PrintRun("local_7c1e", model="claude/opus", **options), err=screen, out=screen, animate=True))
        return quiet[-1], screen
    return make


def call(shown, tool, args, call_id="1", **result):
    shown.event({"type": "tool_use", "tool": tool, "input": args, "tool_call_id": call_id})
    shown.event({"type": "tool_result", "tool": tool, "tool_call_id": call_id, "result": "", **result})


def test_steps_stay_the_answer_streams_and_one_line_closes(progress):
    shown, screen = progress()
    shown.start(project="Weather")
    assert screen.lines()[-1] == "◐ Starting   0s   Weather · opus"
    for index in range(3):
        call(shown, "Read", {"file_path": f"src/{index}.py"}, str(index))
    call(shown, "edit", {"file_path": "src/Chart.tsx", "old_string": "a\nb", "new_string": "a\nc\nd"})
    shown.event({"type": "tool_use", "tool": "todo_write", "input": {"todos": [{"status": "completed"}, {"status": "in_progress"}]}})
    shown.event({"type": "tool_use", "tool": "bash", "input": '{"command": "npm test"}', "tool_call_id": "b"})
    assert screen.lines()[-1] == "◐ Running npm test   0s   step 2 of 2"
    shown.event({"type": "tool_result", "tool": "bash", "tool_call_id": "b", "result": "ok"})
    for part in ("It ", "works."):
        shown.event({"type": "text", "text": part})
    assert shown.reply("It works.")
    shown.run.ended = "completed"
    shown.finish()
    assert screen.lines() == [
        "✓ Read 3 files                             0s",
        "✓ Edited src/Chart.tsx                     +2  −1  0s",
        "✓ Ran npm test                             0s",
        "", "It works.", "",
        "✓ Done in 0s · 1 file edited · 18.4k tokens · conversation 7c1e", ""]


def test_a_refused_call_says_so_once_and_how_to_allow_it(progress):
    shown, screen = progress()
    call(shown, "bash", {"command": "npm install d3"}, is_error=True,
         result="[blocked by mode] x did not run. This non-interactive run cannot ask the user for permission, so …")
    shown.denials([{"type": "permission_denied", "data": {"tool": "bash", "tool_call_id": "1"}}])
    assert screen.lines()[:3] == [
        "! Not allowed: npm install d3", "  Nobody can answer a question here, so it was refused.",
        "  → add --permission-mode auto to allow it"]
    assert "".join(screen.lines()).count("Not allowed") == 1


def test_a_credential_switch_a_failure_and_a_stop(progress):
    shown, screen = progress(execution_id="e")
    shown.event({"type": "retry", "reason": "credential", "credential": {"to": "Work", "from": "Home", "cause": "quota"}})
    shown.failed("[error] Claude refused the key\nmore", kind="auth")
    assert screen.lines() == ["· Switched to Work: Home used up its quota", "✕ Failed after 0s: Claude refused the key",
                              "  → openprogram providers login claude", ""]
    shown, screen = progress(execution_id="e")
    call(shown, "write", {"file_path": "a.py"})
    shown.stopping()
    assert screen.lines()[-1].startswith("◐ Stopping")
    shown.stopped()
    assert screen.lines()[-3:] == ["✕ Stopped after 0s. 1 file was already changed: a.py",
                                   '  Go on: openprogram -p "go on" --resume 7c1e', ""]


def test_an_answer_that_did_not_stream_whole_is_still_printed(progress):
    shown, screen = progress()
    assert not shown.reply("whole")  # nothing streamed: the caller prints it
    shown, screen = progress()
    shown.event({"type": "text", "text": "The first"})
    assert shown.reply("The first half and the rest.")
    assert screen.lines()[-2:] == ["The first half and the rest.", ""]
    shown, _ = progress()
    shown.event({"type": "text", "text": "dropped attempt"})
    assert not shown.reply("another answer")


def test_nobody_watching_gets_no_progress(monkeypatch):
    run = PrintRun("s")
    screen, pipe = Screen(), io.StringIO()
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr("sys.stdout", pipe)
    monkeypatch.setattr("sys.stderr", screen)
    assert not print_progress.for_run(run).streams  # the answer goes into a file: whole, at the end
    monkeypatch.setenv("TERM", "dumb")
    assert print_progress.for_run(run) is None
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("CI", "1")
    assert print_progress.for_run(run) is None
    monkeypatch.delenv("CI")
    terminal.set_screen_reader(True)
    assert print_progress.for_run(run) is None
    terminal.set_screen_reader(False)
    monkeypatch.setattr("sys.stderr", pipe)
    assert print_progress.for_run(run) is None
    monkeypatch.setattr("sys.stderr", screen)
    monkeypatch.setattr("sys.stdout", screen)
    run.output_format = "stream-json"
    assert print_progress.for_run(run) is None


def test_a_running_mcp_call_says_how_far_it_is(progress):
    shown, screen = progress()
    shown.event({"type": "tool_use", "tool": "tracker__sync", "input": {}, "tool_call_id": "m"})
    shown.event({"type": "tool_progress", "tool": "tracker__sync", "tool_call_id": "m",
                 "text": "45/100 · Reading issues", "progress": 45, "total": 100})
    assert screen.lines()[-1].endswith("45/100 · Reading issues")
    shown.event({"type": "tool_result", "tool": "tracker__sync", "tool_call_id": "m", "result": "ok"})
    before = screen.lines()
    shown.event({"type": "tool_progress", "tool": "tracker__sync", "tool_call_id": "m", "text": "late"})
    assert screen.lines() == before


def test_a_run_a_usage_limit_ended_says_whether_it_goes_on(monkeypatch):
    from openprogram.interfaces.cli.print_mode import print_turn
    from openprogram.runtime.conversation import limit_continuation as limits

    views = {}
    monkeypatch.setattr(limits, "of_conversation", lambda _sid: views)
    monkeypatch.setattr(print_turn.time, "sleep", lambda _s: None)
    run = print_turn.PrintRun("s1", execution_id="e1", error_reason="rate_limit")
    assert print_turn.limit_line(run) == ""
    views["e1"] = {"state": limits.NOT_CONTINUED, "why": "one_shot", "resets_at": 1_800_000_000.0}
    assert print_turn.limit_line(run).endswith('openprogram -p --resume s1 "continue"')
    views["e1"] = {"state": limits.WAITING, "resets_at": 1_800_000_000.0, "continues_at": 1_800_000_010.0}
    assert print_turn.limit_line(run).startswith("The conversation continues by itself in OpenProgram at 20")
    run.error_reason = "auth"
    assert print_turn.limit_line(run) == ""


def test_a_translation_names_its_document():
    from openprogram.interfaces.cli.print_mode.print_progress import now_text

    assert now_text("translate_document", {"file_path": "report.docx", "language": "German"}) == "Translating report.docx"
