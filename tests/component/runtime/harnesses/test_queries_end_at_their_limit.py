"""What an outside agent's program is asked (its version, its models, a new chat) ends at the
time limit, also where the program is a launcher: Windows ends only ``cmd.exe`` behind a batch
file, and the program it started keeps the output open."""
from __future__ import annotations

import time

import pytest

from openprogram.host._platform import process_ownership
from openprogram.models.providers.adapters.openai_codex import catalog
from openprogram.runtime.harnesses.antigravity import agy
from openprogram.runtime.harnesses.claude_code import client as claude
from openprogram.runtime.harnesses.codex import client as codex
from openprogram.runtime.harnesses.codex import maintenance
from openprogram.runtime.harnesses.cursor import client as cursor
from openprogram.runtime.harnesses.deepseek import client as deepseek
from openprogram.runtime.harnesses.gemini_cli import client as gemini
from openprogram.runtime.harnesses.hermes import client as hermes
from tests.component.runtime.harnesses.fake_program import install

RUNS_FOR = 40


@pytest.fixture
def program(tmp_path, monkeypatch) -> str:
    """An installed program that answers nothing for :data:`RUNS_FOR` seconds; every time
    limit is one second."""
    script = tmp_path / "silent.py"
    script.write_text(f"import time\ntime.sleep({RUNS_FOR})\n", encoding="utf-8")
    run = process_ownership.run_with_deadline
    monkeypatch.setattr(process_ownership, "run_with_deadline",
                        lambda args, *, timeout, **options: run(args, timeout=1, **options))
    return str(install(tmp_path / "agent", script))


QUESTIONS = {
    "claude version": lambda program: claude.binary_version(program) == "",
    "codex version": lambda program: codex.binary_version(program) == "",
    "cursor version": lambda program: cursor.binary_version(program) == "",
    "gemini version": lambda program: gemini.binary_version(program) == "",
    "hermes version": lambda program: hermes.binary_version(program) == "",
    "agy version": lambda program: agy.binary_version(program) == "",
    "agy models": lambda program: agy.models(program) == [],
    "dsh config": lambda program: deepseek.shipped_rows() == {},
    "codex update": lambda program: maintenance.run_update(program)["error"] == "failed",
}


@pytest.mark.parametrize("question", QUESTIONS)
def test_a_question_ends_at_its_limit(program, question, monkeypatch) -> None:
    monkeypatch.setattr(deepseek, "binary_path", lambda: program)
    monkeypatch.setattr(maintenance, "install_method",
                        lambda _binary: {"kind": "npm", "argv": [program], "env": {}})
    began = time.monotonic()
    assert QUESTIONS[question](program)
    assert time.monotonic() - began < RUNS_FOR / 2


def test_a_chat_that_does_not_start_is_said_at_the_limit(program, tmp_path) -> None:
    began = time.monotonic()
    with pytest.raises(cursor.CursorError, match="did not answer"):
        cursor.create_chat(program, str(tmp_path), timeout=1)
    assert time.monotonic() - began < RUNS_FOR / 2


@pytest.fixture
def codex_on_path(tmp_path, monkeypatch):
    """Installs a script as the only ``codex`` on PATH, with no list of models it cached."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("PATH", str(tmp_path))

    def put(text: str) -> None:
        script = tmp_path / "said.py"
        script.write_text(text, encoding="utf-8")
        install(tmp_path / "codex", script)

    catalog.codex_client_version.cache_clear()
    yield put
    catalog.codex_client_version.cache_clear()


def test_the_version_sent_to_the_codex_service_is_decided_at_the_limit(codex_on_path) -> None:
    codex_on_path(f"import time\ntime.sleep({RUNS_FOR})\n")
    began = time.monotonic()
    assert catalog.codex_client_version() == catalog._CODEX_CLIENT_VERSION
    assert time.monotonic() - began < RUNS_FOR / 2


def test_the_codex_version_is_read_beside_bytes_that_are_no_text(codex_on_path, monkeypatch) -> None:
    run = process_ownership.run_with_deadline  # a loaded machine starts Python in more than the limit
    monkeypatch.setattr(catalog, "run_with_deadline",
                        lambda args, *, timeout, **options: run(args, timeout=30, **options))
    codex_on_path("import sys\nsys.stdout.buffer.write(b'\\x81 codex-cli 9.8.7\\n')\n")
    assert catalog.codex_client_version() == "9.8.7"
