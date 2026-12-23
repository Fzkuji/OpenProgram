"""An edit of one line leaves every other byte of the file as it was."""
from __future__ import annotations

import asyncio
import itertools

import pytest

from openprogram.programs.tools.files import _post_edit_sync, apply_patch
from openprogram.programs.tools.files._edit_match import plan_edit, split_lines
from openprogram.programs.tools.files.edit import edit
from openprogram.state import code_index

# Characters ``str.splitlines`` takes for line ends, inside and as whole lines.
ODD = ["\x0c", "\x0b", "\x1c", "\x85", 'x = "a\u2028b"', "a\u2029b", "one\rtwo", "\r"]


@pytest.fixture(autouse=True)
def _no_language_server(monkeypatch):
    monkeypatch.setattr(_post_edit_sync, "sync_after_file_mutation", lambda *_args, **_options: "")


def _patch(path, body):
    return apply_patch.execute(f"*** Begin Patch\n*** Update File: {path}\n@@\n{body}\n*** End Patch")


def _replace_symbol(path, symbol, text):
    arguments = {"file_path": str(path), "symbol": symbol, "new_string": text}
    result = asyncio.run(edit.execute("call", arguments, None, None))
    return "".join(item.text for item in result.content)


@pytest.mark.parametrize("odd", ODD, ids=ascii)
@pytest.mark.parametrize("ends", list(itertools.product(["\n", "\r\n"], repeat=2)), ids=ascii)
@pytest.mark.parametrize("tail", ["", "\n", "\r\n"], ids=ascii)
def test_a_one_line_patch(tmp_path, odd, ends, tail):
    path = tmp_path / "a.txt"
    before, after = f"first{ends[0]}{odd}{ends[1]}", f"{ends[0]}{odd}{ends[1]}last{tail}"
    path.write_bytes(f"{before}b = 2{after}".encode())
    assert _patch(path, "-b = 2\n+b = 9").startswith("Updated")
    assert path.read_bytes().decode() == f"{before}b = 9{after}"


def test_a_patch_line_may_hold_any_character(tmp_path):
    path = tmp_path / "a.js"
    path.write_bytes('a\nx = "1\u20282"\nz\n'.encode())
    patch = (f'*** Begin Patch\r\n*** Update File: {path}\r\n@@\r\n a\r\n-x = "1\u20282"\r\n'
             f'+x = "3\u20284\x0c"\r\n*** End Patch\r\n')
    assert apply_patch.execute(patch).startswith("Updated")
    assert path.read_bytes().decode() == 'a\nx = "3\u20284\x0c"\nz\n'


@pytest.mark.parametrize(("text", "body", "expected"), [
    ("a\r\nb\nc\r\n", "-b\n+B\n+B2", "a\r\nB\nB2\nc\r\n"),
    ("a\r\nb\nc\r\n", " a\n-b\n+B\n c", "a\r\nB\nc\r\n"),
    ("a\rb\rc\r", " a\n-b\n+B\n c", "a\rB\rc\r"),
    ("a\r\nb", " b\n+c", "a\r\nb\r\nc"),
    ("a\nb", "-a\n-b\n+A", "A"),
    ("a\nb", " a\n-b", "a\n"),
    ("a\nb\n", "-b", "a\n"),
    ("a\nb\n", "-a\n-b", ""),
    ("a", " a\n+b", "a\nb"),
])
def test_new_lines_end_as_their_neighbours_do(tmp_path, text, body, expected):
    path = tmp_path / "a.txt"
    path.write_bytes(text.encode())
    result = _patch(path, body)
    assert result.startswith("Updated"), result
    assert path.read_bytes().decode() == expected


@pytest.mark.parametrize("new", ["b = 9\nc = 3", "b = 9\r\nc = 3"], ids=ascii)
def test_lines_added_to_a_crlf_file_end_as_its_other_lines_do(new):
    assert plan_edit("a = 1\r\nb = 2\r\n", "b = 2", new).new_text == "a = 1\r\nb = 9\r\nc = 3\r\n"
    assert plan_edit("a\r\nb = 2\n", "b = 2", new).new_text == f"a\r\n{new}\n"


def test_an_edit_that_names_line_ends_can_change_them():
    assert plan_edit("a\r\nb\r\n", "\r\n", "\n", replace_all=True).new_text == "a\nb\n"


@pytest.mark.parametrize("odd", ["\x0c", '# a\u2028b', "# \x85", "# one\r# two"], ids=ascii)
@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=ascii)
def test_replacing_a_symbol_after_an_odd_line(tmp_path, odd, eol):
    path = tmp_path / "a.py"
    head = f"def a():\n    return 1\n{odd}\n\ndef b():\n    return 2\n\n".replace("\n", eol)
    tail = "\ndef d():\n    return 4\n".replace("\n", eol)
    path.write_bytes(f"{head}def c():{eol}    return 3{eol}{tail}".encode())
    result = _replace_symbol(path, "c", "def c():\n    return 33")
    assert result.startswith("Edited"), result
    assert path.read_bytes().decode() == f"{head}def c():{eol}    return 33{eol}{tail}"


@pytest.mark.parametrize("parser", [True, False], ids=["parser", "patterns"])
@pytest.mark.parametrize("odd", ["\x0c", "// a\u2028b", "// one\rtwo"], ids=ascii)
@pytest.mark.parametrize(("name", "head"), [
    ("a.ts", "function {}() {{\n  return {};\n}}\n"), ("a.go", "func {}() int {{\n\treturn {}\n}}\n"),
    ("a.rs", "fn {}() -> i32 {{\n    {}\n}}\n"), ("a.c", "int {}() {{\n  return {};\n}}\n"),
])
def test_replacing_a_symbol_in_other_languages(tmp_path, monkeypatch, name, head, odd, parser):
    if not parser:
        monkeypatch.setattr(code_index, "_try_tree_sitter_extract", lambda *_args: None)
    path = tmp_path / name
    before, after = f"{head.format('a', 1)}{odd}\n\n", f"\n{head.format('d', 4)}"
    path.write_bytes(f"{before}{head.format('c', 3)}{after}".encode())
    result = _replace_symbol(path, "c", head.format("c", 33))
    assert result.startswith("Edited"), result
    assert path.read_bytes().decode() == f"{before}{head.format('c', 33)}{after}"


@pytest.mark.parametrize("text", ["", "\n", "a", "a\n", "a\r\nb\rc\n\n", "\x0c\u2028", "\r\n\r", "\r\r\n"], ids=ascii)
def test_split_lines_loses_nothing(text):
    assert "".join(line + end for line, end in split_lines(text)) == text
