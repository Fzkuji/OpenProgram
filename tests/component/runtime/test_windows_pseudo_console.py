"""``InteractivePty`` on Windows: a pseudo console driven with ordinary pipes."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import threading
import time

import pytest

from openprogram.host._platform import terminal

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the Windows pseudo console")

# Reads keys as a full-screen program does, only after its input has had time
# to queue, and says what it read up to the end mark.
READER = r'''
import ctypes, hashlib, sys, time
from ctypes import wintypes
kernel32 = ctypes.WinDLL("kernel32")
kernel32.GetStdHandle.restype = wintypes.HANDLE
keys = wintypes.HANDLE(kernel32.GetStdHandle(-10))
kernel32.SetConsoleMode(keys, 0x200)  # ENABLE_VIRTUAL_TERMINAL_INPUT, no line, no echo
print("ready", flush=True)
time.sleep(1)
text, box, count = "", ctypes.create_unicode_buffer(8192), wintypes.DWORD()
while not text.endswith("~end~"):
    assert kernel32.ReadConsoleW(keys, box, 8000, ctypes.byref(count), None)
    text += box[:count.value]
text = text[:-5]
print("read", len(text), hashlib.sha256(text.encode()).hexdigest(), "done", flush=True)
'''

# A writer of its own, so that a crash in the write ends it and not the tests.
WRITER = r'''
import sys, time
from openprogram.host._platform.terminal import InteractivePty
text = open(sys.argv[2], encoding="utf-8", newline="").read()
pty = InteractivePty([sys.executable, sys.argv[1]])
seen = ""
def until(word):
    global seen
    end = time.monotonic() + 60
    while word not in seen and time.monotonic() < end:
        seen += pty.read_nonblocking(0.5)
until("ready")
for at in range(0, len(text), 700):
    pty.write(text[at:at + 700], raw=True)
pty.write("~end~", raw=True)
until("done")
pty.close()
sys.stdout.buffer.write(seen.encode("utf-8"))
'''


@pytest.mark.parametrize("line", ["x" * 79 + "\n", "字" * 26 + "\n"], ids=["ascii", "cjk"])
def test_text_a_program_is_slow_to_read_arrives_whole(tmp_path, line) -> None:
    text = line * (600_000 // len(line.encode("utf-8")))
    reader, words = tmp_path / "reader.py", tmp_path / "words.txt"
    reader.write_text(READER, encoding="utf-8")
    words.write_text(text, encoding="utf-8", newline="")
    ran = subprocess.run([sys.executable, "-c", WRITER, str(reader), str(words)], capture_output=True, timeout=120,
                         env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
                         creationflags=subprocess.CREATE_NO_WINDOW)
    assert ran.returncode == 0, ran.stderr.decode("utf-8", "replace")
    seen = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|\s", "", ran.stdout.decode("utf-8"))
    assert f"read{len(text)}{hashlib.sha256(text.encode()).hexdigest()}done" in seen


@pytest.mark.parametrize("shipped", [True, False], ids=["pywinpty's host", "Windows' own host"])
def test_a_program_answers_and_nothing_of_it_stays(monkeypatch, shipped) -> None:
    if not shipped:
        monkeypatch.setattr("importlib.util.find_spec", lambda *_args: None)
    assert terminal.interactive_pty_available()
    before = threading.active_count()
    pty = terminal.InteractivePty(
        [sys.executable, "-c", "import os; print('is', os.environ['WORD'], input('?'), flush=True); raise SystemExit(7)"],
        env={**os.environ, "WORD": "a b ✓", "PYTHONUTF8": "1"})
    try:
        pty.write("typed\n")
        seen, end = "", time.monotonic() + 30
        while "is a b ✓ typed" not in seen and time.monotonic() < end:
            seen += pty.read_nonblocking(0.5)
        assert "is a b ✓ typed" in seen
        assert pty.wait(timeout=30) == 7
    finally:
        pty.close()
    assert not pty.alive and threading.active_count() == before


def test_closing_ends_a_program_that_runs(tmp_path) -> None:
    from openprogram.host._platform.processes import process_alive
    pty = terminal.InteractivePty([sys.executable, "-c", "import time; time.sleep(120)"])
    pid = pty._proc.pid
    assert pty.alive and process_alive(pid)
    pty.close()
    assert not pty.alive and not process_alive(pid)


def test_a_missing_program_is_an_error(tmp_path) -> None:
    before = threading.active_count()
    with pytest.raises(OSError):
        terminal.InteractivePty([str(tmp_path / "gone.exe")])
    broken = tmp_path / "broken.exe"
    broken.write_bytes(b"not a program")
    with pytest.raises(OSError):
        terminal.InteractivePty([str(broken)])
    assert threading.active_count() == before


def _until(pty, word: str) -> str:
    seen, end = "", time.monotonic() + 60
    while word not in seen and time.monotonic() < end:
        seen += pty.read_nonblocking(0.5)
    assert word in seen, seen
    return seen


def test_the_folder_and_a_new_size_reach_the_program(tmp_path) -> None:
    pty = terminal.InteractivePty(
        [sys.executable, "-c", "import os\nprint(os.getcwd(), *os.get_terminal_size(), flush=True)\ninput()\n"
                               "print('now', *os.get_terminal_size(), flush=True)"], cols=200, rows=30, cwd=str(tmp_path))
    try:
        assert f"{tmp_path.name} 200 30" in _until(pty, " 30\r")
        pty.resize(90, 20)
        pty.write("\r", raw=True)
        _until(pty, "now 90 20")
        assert pty.wait(timeout=30) == 0
    finally:
        pty.close()


def test_the_question_of_the_consoles_host_is_answered(monkeypatch) -> None:
    """Unanswered, the host pywinpty ships starts the program three seconds later."""
    asked = []
    write = terminal._PseudoConsoleProcess.write
    monkeypatch.setattr(terminal._PseudoConsoleProcess, "write",
                        lambda self, text: (asked.append(text), write(self, text))[1])
    pty = terminal.InteractivePty([sys.executable, "-c", "print('hello')"])
    try:
        assert "\x1b[c" not in _until(pty, "hello")
        assert asked in ([], ["\x1b[?1;2c"])
    finally:
        pty.close()
    match = terminal._HOST_ASKS_TERMINAL.match("\x1b[1t\x1b[c\x1b[?1004h")
    assert match and match[1] == "\x1b[1t"
    assert terminal._HOST_ASKS_TERMINAL.match("text\x1b[c") is None


# Leads a process group of its own, as the Worker does, and so ignores Ctrl-C.
INTERRUPTER = r'''
import subprocess, sys, time
from openprogram.host._platform.terminal import InteractivePty
pty = InteractivePty([sys.executable, "-c", """
import time
try:
    print("ready", flush=True); time.sleep(60)
except KeyboardInterrupt:
    print("interrupted", flush=True)
"""])
seen, sent, end = "", False, time.monotonic() + 40
while "interrupted" not in seen and pty.alive and time.monotonic() < end:
    seen += pty.read_nonblocking(0.5)
    if "ready" in seen and not sent:
        pty.write("\x03", raw=True); sent = True
pty.close()
import ctypes
peb = ctypes.WinDLL("ntdll").RtlGetCurrentPeb; peb.restype = ctypes.c_void_p
size = ctypes.sizeof(ctypes.c_void_p)
flags = ctypes.c_ulong.from_address(ctypes.c_void_p.from_address(peb() + 4 * size).value + 16 + size).value
print("interrupted" in seen, flags & 1)
'''


def test_ctrl_c_interrupts_although_this_process_ignores_it() -> None:
    ran = subprocess.run([sys.executable, "-c", INTERRUPTER], capture_output=True, timeout=120, text=True,
                         env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
                         creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    assert ran.stdout.split() == ["True", "1"], ran.stderr


ORPHAN = ("import subprocess, sys; print(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
          "creationflags=0x8).pid, 'pid', flush=True)")


def test_an_owned_tree_ends_with_a_process_whose_parent_has_ended() -> None:
    from openprogram.host._platform.process_ownership import ProcessTreeOwner
    from openprogram.host._platform.processes import process_alive

    script = f"import subprocess, sys, time; subprocess.run([sys.executable, '-c', {ORPHAN!r}]); time.sleep(120)"
    pty = terminal.InteractivePty([sys.executable, "-c", script], tree=ProcessTreeOwner())
    try:
        pid = int(re.search(r"(\d+) pid", _until(pty, " pid"))[1])
        assert process_alive(pid)
        pty.kill()
        end = time.monotonic() + 10
        while process_alive(pid) and time.monotonic() < end:
            time.sleep(0.05)
        assert not process_alive(pid)
    finally:
        pty.close()


def test_a_terminal_process_gives_all_its_output_and_its_exit_code() -> None:
    from openprogram.host._platform.process_ownership import ProcessTreeOwner
    from openprogram.host._platform.terminal_process import TerminalProcess

    program = "a = input()\nb = input()\nprint('got', a, b)\nprint('\\n'.join(map(str, range(3000))))\nraise SystemExit(7)"
    process = TerminalProcess([sys.executable, "-c", program], tree=ProcessTreeOwner())
    taken = threading.Event()
    word = "\u5b57".encode("utf-8")
    process.write(b"x\n" + word[:1])
    process.write(word[1:] + b"\r\n", done=taken.set)
    seen = b""
    while chunk := process.read():
        seen += chunk
    assert process.read() == b"" and taken.is_set() and process.waiting == 0
    assert (process.wait(10), process.poll()) == (7, 7)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", seen.decode("utf-8"))
    assert "got x \u5b57" in text and "\r\n2999\r\n" in text
    assert b"\x1b[?9001" not in seen and b"\x1b[?1004" not in seen


def test_output_goes_on_when_the_console_closes_before_the_answer_to_its_host() -> None:
    pty = terminal.InteractivePty([sys.executable, "-c", "input()"], reader_thread=False)
    pty.close()
    pty._proc.close_output()
    pty._proc._output, end = os.pipe()
    os.write(end, b"\x1b[clast")
    os.close(end)
    assert (pty.read(), pty.read()) == (b"last", b"")


def _files_after(close, folder) -> list:
    """Files opened right after ``close()``: they get the descriptor numbers it freed."""
    close()
    return [open(folder / f"{number}.txt", "w+b", buffering=0) for number in range(40)]


def _content(files) -> bytes:
    content = b""
    for file in files:
        file.seek(0)
        content += file.read()
        file.close()
    return content


def test_text_for_a_closed_console_reaches_no_other_file(tmp_path) -> None:
    pty = terminal.InteractivePty([sys.executable, "-c", "input()"])
    files = _files_after(pty.close, tmp_path)
    pty.write("secret", raw=True)
    assert _content(files) == b""


def test_input_that_waits_when_a_terminal_closes_is_dropped(tmp_path) -> None:
    from openprogram.host._platform.process_ownership import ProcessTreeOwner
    from openprogram.host._platform.terminal_process import TerminalProcess

    process = TerminalProcess([sys.executable, "-c", "import time; time.sleep(120)"], tree=ProcessTreeOwner())
    dropped = threading.Event()
    for _ in range(6000):
        process.write("secret ")
    process.write("last", done=dropped.set)
    process.kill()
    files = _files_after(process.close, tmp_path)
    assert dropped.wait(30) and process.waiting == 0
    assert _content(files) == b""


@pytest.mark.parametrize("shipped", [True, False], ids=["pywinpty's host", "Windows' own host"])
def test_closing_releases_a_write_that_waits(monkeypatch, shipped) -> None:
    if not shipped:
        monkeypatch.setattr("importlib.util.find_spec", lambda *_args: None)
    pty = terminal.InteractivePty([sys.executable, "-c", "import time; time.sleep(120)"])
    write, writing = os.write, threading.Event()
    monkeypatch.setattr(terminal.os, "write", lambda *args: (writing.set(), write(*args))[1])
    writer = threading.Thread(target=pty.write, args=("x" * 8_000_000,), kwargs={"raw": True}, daemon=True)
    writer.start()
    assert writing.wait(30)
    time.sleep(0.1)
    assert writer.is_alive()
    closer = threading.Thread(target=pty.close, daemon=True)
    closer.start()
    closer.join(30)
    writer.join(5)
    assert not closer.is_alive() and not writer.is_alive()
