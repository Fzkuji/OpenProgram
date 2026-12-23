"""The file tools on paths past Windows' limit, UTF-16 text and names Windows changes."""
from __future__ import annotations

import codecs
import importlib
import os
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import deep_directory
from openprogram.host._platform.ripgrep import ripgrep
from openprogram.programs.tools.files.apply_patch import execute as apply_patch
from openprogram.programs.tools.files.edit import edit
from openprogram.programs.tools.files.glob import glob_tool
from openprogram.programs.tools.files.grep import grep
from openprogram.programs.tools.files.list import list_dir
from openprogram.programs.tools.files.read import execute as read_file
from openprogram.programs.tools.files.write import execute as write_file

windows = pytest.mark.skipif(os.name != "nt", reason="Windows file names and path limit")


def _call(tool, **arguments):
    """A registered tool's text answer, through the function the tool runs."""
    import asyncio

    result = asyncio.run(tool.execute("call", arguments, None, None))
    return "".join(block.text for block in result.content)


@pytest.fixture
def deep(tmp_path) -> Path:
    """A folder whose files have paths of more than 260 characters."""
    folder = tmp_path / "project"
    while len(str(folder)) < 270:
        folder = folder / "nested-folder"
    deep_directory(folder).mkdir(parents=True)
    return folder


def _hide_rg(monkeypatch) -> None:
    """The search tools find no ripgrep, neither the computer's nor the bundled one."""
    for name in ("grep", "glob"):
        monkeypatch.setattr(importlib.import_module(f"openprogram.programs.tools.files.{name}"), "ripgrep", lambda: None)


@pytest.fixture(params=["with rg", "without rg"])
def search_program(request, monkeypatch):
    if request.param == "without rg":
        _hide_rg(monkeypatch)
    elif ripgrep() is None:
        pytest.skip("rg is not installed")


def test_a_file_past_the_limit_is_written_read_and_edited(deep):
    target = deep / "new" / "file.py"
    assert write_file(str(target), "one\ntwo\n") == f"Wrote 8 bytes to {target}"
    assert (deep_directory(deep) / "new" / "file.py").read_text() == "one\ntwo\n"
    page = read_file(str(target))
    assert page.startswith(f"# {target} (lines 1-2 of 2)") and "\\\\?\\" not in page
    assert _call(edit, file_path=str(target), old_string="two", new_string="three").startswith(f"Edited {target}")
    assert "three" in read_file(str(target))
    assert _call(list_dir, path=str(deep / "new")).startswith("file.py")


def test_a_cached_read_past_the_limit_ends_when_another_program_changes_the_file(deep):
    from openprogram.runtime.agent.loop.tool_cache import SessionToolResultCache

    target, cache = deep / "a.txt", SessionToolResultCache()
    write_file(file_path=str(target), content="one\n")
    cache.put("s", "read", {"file_path": str(target)}, "one")
    assert cache.get("s", "read", {"file_path": str(target)}) == "one"
    (deep_directory(deep) / "a.txt").write_text("another length\n", encoding="utf-8")
    assert cache.get("s", "read", {"file_path": str(target)}) is None


def test_a_patch_adds_updates_moves_and_deletes_past_the_limit(deep):
    first, second = deep / "a.py", deep / "b" / "c.py"
    native = deep_directory(deep)

    def patch(*lines):
        return apply_patch(patch="\n".join(["*** Begin Patch", *lines, "*** End Patch"]))

    assert "Added" in patch(f"*** Add File: {first}", "+one", "+two")
    assert "Updated" in patch(f"*** Update File: {first}", "@@", " one", "-two", "+three")
    assert "Moved" in patch(f"*** Update File: {first}", f"*** Move to: {second}")
    assert (native / "b" / "c.py").read_text() == "one\nthree\n" and not (native / "a.py").exists()
    assert "Deleted" in patch(f"*** Delete File: {second}")
    assert not (native / "b" / "c.py").exists()


def test_searches_find_a_file_past_the_limit(deep, tmp_path, search_program):
    target = deep / "found.py"
    (deep_directory(deep) / "found.py").write_text("needle here\n")
    for root in (tmp_path / "project", deep):
        assert str(target) in _call(glob_tool, pattern="**/found.py", path=str(root)).splitlines()
        assert _call(grep, pattern="needle", path=str(root)) == str(target)
        assert _call(grep, pattern="needle", path=str(root), output_mode="content") == f"{target}:1:needle here"


@pytest.mark.parametrize("mark, encoding", [
    (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"), (codecs.BOM_UTF32_LE, "utf-32-le"),
])
def test_text_with_a_wide_byte_order_mark_is_read_as_text(tmp_path, monkeypatch, mark, encoding):
    target = tmp_path / "export.reg"
    target.write_bytes(mark + "first line\r\n第二行 needle\r\n".encode(encoding))
    page = read_file(str(target))
    assert "(lines 1-2 of 2)" in page
    assert "     1\tfirst line\n     2\t第二行 needle" in page
    if encoding.startswith("utf-16"):
        _hide_rg(monkeypatch)
        assert _call(grep, pattern="needle", path=str(tmp_path), output_mode="count") == f"{target}:1"


def test_a_binary_file_that_starts_like_a_byte_order_mark_stays_binary(tmp_path):
    target = tmp_path / "data.bin"
    target.write_bytes(codecs.BOM_UTF16_LE + b"\x00\xd8\x00\x00" * 100)  # An unpaired surrogate.
    assert "(binary, 402 bytes" in read_file(str(target))


def test_text_in_an_unknown_encoding_is_said_to_be_undecodable(tmp_path, monkeypatch):
    from openprogram.state.files import text_encoding

    monkeypatch.setattr(text_encoding, "_FALLBACK", "utf-8")  # As outside Windows, which has a code page.
    target, own = tmp_path / "gbk.txt", tmp_path / "own.txt"
    target.write_bytes("编码\nplain\n".encode("gbk"))
    own.write_text("the character \ufffd itself\n", encoding="utf-8")
    assert "not valid UTF-8 and states no encoding" in read_file(str(target)).splitlines()[0]
    assert "not valid UTF-8" not in read_file(str(own))


@windows
@pytest.mark.parametrize("name", ["note:1.md", "trail.", "NUL"])
def test_a_name_windows_would_change_is_refused(tmp_path, name):
    answer = write_file(f"{tmp_path}\\{name}", "content")
    assert answer.startswith("Error: invalid file name")
    patch = f"*** Begin Patch\n*** Add File: {tmp_path}\\{name}\n+content\n*** End Patch"
    assert "Error: invalid file name" in apply_patch(patch=patch)
    assert os.listdir(tmp_path) == []
