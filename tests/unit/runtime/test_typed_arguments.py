"""How a slash command reads the words the user typed after it."""
from __future__ import annotations

import os

import pytest

from openprogram.runtime.commands import directory_references, template
from openprogram.state import directory_references as references


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(template, "os", type("os", (), {"name": "nt"}))


def test_a_windows_path_keeps_its_backslashes(windows):
    path = r"C:\Users\me\new\a.txt"
    assert template.render("$0 | {{file}} | $1", raw_args=f"{path} next", declared_args=[{"name": "file"}]) == (
        f"{path} | {path} | next")


@pytest.mark.parametrize("typed, words", [
    (r'"C:\Program Files\x" b', [r"C:\Program Files\x", "b"]),
    (r'"C:\my dir\" b', ["C:\\my dir\\", "b"]),
    (r"C:\Users\O'Brien\src 'two words' ''", [r"C:\Users\O'Brien\src", "two words", ""]),
    (r"\\server\share\x", [r"\\server\share\x"]),
    ('add x --description="two words"', ["add", "x", "--description=two words"]),
    ("  ", []),
])
def test_quotes_group_words_on_windows(windows, typed, words):
    assert template.split_words(typed) == words


def test_an_open_quote_is_an_error_on_windows(windows):
    with pytest.raises(ValueError):
        template.split_words('a "b c')
    assert template.parse_args('a "b c') == ["a", '"b', "c"]


@pytest.mark.skipif(os.name == "nt", reason="a shell's rules")
def test_a_backslash_escapes_elsewhere():
    assert template.split_words(r"my\ dir 'two words'") == ["my dir", "two words"]


def test_references_add_takes_the_path_the_system_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    folder = tmp_path / "src"
    folder.mkdir()
    assert directory_references.run(f"add lib {folder}").startswith("Added @lib")
    assert references.get_reference("lib").path == str(folder)
