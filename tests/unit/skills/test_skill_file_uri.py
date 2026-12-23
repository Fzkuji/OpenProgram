"""The text of a skill whose path is a ``file://`` URI, escaped or not."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.extensions.skills.tool import _read_skill_text


@pytest.mark.parametrize("folder", ["plain", "50% #1", "a%20b", "技能"])
def test_the_file_a_uri_names_is_read(tmp_path, folder) -> None:
    path = tmp_path / folder / "SKILL.md"
    path.parent.mkdir()
    path.write_text("from the file", encoding="utf-8")
    for uri in (path.as_uri(), f"file://{path}"):
        assert _read_skill_text(SimpleNamespace(path=uri, body="kept")) == "from the file", uri


def test_a_uri_without_a_file_gives_the_text_kept(tmp_path) -> None:
    for uri in (Path(tmp_path / "gone.md").as_uri(), "file://", "https://example.com/SKILL.md"):
        assert _read_skill_text(SimpleNamespace(path=uri, body="kept")) == "kept"
