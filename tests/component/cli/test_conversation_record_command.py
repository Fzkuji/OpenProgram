"""``openprogram conversations show | export | import`` on a record, without a Worker."""
from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all, open_record
from tests.support.conversation_record import call, reply, result, user

Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Iterator[Run]:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.interfaces.cli import application

    def go(*arguments: str) -> tuple[int, str, str]:
        monkeypatch.setattr(sys, "argv", ["openprogram", "conversations", *arguments])
        with pytest.raises(SystemExit) as ended:
            application.main()
        captured = capsys.readouterr()
        return int(ended.value.code or 0), captured.out, captured.err
    yield go
    close_all()


def _fill(id: str) -> None:
    record = open_record(id, create=True)
    user(record, "u1", "What is \x1b[31m here?")
    node = reply(record, "a1")
    result(record, call(record, node, "c1", {"command": "ls -l"}), "total 0\n")
    with record.write() as w:
        w.part(node, "text", "Nothing.")
        w.set(node, status="done")


def test_show(run: Run) -> None:
    _fill("One")
    code, out, _ = run("show", "One")
    assert code == 0
    assert out.splitlines() == [
        "--- user u1 (done)", "What is \ufffd[31m here?", "--- llm model a1 (done)",
        "[bash done, 8 characters] ls -l", "Nothing."]
    code, out, _ = run("show", "One", "c1")
    assert code == 0 and "ls -l" in out and "total 0" in out
    code, out, _ = run("show", "One", "--json")
    assert [next(iter(json.loads(line))) for line in out.splitlines()][:2] == ["openprogram_record", "node"]


def test_export_and_import(run: Run, tmp_path: Path) -> None:
    _fill("One")
    code, out, _ = run("export", "One", str(tmp_path / "out"))
    assert (code, out.strip()) == (0, str(tmp_path / "out" / "record.jsonl"))
    code, out, _ = run("import", str(tmp_path / "out"), "--id", "Two")
    assert (code, out.strip()) == (0, "Two")
    assert run("show", "Two")[1] == run("show", "One")[1]
    # A copy of a record anywhere is named by its folder.
    assert run("show", str(open_record("Two").folder))[1] == run("show", "One")[1]
    assert run("import", str(tmp_path / "out"))[0] == 1
    assert run("export", "One", str(tmp_path / "out"))[0] == 1


def test_what_is_not_there(run: Run, tmp_path: Path) -> None:
    code, _, err = run("show", "nobody")
    assert code == 1 and "No record" in err
    assert not (tmp_path / "state" / "conversations").exists()
    _fill("One")
    assert run("show", "One", "nothing")[0] == 1
    assert run()[0] == 2
