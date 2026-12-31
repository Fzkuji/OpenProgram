"""What the checks before the end of a turn hold it for: a problem on a line the turn changed, and nothing else."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.verification import gates
from openprogram.state.store.snapshot.checkpoint import CheckpointStore

REPOSITORY = Path(__file__).resolve().parents[3]


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    """A gate over a checker that finds a problem on every line with ``bad`` in it, and a turn that writes files."""
    folder = tmp_path / "conversation"
    folder.mkdir()
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: SimpleNamespace(_session_dir=lambda _sid: folder))
    journal = CheckpointStore(folder)

    def check(paths):
        return gates.VerificationReport(passed=False, checker="ruff", issues=tuple(
            gates.VerificationIssue(file_path=path, line=number, severity="error", checker="ruff", message=line)
            for path in paths for number, line in enumerate(Path(path).read_text().splitlines(), 1) if "bad" in line
        ))

    dirty = gates.SessionDirtyFiles()
    gate = gates.make_pre_finish_verification_gate(check, dirty_files=dirty)

    def turn(name, files, *, repair=False):
        for path, text in files.items():
            journal.backup_before_edit(name, str(path))
            path.write_text(text)
            journal.commit_after_edit(name, str(path), after=text.encode())
            dirty.mark_edited("s", [str(path)])
        return gate(SimpleNamespace(payload={"session_id": "s", "assistant_msg_id": name, "stop_hook_active": repair}))

    return turn


def test_only_a_problem_on_a_changed_line_holds_the_turn(conversation, tmp_path):
    old, new = tmp_path / "old.py", tmp_path / "new.py"
    old.write_text("bad before\nfine\n")
    assert conversation("t1", {old: "added above\nbad before\nstill fine\n"}) is None
    reason = conversation("t2", {old: "added above\nbad before\nbad now\n", new: "bad new\n"})
    assert "bad now" in reason and "bad new" in reason and "bad before" not in reason


def test_a_repair_answers_for_what_the_turn_before_it_changed(conversation, tmp_path):
    first, second = tmp_path / "first.py", tmp_path / "second.py"
    first.write_text("bad before\n")
    assert "bad now" in conversation("t1", {first: "bad before\nbad now\n"})
    reason = conversation("t2", {second: "fine\n"}, repair=True)
    assert "bad now" in reason and "bad before" not in reason
    assert conversation("t3", {first: "bad before\nfine\n"}, repair=True) is None


@pytest.mark.parametrize("outcome", [
    subprocess.TimeoutExpired("ruff", 1), FileNotFoundError("ruff"),
    SimpleNamespace(returncode=2, stdout="", stderr="cannot read the configuration"),
])
def test_a_check_that_does_not_finish_gives_no_verdict(tmp_path, outcome):
    python, typed = tmp_path / "a.py", tmp_path / "a.ts"
    python.write_text("import os\n")
    typed.write_text("let a = 1\n")
    (tmp_path / "tsconfig.json").write_text("{}")
    tsc = tmp_path / "node_modules/.bin" / ("tsc.cmd" if gates.os.name == "nt" else "tsc")
    tsc.parent.mkdir(parents=True)
    tsc.touch()

    def runner(*_args, **_options):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    for report in (gates.ruff_check_verifier([str(python)], runner=runner),
                   gates.tsc_check_verifier([str(typed)], runner=runner)):
        assert report.passed and report.skipped and not report.issues


def test_a_project_without_typescript_is_not_said_to_be_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    (tmp_path / "tsconfig.json").write_text("{}")
    typed = tmp_path / "a.ts"
    typed.write_text("let a = 1\n")
    assert "not installed" in gates.tsc_check_verifier([str(typed)]).skipped


@pytest.mark.skipif(
    not shutil.which("node") or not (REPOSITORY / "node_modules/typescript/lib/typescript.js").is_file(),
    reason="needs Node and the repository's TypeScript")
def test_typescript_of_the_workspace_checks_an_edited_file_of_one_package(tmp_path):
    """As in this repository: TypeScript is installed in the folder above the package."""
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/typescript").symlink_to(
        (REPOSITORY / "node_modules/typescript").resolve(), target_is_directory=True)
    package = tmp_path / "apps/web"
    package.mkdir(parents=True)
    (package / "tsconfig.json").write_text(json.dumps(
        {"compilerOptions": {"strict": True, "types": [], "lib": ["es2022"], "module": "esnext"}}))
    (package / "globals.ts").write_text("declare global { var shared: number }\nexport {}\n")
    (package / "other.ts").write_text("export const other: number = 'an old error'\n")
    edited = package / "edited.ts"
    edited.write_text("import { other } from './other'\nexport const a: string = other\nexport const b = shared\n")
    report = gates.tsc_check_verifier([str(edited)], timeout_s=60)
    assert not report.passed and [(Path(i.file_path).name, i.line) for i in report.issues] == [("edited.ts", 2)]
    edited.write_text("export const b = shared\n")
    report = gates.tsc_check_verifier([str(edited)], timeout_s=60)
    assert report.passed and not report.skipped
