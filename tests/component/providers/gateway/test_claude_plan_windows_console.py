"""The Claude plan's interactive mode in a Windows pseudo console.

``claude`` is a fake full-screen program: it reads keys and bracketed pastes
from its console as Claude Code does, draws a prompt between two rules, and
writes the session's transcript. It is installed as a batch file npm did not
write, in a folder with a blank in its name. The real Claude Code, its files
and its sign-in are never used."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.models.gateway.claude_plan import plan as claude_plan, tui

from .test_agent_claude_code_env import home  # noqa: F401 - fixture

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the Windows pseudo console")

FAKE = r'''
import ctypes, json, os, subprocess, sys, time, uuid
from ctypes import wintypes

args = sys.argv[1:]
def note(value):
    with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(value) + "\n")

if args[:1] == ["-p"]:
    note({"print": args, "pid": os.getpid()})
    for line in sys.stdin:
        said = {"id": "msg_p", "content": [{"type": "text", "text": "answered by -p"}]}
        print(json.dumps({"type": "assistant", "message": said}), flush=True)
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False}), flush=True)
    sys.exit(0)

mode = os.environ.get("FAKE_CLAUDE_MODE", "")
if mode == "ends":
    note({"interactive": args, "pid": os.getpid()})
    print("this console is refused", flush=True)
    sys.exit(3)

# what it starts outlives the process that started it
started = ("import subprocess, sys; none = subprocess.DEVNULL; print(subprocess.Popen([sys.executable, '-c', "
           "'import time; time.sleep(120)'], stdin=none, stdout=none, stderr=none).pid)")
orphan = int(subprocess.run([sys.executable, "-c", started], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL).stdout)

kernel32, user32 = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
kernel32.GetStdHandle.restype = wintypes.HANDLE
kernel32.GetConsoleWindow.restype = wintypes.HWND
user32.IsWindowVisible.argtypes = [wintypes.HWND]
keys, screen = kernel32.GetStdHandle(-10), kernel32.GetStdHandle(-11)
raw = kernel32.SetConsoleMode(wintypes.HANDLE(keys), 0x200)            # ENABLE_VIRTUAL_TERMINAL_INPUT, no line, no echo
kernel32.SetConsoleMode(wintypes.HANDLE(screen), 0x7)
kernel32.SetConsoleOutputCP(65001)
size = os.get_terminal_size(sys.stdout.fileno())
note({"interactive": args, "pid": os.getpid(), "orphan": orphan, "raw": raw, "size": list(size),
      "visible": bool(user32.IsWindowVisible(kernel32.GetConsoleWindow())), "env": dict(os.environ)})

def draw(text):
    left, count = text, wintypes.DWORD()
    kernel32.WriteConsoleW(wintypes.HANDLE(screen), left, len(left.encode("utf-16-le")) // 2, ctypes.byref(count), None)

server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["openprogram"]
helper = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
for number, method in enumerate(("initialize", "tools/list")):
    helper.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": {}}) + "\n")
    helper.stdin.flush()
    helper.stdout.readline()

sid = args[args.index("--session-id") + 1]
folder = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-work")
os.makedirs(folder, exist_ok=True)
def row(value):
    with open(os.path.join(folder, sid + ".jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({**value, "sessionId": sid, "uuid": str(uuid.uuid4())}, separators=(",", ":")) + "\n")

trusting, chosen = True, 0
prompt, taken, turn = [], [], 0
def show():
    time.sleep(float(os.environ.get("FAKE_CLAUDE_DRAWS_FOR", "0")))
    if trusting:
        draw("\x1b[2J\x1b[H Do you trust this folder?\r\n\r\n"
             + "\r\n".join((" ❯ " if chosen == i else "   ") + words
                           for i, words in enumerate(("No, exit", "Yes, I trust this folder"))))
        return
    text = "".join(prompt)
    text = " ".join(text.split("\n")) if len(text) < 60 else \
        "[Pasted text #%d +%d lines]" % (turn + 1, text.count("\n")) + text[-40:].split("\n")[-1]
    draw("\x1b[2J\x1b[H" + "─" * 60 + "\r\n❯ " + text + "\r\n" + "─" * 60)

def enter():
    global turn
    turn += 1
    words = "".join(prompt)
    blocks = [{"type": "text", "text": words}] + [{"type": "image", "source": {}} for _ in taken]
    row({"type": "user", "message": {"role": "user", "content": blocks}})
    if taken:
        row({"type": "user", "isMeta": True, "message": {"role": "user", "content": [
            {"type": "text", "text": "[Image: source: %s]" % path} for path in taken]}})
    note({"told": words, "images": [os.path.exists(path) for path in taken]})
    row({"type": "assistant", "message": {"id": "msg_%d" % turn, "role": "assistant", "model": "claude-sonnet-5-5",
                                          "content": [{"type": "text", "text": "turn %d ✓" % turn}],
                                          "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}}})
    row({"type": "system", "subtype": "turn_duration"})
    prompt.clear()
    taken.clear()

show()
unread, box, count = "", ctypes.create_unicode_buffer(8192), wintypes.DWORD()
while kernel32.ReadConsoleW(wintypes.HANDLE(keys), box, 8000, ctypes.byref(count), None):
    unread += box[:count.value]
    while unread:
        if unread.startswith("\x1b[200~"):
            end = unread.find("\x1b[201~")
            if end < 0:
                break
            pasted, unread = unread[6:end], unread[end + 6:]
            if pasted.endswith(".png") and os.path.isfile(pasted):
                taken.append(pasted)
                prompt.append("[Image #%d]" % len(taken))
            else:
                prompt.append(pasted)
        elif unread.startswith("\x1b[B"):
            chosen, unread = min(chosen + 1, 1), unread[3:]
        elif unread.startswith("\x1b") and len(unread) < 6 and "\x1b[200~".startswith(unread):
            break
        else:
            key, unread = unread[0], unread[1:]
            if key == "\r" and trusting:
                if not chosen:
                    sys.exit(0)
                trusting = False
            elif key == "\r":
                if mode == "ends on Enter":
                    sys.exit(9)
                if mode != "takes no Enter":
                    enter()
    show()
'''

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(16)).decode()


@pytest.fixture
def claude(tmp_path, monkeypatch, home):  # noqa: F811 - fixture
    """The fake's log; the fake is what the plan finds as the user's Claude Code."""
    import openprogram.runtime  # noqa: F401 - hands the gateway how a Claude Code is started
    folder = tmp_path / "of a user"
    folder.mkdir()
    (folder / "fake.py").write_text(FAKE, encoding="utf-8")
    script = folder / "claude.cmd"
    script.write_text(f'@echo off\r\n"{sys.executable}" "%~dp0fake.py" %*\r\n', encoding="utf-8")
    log = tmp_path / "claude.log"
    config = home / ".claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.setattr(claude_plan, "binary", lambda: str(script))
    monkeypatch.setattr(claude_plan, "_callback_url", lambda token: "http://127.0.0.1:9/" + token)
    monkeypatch.setattr(claude_plan, "_not_up", {}, raising=False)
    try:
        yield log
    finally:
        claude_plan.end_all()


def _lines(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def _ask(*turns: list) -> list[str]:
    """One conversation's turns asked one after another: what each was answered."""
    from openprogram.models.providers.types import Context, EventTextDelta, SimpleStreamOptions, UserMessage

    async def go() -> list[str]:
        plan, model = claude_plan.Provider(), claude_plan.plan_model("claude-sonnet-5-5")
        messages, said = [], []
        for at, content in enumerate(turns):
            messages.append(UserMessage(content=content, timestamp=at))
            events = [e async for e in plan.stream_simple(model, Context(messages=list(messages)),
                                                         SimpleStreamOptions())]
            said.append("".join(e.delta for e in events if isinstance(e, EventTextDelta)))
            messages.append(events[-1].message)
        return said

    return asyncio.run(go())


def _gone(pids: list[int]) -> bool:
    from openprogram.host._platform.processes import process_alive
    until = time.monotonic() + 10
    while time.monotonic() < until:
        if not any(process_alive(pid) for pid in pids):
            return True
        time.sleep(0.1)
    return False


def test_a_conversation_runs_in_the_interactive_mode_and_ends_with_its_processes(claude) -> None:
    from openprogram.models.providers.types import ImageContent, TextContent
    first = "first 你好 100%PATH% & \"quoted\"\n\tsecond line\nC:\\new\\table.txt"
    long = "\n".join(f"line {n} " + "x" * 90 for n in range(400))
    said = _ask(first, long, [TextContent(text="look"), ImageContent(data=PNG, mime_type="image/png")])
    assert said == ["turn 1 ✓", "turn 2 ✓", "turn 3 ✓"]
    lines = _lines(claude)
    [start] = [line for line in lines if "interactive" in line]
    assert not any("print" in line for line in lines)
    assert start["raw"] and start["size"] == [tui.COLS, tui.ROWS] and not start["visible"]
    assert "-p" not in start["interactive"] and "--output-format" not in start["interactive"]
    told = [line for line in lines if "told" in line]
    assert first in told[0]["told"] and long in told[1]["told"]
    assert told[2]["images"] == [True]
    claude_plan.end_all()
    assert _gone([start["pid"], start["orphan"]])


def test_a_mode_that_does_not_come_up_is_claude_p_and_says_why(claude, monkeypatch, caplog) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ends")
    with caplog.at_level(logging.WARNING, logger=claude_plan.__name__):
        assert _ask("hi") == ["answered by -p"]
    why = "Claude Code ended before it showed its prompt (exit 3): this console is refused"
    assert why in caplog.text and "claude -p" in caplog.text
    assert why in claude_plan.print_why("claude_code", [])
    # the next conversation doesn't wait for it again
    assert _ask("hello") == ["answered by -p"]
    assert sum("interactive" in line for line in _lines(claude)) == 1


@pytest.mark.parametrize("mode, why", [
    ("ends on Enter", "Claude Code ended (exit 9)"),
    ("takes no Enter", "Claude Code did not take the message"),
])
def test_a_first_turn_the_mode_does_not_take_is_claude_p_and_says_why(claude, monkeypatch, caplog, mode, why) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    with caplog.at_level(logging.WARNING, logger=claude_plan.__name__):
        assert _ask("hi") == ["answered by -p"]
    assert why in caplog.text and why in claude_plan.print_why("claude_code", [])
    assert _ask("hello") == ["answered by -p"]
    assert sum("interactive" in line for line in _lines(claude)) == 1


def test_a_later_turn_the_mode_does_not_take_is_claude_p_that_once(claude, monkeypatch) -> None:
    # Claude Code ends between two turns
    ask, asked = claude_plan.Run.tell, []

    def tell(run, content) -> None:
        asked.append(run)
        if len(asked) == 2:
            [start] = [line for line in _lines(claude) if "interactive" in line]
            os.kill(start["pid"], 9)
            assert _gone([start["pid"]])
        ask(run, content)
    monkeypatch.setattr(claude_plan.Run, "tell", tell)
    assert _ask("hi", "there") == ["turn 1 ✓", "answered by -p"]
    assert claude_plan.print_why("claude_code", []) == ""


@pytest.mark.parametrize("line, draws_for", [("line {} " + "x" * 62, "0"), ("行 {} " + "字" * 60, "0"),
                                             ("line {} " + "x" * 62, "0.05")], ids=["ascii", "cjk", "slow"])
def test_a_message_of_300_kb_is_pasted_whole(claude, monkeypatch, line, draws_for) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_DRAWS_FOR", draws_for)
    lines, size = [], 0
    while size < 310_000:
        lines.append(line.format(len(lines)))
        size += len(lines[-1].encode("utf-8")) + 1
    long = "\n".join(lines)
    assert _ask(long) == ["turn 1 ✓"]
    [told] = [line for line in _lines(claude) if "told" in line]
    assert long in told["told"]


def _helper(argv: list[str], folder: Path) -> tuple[int, str]:
    with subprocess.Popen([sys.executable, claude_plan.TUI_HELPER, *argv], stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=folder,
                          env={**os.environ, "PYTHONUTF8": "0", "TEMP": str(folder), "TMP": str(folder)},
                          creationflags=subprocess.CREATE_NO_WINDOW) as helper:
        return helper.wait(60), helper.stderr.read().decode("utf-8")


def test_a_console_that_cannot_be_made_is_told_with_its_reason(tmp_path) -> None:
    code, said = _helper([str(tmp_path / "gone" / "claude.exe")], tmp_path)
    assert code == 1 and "claude-tui: Claude Code's interactive mode could not start (" in said
    assert "Traceback" not in said


def test_a_program_that_ends_early_leaves_the_helpers_own_end_clean(tmp_path) -> None:
    # the bridge's end of stdin is still open
    code, said = _helper([sys.executable, "-c", "print('no prompt ✓'); raise SystemExit(4)"], tmp_path)
    assert code == 1 and said.strip().splitlines()[-1].startswith(f"claude-tui: {tui.ENDED_EARLY} (exit 4): ")
    assert "no prompt ✓" in said


def test_the_row_offers_how_plan_runs_go(home) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.models.gateway.claude_plan import pseudo_terminal
    assert pseudo_terminal() and claude_plan.print_why("claude_code", []) == ""
    fields = {f.key: f for f in cc.agent().fields}
    assert [o[0] for o in fields["runs"].options()] == ["print"]
    assert "twice" not in fields["login"].options()[0][2]


def test_the_tap_is_named_as_bun_reads_it(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "a user"
    folder.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    monkeypatch.delenv("BUN_OPTIONS", raising=False)
    try:
        tap = tui.Tap(object())
    except OSError:
        pytest.skip("this volume keeps no short names")
    try:
        flag, name = tap.env["BUN_OPTIONS"].split(" ")
        assert flag == "--preload" and "\\" not in name and tui.TAP_PREFIX in name
        assert os.path.samefile(name, os.path.join(tap.dir, "tap.js"))
    finally:
        tap.drop()


def test_the_warm_up_starts_a_batch_file_as_it_is_installed(claude, tmp_path) -> None:
    from openprogram.models.gateway.claude_plan import warm
    assert warm.warm_args()[-3:-1] == ["--settings", warm.SETTINGS]
    code, out, err = warm._run([*warm.warm_args(), "100%PATH%", "a & b"], None, "hi", True)
    assert code == 0, err
    [ran] = [line for line in _lines(claude) if "print" in line]
    assert ran["print"] == [*warm.warm_args(), "100%PATH%", "a & b"]
