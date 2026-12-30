"""Unit tests for apply_patch @@ <context_anchor> disambiguation, blank-line hunks, and 0-byte Add File."""
from __future__ import annotations

import pytest

from openprogram.programs.tools.files.apply_patch import _add_content, execute as apply_patch_execute


@pytest.fixture
def worktree(tmp_path):
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    token = set_worktree(str(tmp_path))
    try:
        yield tmp_path
    finally:
        reset_worktree(token)


def test_single_anchor_disambiguates_repeated_hunk(worktree):
    target = worktree / "funcs.py"
    target.write_text(
        "def alpha():\n"
        "    x = 1\n"
        "    return x\n"
        "\n"
        "def beta():\n"
        "    x = 1\n"
        "    return x\n",
        encoding="utf-8",
    )

    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@ def beta():\n"
        "     x = 1\n"
        "-    return x\n"
        "+    return x + 10\n"
        "*** End Patch\n"
    )
    out = apply_patch_execute(patch)
    assert out.startswith("Updated"), out
    assert target.read_text(encoding="utf-8") == (
        "def alpha():\n"
        "    x = 1\n"
        "    return x\n"
        "\n"
        "def beta():\n"
        "    x = 1\n"
        "    return x + 10\n"
    )


def test_stacked_anchors_disambiguate_first_and_last_nested_methods(worktree):
    target = worktree / "classes.py"
    target.write_text(
        "class Alpha:\n"
        "    def run(self):\n"
        "        status = 200\n"
        "        return status\n"
        "    def stop(self):\n"
        "        status = 200\n"
        "        return status\n"
        "\n"
        "class Beta:\n"
        "    def run(self):\n"
        "        status = 200\n"
        "        return status\n"
        "    def stop(self):\n"
        "        status = 200\n"
        "        return status\n",
        encoding="utf-8",
    )

    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@ class Alpha:\n"
        "@@     def run(self):\n"
        "         status = 200\n"
        "-        return status\n"
        "+        return 201\n"
        "@@ class Beta:\n"
        "@@     def stop(self):\n"
        "         status = 200\n"
        "-        return status\n"
        "+        return 204\n"
        "*** End Patch\n"
    )
    out = apply_patch_execute(patch)
    assert out.startswith("Updated") and "(2 hunks)" in out, out
    assert target.read_text(encoding="utf-8") == (
        "class Alpha:\n"
        "    def run(self):\n"
        "        status = 200\n"
        "        return 201\n"
        "    def stop(self):\n"
        "        status = 200\n"
        "        return status\n"
        "\n"
        "class Beta:\n"
        "    def run(self):\n"
        "        status = 200\n"
        "        return status\n"
        "    def stop(self):\n"
        "        status = 200\n"
        "        return 204\n"
    )


def test_anchor_disambiguates_brace_block_and_unified_header_syntax(worktree):
    target = worktree / "service.ts"
    target.write_text(
        "export function first() {\n"
        "  const v = 1;\n"
        "  return v;\n"
        "}\n"
        "export function second() {\n"
        "  const v = 1;\n"
        "  return v;\n"
        "}\n",
        encoding="utf-8",
    )
    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@ -1,4 +1,4 @@ export function first()\n"
        "   const v = 1;\n"
        "-  return v;\n"
        "+  return v + 1;\n"
        "*** End Patch\n"
    )
    out = apply_patch_execute(patch)
    assert out.startswith("Updated"), out
    assert "return v + 1;" in target.read_text(encoding="utf-8").splitlines()[2]
    assert "return v;" in target.read_text(encoding="utf-8").splitlines()[6]


def test_ambiguous_within_anchor_still_refuses(worktree):
    target = worktree / "dup.py"
    original = (
        "class Beta:\n"
        "    def run(self):\n"
        "        return 1\n"
        "    def stop(self):\n"
        "        return 1\n"
    )
    target.write_text(original, encoding="utf-8")

    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@ class Beta:\n"
        "-        return 1\n"
        "+        return 2\n"
        "*** End Patch\n"
    )
    out = apply_patch_execute(patch)
    assert "matches 2 locations" in out
    assert target.read_text(encoding="utf-8") == original


def test_single_blank_line_hunk_is_accepted(worktree):
    target = worktree / "blank.py"
    target.write_text("a = 1\n\nb = 2\n", encoding="utf-8")

    # Replace single blank line with a statement.
    patch_replace = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@\n"
        "-\n"
        "+mid = 0\n"
        "*** End Patch\n"
    )
    out = apply_patch_execute(patch_replace)
    assert out.startswith("Updated"), out
    assert target.read_text(encoding="utf-8") == "a = 1\nmid = 0\nb = 2\n"

    # Insert below a single blank-line context.
    target.write_text("a = 1\n\nb = 2\n", encoding="utf-8")
    patch_ctx = (
        "*** Begin Patch\n"
        f"*** Update File: {target}\n"
        "@@\n"
        " \n"
        "+mid = 9\n"
        "*** End Patch\n"
    )
    out2 = apply_patch_execute(patch_ctx)
    assert out2.startswith("Updated"), out2
    assert target.read_text(encoding="utf-8") == "a = 1\n\nmid = 9\nb = 2\n"


def test_add_empty_file_writes_zero_bytes(worktree):
    assert _add_content([]) == ""
    assert _add_content(["+"]) == "\n"

    empty_init = worktree / "__init__.py"
    patch = (
        "*** Begin Patch\n"
        f"*** Add File: {empty_init}\n"
        "*** End Patch\n"
    )
    out = apply_patch_execute(patch)
    assert out.startswith("Added"), out
    assert empty_init.is_file()
    assert empty_init.read_bytes() == b""
