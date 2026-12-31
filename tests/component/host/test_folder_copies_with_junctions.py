"""Junctions of Windows in the folders that a conversion and an update copy."""
from __future__ import annotations

import os

import pytest

if os.name != "nt":
    pytest.skip("junctions", allow_module_level=True)

import _winapi

from openprogram.host._platform import filesystem


@pytest.fixture
def workspace(tmp_path):
    """Two packages that name each other, as npm makes them in a workspace, and a folder kept elsewhere."""
    root, shared = tmp_path / "workspace", tmp_path / "shared"
    shared.mkdir()
    (shared / "data.txt").write_text("original", encoding="utf-8")
    for name, other in (("a", "b"), ("b", "a")):
        (root / name / "node_modules").mkdir(parents=True)
        (root / name / "index.js").write_text("original", encoding="utf-8")
        _winapi.CreateJunction(str(root / name), str(root / name / "node_modules" / "self"))
    for name, other in (("a", "b"), ("b", "a")):
        _winapi.CreateJunction(str(root / other), str(root / name / "node_modules" / other))
    _winapi.CreateJunction(str(shared), str(root / "shared"))
    return root


def _write_through_every_link(folder):
    for name in ("a/node_modules/b/index.js", "b/node_modules/a/index.js", "shared/data.txt"):
        assert (folder / name).read_text(encoding="utf-8") == "original"
        (folder / name).write_text("changed", encoding="utf-8")


def _originals(folder):
    return {(folder / name).read_text(encoding="utf-8") for name in ("a/index.js", "b/index.js", "shared/data.txt")}


def test_a_converted_conversation_keeps_its_working_folder_whole_and_its_junctions_lead_into_it(workspace, tmp_path):
    from openprogram.operations.convert_records import convert_some
    from tests.support.old_conversations import folder, unpack

    state = unpack(tmp_path / "state", "helpers")
    filesystem.copy_tree(workspace, folder(state, "helpers") / "workdir")
    [converted] = convert_some(state).results
    assert (converted.state, converted.reason) == ("converted", "")
    work = state / "conversations" / "helpers" / "work"
    assert os.path.samefile(work / "a" / "node_modules" / "b", work / "b")
    assert os.path.samefile(work / "shared", tmp_path / "shared")
    _write_through_every_link(work)
    assert _originals(work) == {"changed"}


@pytest.mark.parametrize("copy", ["build", "switch"])
def test_an_update_copies_a_folder_whose_junctions_lead_in_circles(workspace, tmp_path, copy):
    from openprogram.operations.self_update.control import switch
    from openprogram.operations.self_update.versions import build

    (build._clone_tree if copy == "build" else switch._copy_tree)(workspace, tmp_path / "copy")
    assert os.path.samefile(tmp_path / "copy" / "a" / "node_modules" / "b", tmp_path / "copy" / "b")
    assert filesystem.is_directory_link(tmp_path / "copy" / "shared")
