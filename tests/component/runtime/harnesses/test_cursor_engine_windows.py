"""How a Cursor turn starts through the batch file Cursor installs on Windows.

Apart from test_cursor_engine.py: that file is one of the Harness checks, in which
no test may be skipped (scripts/testing/harness.py)."""
from __future__ import annotations

import sys

import pytest

from .test_cursor_engine import HARD_MESSAGE, _request, _run, cursor_agent as cursor_agent

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows batch files")


def test_a_batch_file_with_no_known_program_behind_it_never_cuts_a_message(cursor_agent):
    """One line is quoted for cmd.exe; a line break, which it cannot carry, is refused."""
    from openprogram.models.providers.failures.errors import LLMError
    [script] = cursor_agent.binary.parent.glob("versions/*/index.js")
    script.rename(script.with_name("main.js"))
    cursor_agent.binary.write_text(cursor_agent.binary.read_text(encoding="utf-8").replace("index.js", "main.js"),
                                   encoding="utf-8")
    message = HARD_MESSAGE.replace("\n", " ")
    _run(_request(message))
    assert cursor_agent.turns()[0]["argv"][-1] == message
    with pytest.raises(LLMError, match="line breaks"):
        _run(_request(HARD_MESSAGE, msg="m2"))
    with pytest.raises(LLMError, match="too long"):
        _run(_request("y" * 9_000, msg="m3"))
    assert len(cursor_agent.turns()) == 1


def test_the_newest_installed_version_is_started_with_its_own_node(tmp_path):
    from openprogram.runtime.harnesses.cursor import client
    binary = tmp_path / "cursor-agent.cmd"
    binary.write_text("@echo off\n")
    assert client.command(str(binary)) == [str(binary)]
    for name in ("2025.9.18-7ae6800", "2025.11.06-8fe8a63", "2025.11.06.partial-download", "tmp"):
        folder = tmp_path / "versions" / name
        folder.mkdir(parents=True)
        if name[-1] != "d" and name != "tmp":
            (folder / "index.js").write_text("")
            (folder / "node.exe").write_text("")
    newest = tmp_path / "versions" / "2025.11.06-8fe8a63"
    assert client.command(str(binary)) == [str(newest / "node.exe"), str(newest / "index.js")]
