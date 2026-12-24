"""Writing an item of another computer leaves what the person keeps elsewhere, behind a link, as it is."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import link_directory
from openprogram.operations.own_computers import items
from openprogram.state import paths


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "state"
    folder.mkdir()
    monkeypatch.setattr(paths, "get_state_dir", lambda: folder)
    return folder


def refused(ident: str, content: object) -> str:
    with pytest.raises(items.Refused) as caught:
        items.write(ident, content)
    return caught.value.reason


def test_a_linked_skill_or_command_folder_is_not_written_through(state, tmp_path):
    from openprogram.extensions.skills.loader import user_dir

    mine = tmp_path / "work" / "notes"
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("my own", encoding="utf-8")
    user_dir().mkdir(parents=True, exist_ok=True)
    link_directory(mine, user_dir() / "notes")
    (state / "commands").mkdir()
    link_directory(mine, state / "commands" / "team")
    theirs = {"files": {"SKILL.md": {"data": "eA=="}}}
    assert refused("skills/notes", theirs) == refused("commands/team/SKILL.md", "x") == "name_taken"
    assert (mine / "SKILL.md").read_text(encoding="utf-8") == "my own"
    assert refused("commands/../../outside.md", "x") == "bad_name"


@pytest.mark.skipif(os.name == "nt", reason="a link to a file needs a right there")
def test_instructions_behind_a_link_are_written_where_they_are_kept(state, tmp_path):
    kept = tmp_path / "dotfiles.md"
    kept.write_text("old", encoding="utf-8")
    (state / "AGENTS.md").symlink_to(kept)
    items.write("instructions/AGENTS.md", "new")
    assert kept.read_text(encoding="utf-8") == "new" and (state / "AGENTS.md").is_symlink()


@pytest.mark.parametrize(("entry", "missing"), [
    ({"command": "ruff check --fix"}, False),
    ({"command": "~/no-such-folder/ring.sh now"}, True),
    ({"command": "'/Applications/No Such.app/ring' now"}, True),
    ({"command": "/no-such-folder/ring.sh", "enabled": False}, False),
    ({"args": ["C:\\\\no such folder\\\\ring.exe", "now"]}, True),
])
def test_a_hook_whose_program_is_not_here_stays_there(entry, missing):
    if missing:
        with pytest.raises(items.Refused) as caught:
            items.check("settings/hooks", {"turn.end": [entry]})
        assert caught.value.reason == "program_missing"
    else:
        items.check("settings/hooks", {"turn.end": [entry]})
