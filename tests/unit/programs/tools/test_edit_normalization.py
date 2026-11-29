"""edit / apply_patch forgive deterministic copy differences, never ambiguity."""

from __future__ import annotations

import asyncio

import pytest

import openprogram.programs.tools.files.apply_patch  # noqa: F401
import openprogram.programs.tools.files.edit  # noqa: F401
from openprogram.programs._host.runtime import get as get_tool
from openprogram.programs.tools.files._edit_match import (
    LINE_ENDINGS,
    LINE_NUMBERS,
    QUOTES,
    TRAILING_WHITESPACE,
    plan_edit,
)


def _run(name: str, args: dict) -> str:
    result = asyncio.run(get_tool(name).execute("call-test", args, None, None))
    return "".join(getattr(c, "text", "") for c in result.content)


@pytest.fixture
def worktree(tmp_path):
    from openprogram.state.worktree.context import reset_worktree, set_worktree
    token = set_worktree(str(tmp_path))
    try:
        yield tmp_path
    finally:
        reset_worktree(token)


def test_exact_match_reports_no_normalization():
    match = plan_edit("a = 1\nb = 2\n", "b = 2", "b = 3")
    assert match.status == "matched"
    assert match.new_text == "a = 1\nb = 3\n"
    assert match.normalizations == []
    assert match.note() == ""


def test_lf_old_string_matches_crlf_file_and_keeps_crlf():
    text = "one\r\ntwo\r\nthree\r\n"
    match = plan_edit(text, "one\ntwo\n", "uno\ndos\n")
    assert match.status == "matched"
    assert match.new_text == "uno\r\ndos\r\nthree\r\n"
    assert match.normalizations == [LINE_ENDINGS]


def test_crlf_old_string_matches_lf_file():
    match = plan_edit("one\ntwo\n", "one\r\ntwo", "1\r\n2")
    assert match.new_text == "1\n2\n"
    assert match.normalizations == [LINE_ENDINGS]


def test_read_line_number_prefixes_are_stripped():
    text = "def f():\n    return 1\n"
    old = "     1\tdef f():\n     2\t    return 1"
    new = "     1\tdef f():\n     2\t    return 2"
    match = plan_edit(text, old, new)
    assert match.new_text == "def f():\n    return 2\n"
    assert match.normalizations == [LINE_NUMBERS]


def test_unprefixed_new_string_is_written_verbatim():
    match = plan_edit("x = 1\n", "     1\tx = 1", "x = 2")
    assert match.new_text == "x = 2\n"


def test_trailing_whitespace_per_line():
    text = "alpha   \nbeta\t\ngamma\n"
    match = plan_edit(text, "alpha\nbeta\n", "ALPHA\nBETA\n")
    assert match.new_text == "ALPHA\nBETA\ngamma\n"
    assert match.normalizations == [TRAILING_WHITESPACE]


def test_curly_quotes_in_file_are_kept_in_the_replacement():
    text = "msg = “don’t stop”\n"
    match = plan_edit(text, 'msg = "don\'t stop"', 'msg = "don\'t go"')
    assert match.new_text == "msg = “don’t go”\n"
    assert match.normalizations == [QUOTES]


def test_curly_old_string_against_straight_file_writes_straight():
    match = plan_edit('say("hi")\n', "say(“hi”)", "say(“bye”)")
    assert match.new_text == 'say("bye")\n'
    assert match.normalizations == [QUOTES]


def test_line_endings_combine_with_a_later_fallback():
    text = "a  \r\nb\r\n"
    match = plan_edit(text, "a\nb\n", "c\nd\n")
    assert match.new_text == "c\r\nd\r\n"
    assert match.normalizations == [LINE_ENDINGS, TRAILING_WHITESPACE]


def test_ambiguous_fallback_is_refused():
    text = "x = 1  \ny = 0\nx = 1\t\n"
    match = plan_edit(text, "x = 1\n", "x = 2\n")
    assert match.status == "ambiguous"
    assert match.count == 2
    assert match.normalizations == [TRAILING_WHITESPACE]


def test_ambiguous_fallback_with_replace_all_replaces_each():
    text = "x = 1  \ny = 0\nx = 1\t\n"
    match = plan_edit(text, "x = 1\n", "x = 2\n", replace_all=True)
    assert match.new_text == "x = 2\ny = 0\nx = 2\n"
    assert match.count == 2


def test_no_similarity_matching():
    match = plan_edit("def compute(a, b):\n", "def compute(a, c):\n", "x")
    assert match.status == "not_found"


def test_edit_tool_reports_the_normalization(worktree):
    target = worktree / "notes.txt"
    target.write_bytes(b"first\r\nsecond\r\n")
    out = _run("edit", {"file_path": str(target), "old_string": "first\nsecond",
                        "new_string": "1st\n2nd"})
    assert "matched after normalizing line endings" in out
    assert target.read_bytes() == b"1st\r\n2nd\r\n"


def test_edit_tool_refuses_ambiguous_normalized_match(worktree):
    target = worktree / "dup.txt"
    target.write_text("v = 1 \nv = 1\t\n")
    out = _run("edit", {"file_path": str(target), "old_string": "v = 1\n",
                        "new_string": "v = 2\n"})
    assert out.startswith("Error: old_string occurs 2 times")
    assert "trailing whitespace" in out
    assert target.read_text() == "v = 1 \nv = 1\t\n"


def _patch(path, *hunk: str) -> str:
    return "\n".join(["*** Begin Patch", f"*** Update File: {path}", "@@", *hunk,
                      "*** End Patch"])


def test_apply_patch_keeps_crlf(worktree):
    target = worktree / "a.txt"
    target.write_bytes(b"one\r\ntwo\r\n")
    out = _run("apply_patch", {"patch": _patch(target, "-one", "+uno", " two")})
    assert out.startswith("Updated")
    assert target.read_bytes() == b"uno\r\ntwo\r\n"


def test_apply_patch_trailing_whitespace_keeps_context_lines(worktree):
    target = worktree / "b.txt"
    target.write_text("keep  \nold \n")
    out = _run("apply_patch", {"patch": _patch(target, " keep", "-old", "+new")})
    assert "trailing whitespace" in out
    assert target.read_text() == "keep  \nnew\n"


def test_apply_patch_quote_style(worktree):
    target = worktree / "c.txt"
    target.write_text("title = “old”\n")
    out = _run("apply_patch", {"patch": _patch(
        target, '-title = "old"', '+title = "new"')})
    assert "typographic quotes" in out
    assert target.read_text() == "title = “new”\n"


def test_apply_patch_refuses_ambiguous_normalized_hunk(worktree):
    target = worktree / "d.txt"
    target.write_text("x \ny\nx\t\n")
    out = _run("apply_patch", {"patch": _patch(target, "-x", "+z")})
    assert "matches 2 locations" in out
    assert target.read_text() == "x \ny\nx\t\n"
