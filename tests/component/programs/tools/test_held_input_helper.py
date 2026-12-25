"""The helper process that lets go of held keys when the process that pressed them is killed.

The processes are real and the input is not: the helper writes what it would release into a file.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import time

from openprogram.host._platform.processes import kill_process_tree
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import held_input

_LOAD = f"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("held_input", {held_input.__file__!r})
held_input = importlib.util.module_from_spec(spec)
sys.modules["held_input"] = held_input
spec.loader.exec_module(held_input)
"""


def _presser(tmp_path: Path, then: str) -> tuple[subprocess.Popen, Path]:
    record = tmp_path / "released.txt"
    helper = tmp_path / "helper.py"
    helper.write_text(_LOAD + f"""
def let_go(name):
    with open({str(record)!r}, "a") as out:
        out.write(name + "\\n")
    return True

held_input.main(sys.argv[1:], let_go)
with open({str(record)!r}, "a") as out:
    out.write(sys.argv[1] + " ended\\n")
""", encoding="utf-8")
    code = _LOAD + f"""
held_input.SCRIPT = {str(helper)!r}
with held_input.sending([("key 16", False)]):
    pass
with held_input.sending([("button left", False)]):
    pass
{then}
print("ready", flush=True)
sys.stdin.read()
"""
    process = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                               start_new_session=True)
    assert process.stdout.readline() == "ready\n"
    return process, record


def _lines(record: Path, last: str) -> list[str]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        lines = record.read_text().splitlines() if record.exists() else []
        if last in lines:
            return lines
        time.sleep(0.05)
    raise AssertionError(f"{last!r} was not written; found {record.read_text() if record.exists() else 'nothing'}")


def _collect(process: subprocess.Popen) -> None:
    process.wait(30)
    process.stdin.close()
    process.stdout.close()


def test_a_killed_process_leaves_no_key_and_no_button_down(tmp_path):
    process, record = _presser(tmp_path, "")
    if sys.platform == "win32":
        _lines(record, "start ended")  # from here on the helper is no descendant of the process
    assert kill_process_tree(process.pid)
    _collect(process)
    assert [line for line in _lines(record, "serve ended") if not line.endswith("ended")] == ["button left", "key 16"]


def test_a_process_that_let_go_itself_leaves_nothing_to_do(tmp_path):
    process, record = _presser(tmp_path, """
with held_input.sending([("button left", True)]):
    pass
with held_input.sending([("key 16", True)]):
    pass
""")
    process.stdin.close()
    _collect(process)
    assert [line for line in _lines(record, "serve ended") if not line.endswith("ended")] == []
