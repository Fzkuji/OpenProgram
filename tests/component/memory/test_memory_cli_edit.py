"""``openprogram memory edit`` — containment, transaction, cleanup.

The CLI is the second surface where a hand edit reaches memory outside the
structured transaction (the topic editor in the web UI is the first), and it
runs the same staged edit. Three things are checked here: the path named on
the command line cannot reach outside the writable surface, a rejected edit
leaves the committed file byte-for-byte alone, and neither outcome leaves a
staged copy of memory behind in the temp directory.

The fixture builds a minimal but *valid* workspace — one topic paragraph
carrying a block ID and a footnote that resolves to an archived source —
because anything less is refused by the parser before the edit is reached.
"""
from __future__ import annotations

import glob
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

NOTE = (
    "# Note\n"
    "\n"
    "A fact worth keeping.[^e-1f4c7a2b90] ^abc12345\n"
    "\n"
    "[^e-1f4c7a2b90]: Time: `2026-01-01`; Sources: [D1:1](/s/s1#d1-1)\n"
)


def _stage_dirs() -> set[str]:
    """The workspace staging trees currently sitting in the temp directory."""
    return set(glob.glob(
        os.path.join(tempfile.gettempdir(), "scriptorium-topics-*")
    ))


@pytest.fixture
def memory(tmp_path, monkeypatch):
    """A memory workspace holding one valid topic. Returns its root."""
    import openprogram.state.paths as paths
    stage_root = tmp_path / "temp"
    stage_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(stage_root))
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)

    from openprogram.state.memory import store
    root = store.ensure()
    (root / "topics" / "note.md").write_text(NOTE, encoding="utf-8")
    return root


class _Editor:
    """Stands in for $EDITOR: writes ``content`` into the file it is given."""

    def __init__(self, monkeypatch):
        self.opened: list[Path] = []
        self.content: str | None = None
        monkeypatch.setattr(subprocess, "call", self._call)

    def _call(self, argv, *_args, **_kwargs):
        self.opened.append(Path(argv[-1]))
        if self.content is not None:
            self.opened[-1].write_text(self.content, encoding="utf-8")
        return 0


@pytest.fixture
def editor(monkeypatch):
    return _Editor(monkeypatch)


def _edit(root, path):
    from openprogram.interfaces.cli.application import _memory_edit
    return _memory_edit(root, path)


# ---- which editor opens ------------------------------------------------


def _writing_editor(tmp_path: Path) -> Path:
    """A program that changes the file it is given last, and needs ``--wait`` before it."""
    script = tmp_path / "my editor.py"
    script.write_text(
        "import pathlib, sys\n"
        "assert sys.argv[1] == '--wait'\n"
        "path = pathlib.Path(sys.argv[2])\n"
        "path.write_text(path.read_text(encoding='utf-8').replace('worth keeping', 'worth knowing'),"
        " encoding='utf-8')\n", encoding="utf-8")
    return script


def test_the_editor_may_have_arguments(memory, tmp_path, monkeypatch):
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", f'"{sys.executable}" "{_writing_editor(tmp_path)}" --wait')
    assert _edit(memory, "topics/note") == 0
    assert "worth knowing" in (memory / "topics/note.md").read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="VS Code's command is a batch file on Windows")
def test_the_editor_may_be_a_batch_file(memory, tmp_path, monkeypatch):
    programs = tmp_path / "my programs"
    programs.mkdir()
    (programs / "code.cmd").write_text(
        f'@"{sys.executable}" "{_writing_editor(tmp_path)}" %*\n', encoding="mbcs")
    monkeypatch.setenv("PATH", str(programs) + os.pathsep + os.environ["PATH"])
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", "code --wait")
    assert _edit(memory, "topics/note") == 0
    assert "worth knowing" in (memory / "topics/note.md").read_text(encoding="utf-8")


def test_an_editor_that_does_not_start_is_one_message(memory, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VISUAL", "openprogram-no-such-editor --wait")
    assert _edit(memory, "topics/note") == 1
    out = capsys.readouterr().out
    assert "The editor could not be started" in out and "EDITOR" in out
    assert not glob.glob(os.path.join(tempfile.gettempdir(), "openprogram-memory-edit-*"))
    assert (memory / "topics/note.md").read_text(encoding="utf-8") == NOTE


def _drafts() -> list[str]:
    return glob.glob(os.path.join(tempfile.gettempdir(), "openprogram-memory-edit-*", "*"))


def test_an_editor_that_returns_late_and_still_edits_is_waited_for(memory, editor, monkeypatch, capsys):
    """``code`` without --wait returns while the file is open, after any length of time."""
    import time

    from openprogram.interfaces.cli import terminal

    monkeypatch.setattr(terminal, "is_tty", lambda _stream: True)
    clock = iter(range(0, 10_000, 5))
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))

    def save_and_press_enter(_prompt):
        editor.opened[-1].write_text(NOTE.replace("worth keeping", "worth knowing"), encoding="utf-8")
        return ""

    monkeypatch.setattr("builtins.input", save_and_press_enter)
    assert _edit(memory, "topics/note") == 0
    assert "worth knowing" in (memory / "topics/note.md").read_text(encoding="utf-8")
    assert not _drafts()

    # Enter without a change ends the command and leaves nothing.
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    capsys.readouterr()
    assert _edit(memory, "topics/note") == 0
    assert "unchanged" in capsys.readouterr().out
    assert not _drafts()


def test_an_unchanged_draft_stays_when_nobody_can_say_it_is_done(memory, editor, monkeypatch, capsys):
    from openprogram.interfaces.cli import terminal

    monkeypatch.setattr(terminal, "is_tty", lambda _stream: False)
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("asked without a terminal"))
    assert _edit(memory, "topics/note") == 0
    out = capsys.readouterr().out
    assert "unchanged" in out and _drafts() == [str(editor.opened[-1])]
    assert _drafts()[0] in out


def test_the_system_editor_opens_when_none_is_named(memory, editor, monkeypatch):
    from openprogram.interfaces.cli.application import _editor_command

    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    assert _editor_command() == ["notepad.exe" if sys.platform == "win32" else "vi"]
    monkeypatch.setenv("EDITOR", "one")
    monkeypatch.setenv("VISUAL", "two -w")
    assert _editor_command() == ["two", "-w"]


# ---- what may be named on the command line ----------------------------


@pytest.mark.parametrize("path", [
    "../escape",
    "../../escape",
    "topics/../../escape",
    "/etc/passwd",
])
def test_edit_refuses_a_path_outside_the_workspace(memory, editor, path):
    assert _edit(memory, path) == 1
    assert not editor.opened, "the editor must not open a file we refuse"
    assert not (memory.parent / "escape.md").exists()


@pytest.mark.parametrize("path", [
    "timeline/2026/01/01",  # a derived view, rebuilt from topics
    "recent_events.jsonl",
])
def test_edit_refuses_a_file_that_is_not_hand_written(memory, editor, path):
    assert _edit(memory, path) == 1
    assert not editor.opened


def test_edit_reports_a_topic_that_does_not_exist(memory, editor):
    assert _edit(memory, "topics/missing") == 1
    assert not editor.opened


# ---- an edit either lands whole or not at all -------------------------


def test_edit_dropping_a_block_id_is_refused_and_changes_nothing(
    memory, editor, capsys
):
    editor.content = "# Note\n"

    assert _edit(memory, "topics/note.md") == 1
    out = capsys.readouterr().out
    assert "abc12345" in out
    assert (memory / "topics/note.md").read_text(encoding="utf-8") == NOTE
    # The rejected text is the user's typing; it is kept, and where.
    kept = Path(out.rsplit("kept at ", 1)[1].strip())
    assert kept.read_text(encoding="utf-8") == "# Note\n"


def test_edit_keeping_the_block_id_lands(memory, editor):
    editor.content = NOTE.replace("worth keeping", "worth remembering")

    assert _edit(memory, "topics/note") == 0
    assert "worth remembering" in (
        memory / "topics/note.md"
    ).read_text(encoding="utf-8")
    assert subprocess.check_output(
        ["git", "log", "-1", "--format=%s"], cwd=memory, text=True
    ).strip() == "memory: edit topics/note.md"


def test_edit_that_changes_nothing_is_not_a_write(memory, editor, capsys):
    assert _edit(memory, "topics/note.md") == 0
    assert "unchanged" in capsys.readouterr().out
    assert (memory / "topics/note.md").read_text(encoding="utf-8") == NOTE


def test_edit_gives_up_while_the_workspace_lock_is_held(memory, editor):
    import threading

    from openprogram.state.memory.management.transaction import (
        workspace_write_lock,
    )
    editor.content = NOTE.replace("worth keeping", "worth remembering")

    acquired = threading.Event()
    release = threading.Event()

    def hold_lock():
        with workspace_write_lock(memory):
            acquired.set()
            release.wait(timeout=15)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert acquired.wait(timeout=30)
    try:
        assert _edit(memory, "topics/note.md") == 1
    finally:
        release.set()
        holder.join(timeout=30)
    assert not holder.is_alive()
    assert (memory / "topics/note.md").read_text(encoding="utf-8") == NOTE


# ---- staging leaves nothing behind ------------------------------------


def test_stage_directories_are_cleaned_up_on_both_paths(memory, editor):
    before = _stage_dirs()

    editor.content = "# Note\n"
    assert _edit(memory, "topics/note.md") == 1
    editor.content = NOTE.replace("worth keeping", "worth remembering")
    assert _edit(memory, "topics/note.md") == 0

    assert _stage_dirs() == before


def test_cli_edit_rejects_dangling_link_and_retains_draft(memory, editor, capsys):
    # A person's uncited paragraph is kept; a link to no block is not.
    from openprogram.state.memory.store import _ensure_git_history
    from openprogram.state.memory.management.transaction import workspace_revision

    _ensure_git_history(memory)
    before = {
        p.relative_to(memory): p.read_bytes() for p in memory.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(memory).parts
    }
    revision = workspace_revision(memory)
    head = subprocess.check_output(["git", "-C", str(memory), "rev-parse", "HEAD"])
    editor.content = NOTE + "\n## Broken section\n\nSee [nothing](note.md#^deadbeef).\n"
    assert _edit(memory, "topics/note.md") == 1
    out = capsys.readouterr().out
    assert "Rejected:" in out
    kept = Path(out.rsplit("kept at ", 1)[1].strip())
    assert kept.read_text() == editor.content
    assert {
        p.relative_to(memory): p.read_bytes() for p in memory.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(memory).parts
    } == before
    assert workspace_revision(memory) == revision
    assert subprocess.check_output(["git", "-C", str(memory), "rev-parse", "HEAD"]) == head
