"""Unit tests for opt-in hash-anchored edit mode (``hashline``)."""
from __future__ import annotations

import asyncio
import re

import pytest

import openprogram.programs.tools.files.edit  # noqa: F401
import openprogram.programs.tools.files.read  # noqa: F401
from openprogram.programs._host.runtime import get as get_tool
from openprogram.programs.tools.files import hashline
from openprogram.programs.tools.files import read as read_mod


def _run(name: str, args: dict) -> str:
    result = asyncio.run(get_tool(name).execute("call-hl", args, None, None))
    return "".join(getattr(c, "text", "") for c in result.content)


@pytest.fixture
def worktree(tmp_path):
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    token = set_worktree(str(tmp_path))
    try:
        yield tmp_path
    finally:
        reset_worktree(token)


def test_line_hash_properties_and_formatting() -> None:
    h1 = hashline.line_hash("def compute(x):")
    assert re.fullmatch(r"[0-9a-f]{2}", h1)
    assert hashline.line_hash("def compute(x):\r\n") == h1
    assert hashline.line_hash("def compute(x):\n") == h1
    assert hashline.format_line(42, "def compute(x):") == f"L42#{h1}: def compute(x):"

    # 2000-char cap keeps hashing deterministic between streamed read and edit
    long_base = "a" * hashline.MAX_HASH_LINE_CHARS
    assert hashline.line_hash(long_base + "tail1") == hashline.line_hash(long_base + "tail2")


def test_parse_anchor_and_range_and_strip_prefixes() -> None:
    assert hashline.parse_anchor("42#a7") == (42, "a7")
    assert hashline.parse_anchor("L42#A7:") == (42, "a7")
    with pytest.raises(ValueError):
        hashline.parse_anchor("0#a7")
    with pytest.raises(ValueError):
        hashline.parse_anchor("42#zz")

    assert hashline.parse_anchor_range("42#a7..45#f2") == ((42, "a7"), (45, "f2"))
    assert hashline.parse_anchor_range("L42#a7..L45#f2", strict_prefix=True) == ((42, "a7"), (45, "f2"))
    assert hashline.parse_anchor_range("42#a7..45#f2", strict_prefix=True) is None

    stripped = hashline.strip_hashline_prefixes("L1#a1: alpha\nL2#b2: beta\n")
    assert stripped == "alpha\nbeta\n"
    assert hashline.strip_hashline_prefixes("plain\nL2#b2: beta") == "plain\nL2#b2: beta"


def test_default_mode_read_and_edit_and_schemas_unchanged(worktree, monkeypatch) -> None:
    monkeypatch.delenv("OPENPROGRAM_EDIT_MODE", raising=False)
    target = worktree / "sample.py"
    target.write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")

    out = read_mod.execute(str(target))
    assert "     1\talpha = 1" in out
    assert "L1#" not in out

    # Resident tool schemas must NOT expose opt-in hashline arguments.
    read_props = set(get_tool("read").parameters["properties"].keys())
    edit_props = set(get_tool("edit").parameters["properties"].keys())
    assert "hashline" not in read_props
    assert "edit_mode" not in read_props
    assert {"anchor_start", "anchor_end", "edit_mode"}.isdisjoint(edit_props)


def test_opt_in_env_and_explicit_hashline_read_and_anchor_edit(worktree, monkeypatch) -> None:
    target = worktree / "dup.py"
    target.write_text("return 0\nreturn 0\nreturn 0\n", encoding="utf-8")

    # Read with explicit hashline=True (even while env is unset)
    monkeypatch.delenv("OPENPROGRAM_EDIT_MODE", raising=False)
    hl_read = read_mod.execute(str(target), hashline=True)
    h = hashline.line_hash("return 0")
    assert f"L1#{h}: return 0" in hl_read
    assert f"L2#{h}: return 0" in hl_read
    assert f"L3#{h}: return 0" in hl_read

    # Disambiguate ONLY line 2 using anchor_start/anchor_end!
    res = _run("edit", {
        "file_path": str(target),
        "anchor_start": f"2#{h}",
        "anchor_end": f"2#{h}",
        "new_string": "return 42",
    })
    assert "Edited" in res
    assert "hashline line 2" in res
    assert target.read_text(encoding="utf-8") == "return 0\nreturn 42\nreturn 0\n"

    # Re-reading via OPENPROGRAM_EDIT_MODE=hashline shows updated line 2 hash!
    monkeypatch.setenv("OPENPROGRAM_EDIT_MODE", "hashline")
    hl_read2 = read_mod.execute(str(target))
    h42 = hashline.line_hash("return 42")
    assert f"L2#{h42}: return 42" in hl_read2

    # Edit lines 1..2 via old_string anchor range in hashline mode (and strip echoed prefix!)
    res2 = _run("edit", {
        "file_path": str(target),
        "old_string": f"1#{h}..2#{h42}",
        "new_string": f"L1#{h}: return 10\nL2#{h42}: return 20",
    })
    assert "Edited" in res2
    assert target.read_text(encoding="utf-8") == "return 10\nreturn 20\nreturn 0\n"


def test_hash_anchored_old_string_lines_and_stale_hash_rejection(worktree, monkeypatch) -> None:
    monkeypatch.delenv("OPENPROGRAM_EDIT_MODE", raising=False)
    target = worktree / "calc.py"
    target.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")

    ha = hashline.line_hash("a = 1")
    hb = hashline.line_hash("b = 2")
    bad_hash = "00" if hb != "00" else "ff"

    # Stale hash MUST be refused (no fuzzy fallback, file untouched)!
    stale_res = _run("edit", {
        "file_path": str(target),
        "old_string": f"L1#{ha}: a = 1\nL2#{bad_hash}: b = 2",
        "new_string": "a = 10\nb = 20",
    })
    assert stale_res.startswith("Error:")
    assert "stale hash anchor at line 2" in stale_res
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"

    # Valid hash-anchored lines succeed!
    ok_res = _run("edit", {
        "file_path": str(target),
        "old_string": f"L1#{ha}: a = 1\nL2#{hb}: b = 2",
        "new_string": "a = 10\nb = 20",
    })
    assert "Edited" in ok_res
    assert target.read_text(encoding="utf-8") == "a = 10\nb = 20\nc = 3\n"


def test_hashline_edge_cases_crlf_deletion_and_errors() -> None:
    # CRLF preserved across anchor replacement
    crlf_text = "one\r\ntwo\r\nthree\r\n"
    h2 = hashline.line_hash("two")
    res = hashline.plan_hashline_edit(
        crlf_text,
        anchor_start=f"2#{h2}",
        new_string="TWO",
    )
    assert res.status == "matched"
    assert res.new_text == "one\r\nTWO\r\nthree\r\n"

    # Deletion of anchored line
    del_res = hashline.plan_hashline_edit(crlf_text, anchor_start=f"2#{h2}", new_string="")
    assert del_res.status == "matched"
    assert del_res.new_text == "one\r\nthree\r\n"

    # Out-of-range anchor
    oob = hashline.plan_hashline_edit(crlf_text, anchor_start="99#aa", new_string="x")
    assert oob.status == "stale"
    assert "out of range" in (oob.error or "")

    # Inverted range
    h1 = hashline.line_hash("one")
    inv = hashline.plan_hashline_edit(crlf_text, anchor_start=f"2#{h2}", anchor_end=f"1#{h1}", new_string="x")
    assert inv.status == "invalid"

    # Non-contiguous lines in old_string
    h3 = hashline.line_hash("three")
    non_contig = hashline.plan_hashline_edit(
        crlf_text,
        old_string=f"L1#{h1}: one\nL3#{h3}: three",
        new_string="x",
    )
    assert non_contig.status == "invalid"
    assert "non-contiguous" in (non_contig.error or "")


def test_hashline_empty_line_hash_collision_rejected_while_real_empty_line_matches() -> None:
    empty_hash = hashline.line_hash("")
    assert hashline.line_hash("non_empty_line_598") == empty_hash

    # Explicit empty line "L2#<empty_hash>: " MUST reject a colliding non-empty line!
    for mode_active in (False, True):
        collision_res = hashline.plan_hashline_edit(
            "line1\nnon_empty_line_598\nline3\n",
            old_string=f"L2#{empty_hash}: ",
            new_string="replaced",
            mode_active=mode_active,
        )
        assert collision_res.status == "stale"
        assert "content mismatch at line 2" in (collision_res.error or "")

    # Genuine empty line matches "L2#<empty_hash>: "!
    real_empty = hashline.plan_hashline_edit(
        "line1\n\nline3\n",
        old_string=f"L2#{empty_hash}: ",
        new_string="filled",
        mode_active=True,
    )
    assert real_empty.status == "matched"
    assert real_empty.new_text == "line1\nfilled\nline3\n"

    # Anchor-only "L2#<empty_hash>:" (no space/content) verifies hash only.
    anchor_only = hashline.plan_hashline_edit(
        "line1\nnon_empty_line_598\nline3\n",
        old_string=f"L2#{empty_hash}:",
        new_string="replaced",
        mode_active=True,
    )
    assert anchor_only.status == "matched"
    assert anchor_only.new_text == "line1\nreplaced\nline3\n"
