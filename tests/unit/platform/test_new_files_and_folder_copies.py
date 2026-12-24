"""Publishing a new file without hard links, copying folders that hold junctions, and web media types."""
from __future__ import annotations

import ctypes
import mimetypes
import os
import struct
import sys
import time
import types

import pytest

from openprogram.host._platform import filesystem

windows = pytest.mark.skipif(os.name != "nt", reason="Windows file systems")


@pytest.fixture(params=["hard links", "none, as on exFAT"])
def drive(request, monkeypatch):
    if request.param == "hard links":
        return
    if os.name != "nt":
        pytest.skip("only Windows publishes without a hard link")

    def refuse(*_args, **_kwargs):
        raise OSError(22, "Incorrect function", None, 1)

    monkeypatch.setattr(os, "link", refuse)


def test_a_new_file_is_moved_into_place_and_overwrites_nothing(tmp_path, drive):
    draft, target = tmp_path / "draft", tmp_path / "target.txt"
    draft.write_bytes(b"first")
    filesystem.publish_new_file(draft, target)
    assert target.read_bytes() == b"first" and os.listdir(tmp_path) == ["target.txt"]
    draft.write_bytes(b"second")
    with pytest.raises(FileExistsError):
        filesystem.publish_new_file(draft, target)
    assert target.read_bytes() == b"first" and draft.read_bytes() == b"second"


def test_a_read_only_file_is_moved_into_place(tmp_path):
    """Windows deletes no name of a read-only file, so the file must not get a second one."""
    draft, target = tmp_path / "draft", tmp_path / "target.txt"
    draft.write_bytes(b"text")
    draft.chmod(0o444)
    try:
        filesystem.publish_new_file(draft, target)
        assert os.listdir(tmp_path) == ["target.txt"] and not target.stat().st_mode & 0o200
    finally:
        for left in tmp_path.iterdir():
            left.chmod(0o600)


def test_a_read_only_file_is_removed_only_when_that_is_asked(tmp_path):
    path = tmp_path / "a.txt"
    path.touch()
    path.chmod(0o444)
    if os.name == "nt":
        with pytest.raises(PermissionError):
            filesystem.remove_file(path)
        assert path.exists() and not path.stat().st_mode & 0o200
    filesystem.remove_file(path, read_only=True)
    filesystem.remove_file(path, read_only=True)  # A file that is not there is no error.
    assert os.listdir(tmp_path) == []


def test_state_files_are_made_on_every_drive(tmp_path, drive, monkeypatch):
    from openprogram.interfaces.mcp_server import auth
    from openprogram.models.gateway import self_proof
    from openprogram.runtime.permissions import authority

    owner = tmp_path / "owner.json"
    monkeypatch.setattr(authority, "_owner_path", lambda: owner)
    monkeypatch.setattr(authority, "_owner_cache", {})
    assert authority.owner_principal_id() == authority._read_owner(owner)
    monkeypatch.setattr(self_proof, "secret_path", lambda: tmp_path / "self-secret")
    monkeypatch.setattr(self_proof, "_secret", ("", None))
    assert self_proof.secret() == self_proof._read(tmp_path / "self-secret") is not None
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    token = auth.create_token(private / "token")
    assert (private / "token").read_text(encoding="ascii") == token and os.listdir(private) == ["token"]
    with pytest.raises(auth.MCPTokenError):
        auth.create_token(private / "token")
    assert sorted(os.listdir(tmp_path)) == ["owner.json", "private", "self-secret"]


def test_the_write_tool_makes_a_new_file_on_every_drive(tmp_path, drive, monkeypatch):
    from openprogram.runtime.permissions.approvals import file_state

    target = str(tmp_path / "new.txt")
    monkeypatch.setattr(file_state, "current_files", dict)
    file_state.write_checked_atomic(target, b"text", expected_state=file_state.fingerprint(target), source_state={})
    assert os.listdir(tmp_path) == ["new.txt"] and (tmp_path / "new.txt").read_bytes() == b"text"


@windows
def test_a_folder_copy_keeps_junctions_as_junctions(tmp_path):
    import _winapi

    packages = tmp_path / "packages"
    for name in ("a", "b"):
        (packages / name / "node_modules").mkdir(parents=True)
        (packages / name / "index.js").write_text(name, encoding="utf-8")
    _winapi.CreateJunction(str(packages / "b"), str(packages / "a" / "node_modules" / "b"))
    _winapi.CreateJunction(str(packages / "a"), str(packages / "b" / "node_modules" / "a"))
    (packages / "gone").mkdir()
    _winapi.CreateJunction(str(packages / "gone"), str(packages / "a" / "dangling"))
    (packages / "gone").rmdir()

    copy = tmp_path / "copy"
    filesystem.copy_tree(packages, copy)
    link = copy / "a" / "node_modules" / "b"
    assert filesystem.is_directory_link(link) and os.path.samefile(link, copy / "b")
    (link / "index.js").write_text("changed", encoding="utf-8")
    assert (copy / "b" / "index.js").read_text(encoding="utf-8") == "changed"
    assert (packages / "b" / "index.js").read_text(encoding="utf-8") == "b"
    assert filesystem.plain_path(os.readlink(copy / "a" / "dangling")) == str(copy / "gone")


@windows
def test_where_the_junctions_of_a_folder_copy_lead(tmp_path):
    """Into the copy where they led into the folder, by any spelling, and else where they led."""
    import _winapi

    source, copy, other = tmp_path / "Project", tmp_path / "copy", tmp_path / "Project-other"
    (source / "packages" / "a").mkdir(parents=True)
    (other / "x").mkdir(parents=True)
    junctions = {  # The folder a junction leads to, and the one that its copy leads to.
        "current": (source / "packages", copy / "packages"),
        "again": (source / "current", copy / "current"),
        "a": (source / "current" / "a", copy / "current" / "a"),
        "whole": (source, copy),
        "upper": (str(source / "packages").upper(), copy / "packages"),
        "out": (other, other),
        "through": (source / "out" / "x", copy / "out" / "x"),
    }
    for name, (folder, _) in junctions.items():
        _winapi.CreateJunction(str(folder), str(source / name))
    filesystem.copy_tree(source, copy)
    for name, (_, folder) in junctions.items():
        assert os.path.normcase(filesystem.plain_path(os.readlink(copy / name))) == os.path.normcase(folder), name

    _winapi.CreateJunction(str(source), str(tmp_path / "alias"))
    filesystem.copy_tree(tmp_path / "alias", tmp_path / "second")
    assert os.path.samefile(tmp_path / "second" / "current", tmp_path / "second" / "packages")


@windows
def test_an_independent_folder_copy_holds_what_its_links_name(tmp_path, monkeypatch):
    """Nothing in it leads out, and links that lead in circles end."""
    import _winapi

    source, copy, final = tmp_path / "work" / "project", tmp_path / "work" / "copy", tmp_path / "final"
    outside = tmp_path / "outside"
    for folder in (source / "src", outside / "deep"):
        folder.mkdir(parents=True)
        (folder / "a.txt").write_text("original", encoding="utf-8")
    for link, folder in {
        source / "inner": source / "src", source / "self": source, source / "out": outside,
        source / "deep": outside / "deep", outside / "back": source, outside / "round": outside,
        source / "above": tmp_path / "work", source / "gone": tmp_path / "missing",
    }.items():
        filesystem._make_junction(str(folder), link)
    # A symbolic link that names its folder by an absolute path, as Developer Mode allows.
    real_islink = os.path.islink
    monkeypatch.setattr(os.path, "islink", lambda path: os.fspath(path).endswith("inner") or real_islink(path))

    filesystem.copy_tree(source, copy, moved_to=final, independent=True)
    monkeypatch.undo()
    os.rename(copy, final)
    links = [os.path.join(folder, name) for folder, _, _ in filesystem.walk(final) for name in os.listdir(folder)
             if filesystem.is_directory_link(os.path.join(folder, name))]
    assert links and all(
        filesystem.plain_path(os.readlink(link)).lower().startswith(str(final).lower()) for link in links)
    for name in ("inner", "out/deep", "deep", "self/src", "out/back/src", "above/project/src"):
        (final / name / "a.txt").write_text("changed", encoding="utf-8")
    assert not os.path.lexists(final / "gone") and not (final / "above" / "copy").exists()
    assert {path.read_text(encoding="utf-8") for path in (source / "src" / "a.txt", outside / "deep" / "a.txt")} == {
        "original"}


@windows
def test_walking_a_folder_enters_no_junction(tmp_path):
    import _winapi

    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "file").write_text("x", encoding="utf-8")
    _winapi.CreateJunction(str(tmp_path / "a"), str(tmp_path / "a" / "b" / "loop"))
    assert [(str(folder), *names) for folder, *names in filesystem.walk(tmp_path)] == [
        (str(tmp_path), ["a"], []), (str(tmp_path / "a"), ["b"], []), (str(tmp_path / "a" / "b"), [], ["file"])]


@windows
def test_junctions_past_the_path_limit_are_copied(tmp_path):
    folder = filesystem.deep_directory(tmp_path / "source").joinpath(*["nested-folder"] * 20)
    (folder / "x").mkdir(parents=True)
    (folder / "x" / "a.txt").write_text("text", encoding="utf-8")
    filesystem._make_junction(filesystem.plain_path(folder / "x"), folder / "link")
    filesystem.copy_tree(tmp_path / "source", tmp_path / "copy")
    link = filesystem.deep_directory(tmp_path / "copy").joinpath(*["nested-folder"] * 20, "link")
    assert filesystem.is_directory_link(link) and (link / "a.txt").read_text(encoding="utf-8") == "text"
    assert os.path.samefile(link, link.parent / "x")


@windows
def test_web_files_keep_their_types_whatever_the_registry_says():
    names = ("main.js", "m.mjs", "a.css", "a.json", "a.svg", "a.wasm", "index.html", "a.woff2")
    try:
        for name in names:  # What reading such registry values leaves behind.
            mimetypes.add_type("text/plain", os.path.splitext(name)[1])
        filesystem.register_web_media_types()
        found = [mimetypes.guess_type(name)[0] for name in names]
    finally:
        mimetypes.init()
        filesystem.register_web_media_types()
    assert found == ["text/javascript", "text/javascript", "text/css", "application/json", "image/svg+xml",
                     "application/wasm", "text/html", "font/woff2"]


def test_a_folder_is_discarded_while_another_call_deletes_the_shared_one(tmp_path, monkeypatch):
    removed = tmp_path / ".removed"
    folder = tmp_path / "group"
    folder.mkdir()
    (folder / "file").touch()
    move, moves = filesystem.move_folder, []

    def after_another_cleanup(*args, **kwargs):
        moves.append(args)
        if len(moves) < 3:
            filesystem.delete_discarded(removed)
            assert not removed.exists()
        move(*args, **kwargs)

    monkeypatch.setattr(filesystem, "move_folder", after_another_cleanup)
    filesystem.discard_folder(folder, removed)
    assert len(moves) == 3 and os.listdir(tmp_path) == []
    # A folder that is not there is an error at once, not a reason to wait.
    with pytest.raises(FileNotFoundError):
        filesystem.discard_folder(folder, removed)
    assert len(moves) == 4 and os.listdir(tmp_path) == []


def test_a_file_was_made_when_it_was_written_whatever_its_last_change_says(tmp_path):
    path = tmp_path / "file"
    earlier = time.time_ns()
    path.write_text("text")
    if sys.platform != "darwin":    # macOS sets when a file was made with an earlier last change.
        os.utime(path, (1, 1))
    made = filesystem.made_ns(path, os.lstat(path))
    if made is None:
        pytest.skip("this system does not say when a file was made")
    tick = 2 * 10**9    # The clock of a file system is coarser.
    assert earlier - tick <= made <= time.time_ns() + tick


@pytest.mark.parametrize("filled,inode,answered,made", [
    (0x800, 7, 0, 1_700_000_000_000_000_009), (0x7ff, 7, 0, None), (0x800, 8, 0, None), (0x800, 7, -1, None)])
def test_linux_says_when_a_file_was_made_through_statx(monkeypatch, filled, inode, answered, made):
    """None where the file system records no such time, another file is there by now, or the call fails."""
    def statx(_folder, _path, _flags, _mask, answer):
        struct.pack_into("=I", answer, 0, filled)
        struct.pack_into("=Q", answer, 32, inode)
        struct.pack_into("=qI", answer, 80, 1_700_000_000, 9)
        return answered

    monkeypatch.setattr(ctypes, "CDLL", lambda _name: types.SimpleNamespace(statx=statx))
    monkeypatch.setattr(sys, "platform", "linux")
    assert filesystem.made_ns("file", types.SimpleNamespace(st_ino=7)) == made
