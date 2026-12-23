"""What an application's backend says arrives whole under a code page that is not UTF-8."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.programs._host.ui import catalog
from openprogram.programs._host.ui.service import ApplicationService

TEXT = "café 中文"
_BACKEND = """
import pathlib

HERE = pathlib.Path(__file__)
NOTE = HERE.with_name("note.txt").read_text()  # no encoding named: Python's default

def say(value, context):
    if "repeat" in value:
        return {"answer": value["text"] * value["repeat"]}
    context.progress(value["text"])
    return {"answer": context.ask(value["text"]), "note": NOTE, "odd": "\\udcff"}

operations = {"say": say}
"""


@pytest.fixture
def app(tmp_path, monkeypatch):
    # The worker's own UTF-8 mode is a command-line option, which a child does not inherit.
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    root = tmp_path / "app"
    root.mkdir()
    (root / "backend.py").write_text(_BACKEND, encoding="utf-8")
    (root / "note.txt").write_text(TEXT, encoding="utf-8")
    return {"id": "test.text", "path": str(root), "digest": "d1", "capabilities": [],
            "backend": {"kind": "python", "entry": "backend:operations"},
            "operations": {"say": {"output": {"type": "object"}}}}


def test_results_progress_and_questions_carry_any_character(app):
    process = subprocess.Popen(**ApplicationService._runner_args(app, sys.executable))
    try:
        ApplicationService._send(process, {
            "run_id": "r1", "instance": {"id": "i1", "project_id": ""}, "definition": app,
            "root": app["path"], "operation": "say", "input": {"text": TEXT}})
        assert json.loads(process.stdout.readline()) == {"type": "progress", "value": TEXT}
        question = json.loads(process.stdout.readline())
        assert question["question"] == TEXT
        ApplicationService._send(process, {"request_id": question["request_id"], "answer": TEXT})
        assert json.loads(process.stdout.readline()) == {
            "type": "result", "value": {"answer": TEXT, "note": TEXT, "odd": "\udcff"}}
        assert process.wait(timeout=30) == 0
    finally:
        process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()


def test_a_long_result_stays_as_small_as_its_utf8_text(app, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")  # A person's setting for other programs.
    limit = 1024 * 1024  # ``ApplicationService._execute`` refuses a longer message.
    process = subprocess.Popen(**ApplicationService._runner_args(app, sys.executable))
    try:
        ApplicationService._send(process, {
            "run_id": "r1", "instance": {"id": "i1", "project_id": ""}, "definition": app,
            "root": app["path"], "operation": "say", "input": {"text": "中", "repeat": 300_000}})
        line = process.stdout.readline(limit + 1)
        assert len(line) <= limit
        assert json.loads(line) == {"type": "result", "value": {"answer": "中" * 300_000}}
        assert process.wait(timeout=30) == 0
    finally:
        process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()


def test_the_check_at_install_reads_files_as_the_runner_does(app, monkeypatch):
    # Neither code page 1252 nor 936 decodes the bytes of this character.
    (Path(app["path"]) / "note.txt").write_text("\u9f8f", encoding="utf-8")
    monkeypatch.setattr(catalog, "ensure_environment", lambda _definition: Path(sys.executable))
    catalog.check_backend(Path(app["path"]), app)
