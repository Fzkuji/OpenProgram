"""The longest message a batch file is given is one it can pass on."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from openprogram.runtime.harnesses import launch


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch files")
def test_the_longest_message_accepted_for_a_batch_file_arrives_whole(tmp_path):
    """The batch file puts its arguments on a line of its own, here one with 600 characters
    before them, and cmd.exe limits the length of that line too."""
    script, out, binary = tmp_path / "echo.py", tmp_path / "out.json", tmp_path / "agent.cmd"
    script.write_text(f"import json, sys; json.dump(sys.argv[1:], open({str(out)!r}, 'w'))", encoding="utf-8")
    padding = "x" * 600
    binary.write_text(f'@"{sys.executable}" -X "padding={padding}" "{script}" %*\n', encoding="utf-8")

    def argv(length: int) -> list[str]:
        return [str(binary), "-p", "two words " + "y" * length]

    fits, too_long = 0, launch.BATCH_COMMAND_LINE
    while too_long - fits > 1:
        middle = (fits + too_long) // 2
        try:
            launch.start_argv(argv(middle))
            fits = middle
        except launch.CommandLineTooLong:
            too_long = middle
    assert fits > 6_000
    done = subprocess.run(launch.start_argv(argv(fits)), capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(out.read_text()) == argv(fits)[1:]
