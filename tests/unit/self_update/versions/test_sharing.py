"""Versions share the disk space of files they have in common, and stay independent."""
from __future__ import annotations

import errno
import importlib.util
import os
from pathlib import Path
import random
import shutil
import stat
import zipfile

import pytest

from openprogram.host._platform import filesystem
from openprogram.host._platform import runtime_layout as paths
from openprogram.operations.self_update.versions import retention, sharing, store
from tests.support.sealed_versions import BASE, REPOSITORY, make_layout, make_version, point_at


def _load_restore_tool():
    spec = importlib.util.spec_from_file_location(
        "bootstrap_sharing_restore", REPOSITORY / "scripts/release/bootstrap/restore_version.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


restore_tool = _load_restore_tool()


class Clones:
    """What was cloned, in order, as (source, target)."""

    def __init__(self, clone):
        self._clone = clone
        self.made: list[tuple[Path, Path]] = []

    def __call__(self, source, target):
        done = self._clone(source, target)
        if done:
            self.made.append((Path(source), Path(target)))
        return done


def _stand_in(source, target):
    """What a clone looks like, for a filesystem that has none: content, mode and times."""
    try:
        shutil.copy2(source, target)
    except OSError:
        return False
    return True


@pytest.fixture(params=["real", "stand-in"])
def clones(request, tmp_path, monkeypatch):
    if request.param == "real":
        (tmp_path / "probe").write_bytes(b"probe")
        if not filesystem.clone_file(tmp_path / "probe", tmp_path / "probe-clone"):
            pytest.skip("the temporary folder's filesystem has no clones")
    recorder = Clones(filesystem.clone_file if request.param == "real" else _stand_in)
    monkeypatch.setattr(filesystem, "clone_file", recorder)
    return recorder


@pytest.fixture
def no_clones(monkeypatch):
    monkeypatch.setattr(filesystem, "clone_file", lambda _source, _target: False)


@pytest.fixture
def layout(tmp_path):
    return make_layout(tmp_path / "state" / "runtime")


def _bytes(seed, size=20_000):
    """Content a zip cannot shrink, so entries outweigh the zip's own tables."""
    return random.Random(seed).randbytes(size)


def _tree(root, files):
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(content)
    return root


def _snapshot(directory):
    """Every file's content, mode and time, by path."""
    found = {}
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        if path.is_symlink():
            found[path.relative_to(directory).as_posix()] = os.readlink(path)
        elif path.is_file():
            found[path.relative_to(directory).as_posix()] = (path.read_bytes(), info.st_mode, info.st_mtime_ns)
    return found


def _package(version):
    return paths.site_packages(version, BASE) / "openprogram"


def _zip_content(path):
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        return {entry.filename: (archive.read(entry), entry.external_attr >> 16) for entry in archive.infolist()}


# --- Files ---------------------------------------------------------------------


def test_only_a_file_with_the_same_bytes_at_the_same_path_is_shared(tmp_path, clones):
    earlier = _tree(tmp_path / "earlier", {
        "pkg/same": b"same", "pkg/edited": b"old!", "pkg/longer": b"short", "pkg/empty": b"", "moved-from": b"moved",
    })
    tree = _tree(tmp_path / "tree", {
        "pkg/same": b"same", "pkg/edited": b"new!", "pkg/longer": b"longer", "pkg/empty": b"", "moved-to": b"moved",
    })
    if os.name != "nt":
        (earlier / "link").symlink_to("pkg/same")
        (tree / "link").symlink_to("pkg/same")
        # A link is as long as the path it holds, and opening it reads the file it leads to.
        _tree(tree, {"to": b"hi", "was-link": b"hi"})
        _tree(earlier, {"to": b"??", "now-link": b"hi"})
        (tree / "now-link").symlink_to("to")
        (earlier / "was-link").symlink_to("now-link")
    before = _snapshot(tree)
    assert sharing.share_files(tree, sorted(before), [earlier]) == ["pkg/same"]
    assert _snapshot(tree) == before, "nothing about the version may change, and no working file may stay"
    taken = [source for source, _target in clones.made if source.is_relative_to(earlier)]
    assert taken == [earlier / "pkg/same"], "a file that differs is not worth a clone"


def test_a_shared_file_keeps_its_own_mode_and_time(tmp_path, clones):
    earlier = _tree(tmp_path / "earlier", {"tool": b"#!/bin/sh\n"})
    tree = _tree(tmp_path / "tree", {"tool": b"#!/bin/sh\n"})
    os.utime(earlier / "tool", ns=(1_000_000_000, 1_000_000_000))
    (earlier / "tool").chmod(0o600)
    (tree / "tool").chmod(0o755)
    os.utime(tree / "tool", ns=(2_000_000_000, 1_700_000_000_123_456_000))
    mode = (tree / "tool").stat().st_mode
    assert sharing.share_files(tree, ["tool"], [earlier]) == ["tool"]
    info = (tree / "tool").stat()
    assert info.st_mode == mode and abs(info.st_mtime_ns - 1_700_000_000_123_456_000) < 1000


def test_the_parent_is_asked_first_and_then_the_newest(layout, clones):
    names = [f"2026110{day}T000000Z-aaaaaaaaaaaa" for day in range(1, 5)]
    make_version(layout, names[0], files={"first.py": b"in all\n"})
    for name in names[1:3]:
        make_version(layout, name, files={"first.py": b"in all\n", "later.py": b"since the second\n"})
    clones.made.clear()
    make_version(layout, names[3], files={"first.py": b"in all\n", "later.py": b"since the second\n"},
                 extra={"parent": names[0]})
    sources = {source.name: source for source, _target in clones.made}
    assert sources["first.py"].is_relative_to(layout.version(names[0]))
    assert sources["later.py"].is_relative_to(layout.version(names[2]))


def test_a_version_without_a_parent_shares_too(layout, clones):
    make_version(layout, "v1")
    clones.made.clear()
    make_version(layout, "v2")
    assert "module.py" in {source.name for source, _target in clones.made}


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="file flags are a BSD thing")
def test_a_locked_file_is_not_shared(tmp_path, clones):
    earlier = _tree(tmp_path / "earlier", {"locked": b"content", "open": b"content"})
    tree = _tree(tmp_path / "tree", {"locked": b"content", "open": b"content"})
    os.chflags(earlier / "locked", stat.UF_IMMUTABLE)
    try:
        assert sharing.share_files(tree, ["locked", "open"], [earlier]) == ["open"]
        (tree / "locked").unlink()
    finally:
        os.chflags(earlier / "locked", 0)


def test_a_file_that_cannot_be_cloned_stays_as_it_is(tmp_path, monkeypatch):
    files = {"refused": b"content", "taken": b"content"}
    earlier, tree = _tree(tmp_path / "earlier", files), _tree(tmp_path / "tree", files)
    monkeypatch.setattr(
        filesystem, "clone_file",
        lambda source, target: source != earlier / "refused" and _stand_in(source, target))
    before = _snapshot(tree)
    assert sharing.share_files(tree, ["refused", "taken"], [earlier]) == ["taken"]
    assert _snapshot(tree) == before


def test_a_file_edited_while_it_is_cloned_is_not_taken(tmp_path, monkeypatch):
    files = {"file": b"content"}
    earlier, tree = _tree(tmp_path / "earlier", files), _tree(tmp_path / "tree", files)

    def clone(source, target):
        if source != earlier / "file":
            return _stand_in(source, target)
        source.write_bytes(b"edited!")
        done = _stand_in(source, target)
        source.write_bytes(b"content")
        return done

    monkeypatch.setattr(filesystem, "clone_file", clone)
    assert sharing.share_files(tree, ["file"], [earlier]) == []
    assert (tree / "file").read_bytes() == b"content"


def test_a_clone_that_cannot_be_put_in_place_leaves_the_file(tmp_path, clones, monkeypatch):
    def refuse(_source, _target):
        raise OSError(errno.EACCES, "refused")

    files = {"file": b"content"}
    earlier, tree = _tree(tmp_path / "earlier", files), _tree(tmp_path / "tree", files)
    before = _snapshot(tree)
    monkeypatch.setattr(filesystem, "replace_file", refuse)
    assert sharing.share_files(tree, ["file"], [earlier]) == []
    assert _snapshot(tree) == before


# --- Independence --------------------------------------------------------------


def test_an_edit_in_place_stays_in_the_version_it_was_made_in(layout, clones):
    first = make_version(layout, "v1")
    second = make_version(layout, "v2", extra={"parent": "v1"})
    before = _snapshot(first), _snapshot(second)
    with open(_package(second) / "module.py", "r+b") as stream:
        stream.write(b"VALUE")
    assert _snapshot(first) == before[0] and store.changed_files(first, BASE) == []
    with open(first / "desktop" / "main.js", "r+b") as stream:
        stream.write(b"EXPORTS")
    assert (second / "desktop" / "main.js").read_bytes() == before[1]["desktop/main.js"][0]
    edited = (_package(second) / "module.py").relative_to(second).as_posix()
    assert store.changed_files(second, BASE) == [edited]


def test_a_direct_edit_is_not_passed_on_to_the_next_version(layout, clones):
    first = make_version(layout, "v1")
    module = _package(first) / "module.py"
    sealed = module.stat()
    with open(module, "r+b") as stream:
        stream.write(b"VALUE")
    os.utime(module, ns=(sealed.st_atime_ns, sealed.st_mtime_ns))  # The seal's own check cannot see this one.
    assert store.changed_files(first, BASE) == []
    second = make_version(layout, "v2", extra={"parent": "v1"})
    assert (_package(second) / "module.py").read_bytes() == b"value = 1\n"
    name = module.relative_to(first).as_posix()
    assert _zip_content(second / "pristine.zip")[name][0] == b"value = 1\n"


def test_removing_a_version_leaves_those_that_share_with_it_whole(layout, clones, monkeypatch):
    names = [f"202611{day:02d}T000000Z-aaaaaaaaaaaa" for day in range(1, 9)]
    parent = None
    for index, name in enumerate(names):
        make_version(layout, name, extra={"parent": parent}, frontend=f"<html>{index}</html>\n",
                     files={"data.bin": _bytes("shared"), "own.bin": _bytes(index, 200)})
        parent = name
    point_at(layout, names[-1], last_good=names[-2], last_good_base=BASE)
    monkeypatch.setattr(store, "committed_versions", lambda _layout: set(names))
    kept = {name: _snapshot(layout.version(name)) for name in names[3:]}
    assert retention.run(layout, layout.root.parent).versions == names[2::-1]
    assert {item["id"] for item in store.list_versions(layout)} == set(kept)
    for name, before in kept.items():
        assert _snapshot(layout.version(name)) == before
        assert store.changed_files(layout.version(name), BASE) == []
    # The restore zips went on from zips that are gone now; a restore still works.
    current = layout.version(names[-1])
    (_package(current) / "data.bin").write_bytes(b"edited")
    (_package(current) / "module.py").unlink()
    result = restore_tool.capture(layout.root, names[-1])
    assert len(result["changed"]) == 1 and len(result["removed"]) == 1
    assert (_package(current) / "data.bin").read_bytes() == _bytes("shared")
    assert store.changed_files(current, BASE) == []


def test_the_version_to_roll_back_to_survives_a_wrecked_one(layout, clones):
    good = make_version(layout, "good", files={"data.bin": _bytes(1)})
    bad = make_version(layout, "bad", files={"data.bin": _bytes(1)}, extra={"parent": "good"})
    before = _snapshot(good)
    for path in bad.rglob("*"):
        if path.is_file() and not path.is_symlink():
            with open(path, "r+b") as stream:
                stream.write(b"\0" * path.stat().st_size)
    assert _snapshot(good) == before and store.changed_files(good, BASE) == []
    (_package(good) / "data.bin").write_bytes(b"edited")
    restore_tool.capture(layout.root, "good")
    assert (_package(good) / "data.bin").read_bytes() == _bytes(1)


# --- Without clones ------------------------------------------------------------


def test_without_clones_every_version_is_a_whole_copy(layout, no_clones):
    files = {"data.bin": _bytes(1)}
    first = make_version(layout, "v1", files=files)
    second = make_version(layout, "v2", files={**files, "new.py": b"new\n"}, extra={"parent": "v1"})
    for version in (first, second):
        assert store.changed_files(version, BASE) == []
        assert (_package(version) / "data.bin").read_bytes() == _bytes(1)
    assert not [path for path in second.iterdir() if path.name.startswith("tmp")]
    present = {name for name in store.iter_files(second) if "/_frontend/" not in name}
    assert set(_zip_content(second / "pristine.zip")) == present
    (_package(second) / "data.bin").write_bytes(b"edited")
    restore_tool.capture(layout.root, "v2")
    assert (_package(second) / "data.bin").read_bytes() == _bytes(1)
    assert (_package(first) / "data.bin").read_bytes() == _bytes(1)


def test_without_clones_nothing_is_written_or_compared(tmp_path, monkeypatch):
    """Windows can refuse to remove a file just written, which would fail the update for nothing."""
    files = {"empty": b"", "one": b"content", "two": b"content"}
    earlier, tree = _tree(tmp_path / "earlier", files), _tree(tmp_path / "tree", files)
    present_at_each_try = []

    def refuse(_source, _target):
        present_at_each_try.append(sorted(path.name for path in tree.rglob("*") if path.is_file()))
        return False

    monkeypatch.setattr(filesystem, "clone_file", refuse)
    monkeypatch.setattr(sharing, "_take", lambda *_arguments: pytest.fail("no file can be shared here"))
    assert sharing.share_files(tree, sorted(files), [earlier]) == []
    assert present_at_each_try == [sorted(files)], "one try is enough, and it needs no file of its own"
    assert sorted(path.name for path in tree.iterdir()) == sorted(files)


def test_a_tree_with_nothing_to_share_is_left_alone(tmp_path, clones):
    files = {"empty": b""}
    earlier, tree = _tree(tmp_path / "earlier", files), _tree(tmp_path / "tree", files)
    assert sharing.share_files(tree, ["empty"], [earlier]) == sharing.share_files(tree, [], [earlier]) == []
    assert not clones.made and [path.name for path in tree.iterdir()] == ["empty"]


# --- Zips ----------------------------------------------------------------------


@pytest.fixture
def zipped(tmp_path):
    """An earlier tree, its zip, and the tree of a version made from it."""
    files = {f"file-{index}": _bytes(index) for index in range(8)}
    earlier = _tree(tmp_path / "earlier", files)
    store._write_zip(tmp_path / "earlier.zip", earlier, sorted(files))
    return tmp_path / "earlier.zip", _tree(tmp_path / "tree", files)


def _rezip(zipped):
    earlier, tree = zipped
    target = tree.parent / "new.zip"
    store._write_zip(target, tree, sorted(path.name for path in tree.iterdir()), [earlier])
    assert _zip_content(target) == {
        path.name: (path.read_bytes(), path.stat().st_mode & 0xFFFF) for path in tree.iterdir()
    }
    return target


def _shared_length(one, other):
    """How many bytes two files start with in common."""
    left, right = one.read_bytes(), other.read_bytes()
    return next((index for index, pair in enumerate(zip(left, right)) if pair[0] != pair[1]), min(len(left), len(right)))


def test_a_zip_goes_on_from_the_earlier_one(zipped, clones):
    earlier, tree = zipped
    content = earlier.read_bytes()
    (tree / "file-3").write_bytes(_bytes("changed"))
    (tree / "file-5").unlink()
    (tree / "file-new").write_bytes(_bytes("new"))
    target = _rezip(zipped)
    assert _shared_length(earlier, target) > 8 * 20_000, "every entry of the earlier zip stays where it was"
    assert target.stat().st_size < earlier.stat().st_size + 2 * 20_000 + 2_000
    assert earlier.read_bytes() == content


def test_a_changed_mode_is_a_changed_file(zipped, clones):
    _earlier, tree = zipped
    (tree / "file-0").chmod(0o755)
    _rezip(zipped)


def test_a_damaged_entry_is_written_again(zipped, clones):
    earlier, _tree = zipped
    with zipfile.ZipFile(earlier) as archive:
        offset = archive.getinfo("file-2").header_offset
    with open(earlier, "r+b") as stream:
        stream.seek(offset + 10_000)
        stream.write(b"damage")
    _rezip(zipped)


def test_a_zip_mostly_of_no_use_is_not_gone_on_from(zipped, clones):
    earlier, tree = zipped
    for index in range(5):
        (tree / f"file-{index}").write_bytes(_bytes(f"changed {index}"))
    target = _rezip(zipped)
    assert target.stat().st_size < earlier.stat().st_size + 1_000, "it would have grown by five files"


@pytest.mark.parametrize("content", [b"", b"not a zip", b"PK\x05\x06" + b"\0" * 5])
def test_an_earlier_zip_that_cannot_be_read_is_not_used(zipped, clones, content):
    zipped[0].write_bytes(content)
    _rezip(zipped)


def test_a_zip_is_written_in_full_without_clones(zipped, no_clones):
    earlier, tree = zipped
    (tree / "file-3").unlink()
    assert _rezip(zipped).stat().st_size < earlier.stat().st_size


@pytest.mark.skipif(os.name == "nt", reason="POSIX links")
def test_a_link_is_kept_by_its_target(tmp_path, clones):
    files = {f"file-{index}": _bytes(index) for index in range(4)}
    earlier, tree = _tree(tmp_path / "earlier", files), _tree(tmp_path / "tree", files)
    for root, moved in ((earlier, "file-1"), (tree, "file-2")):
        (root / "same").symlink_to("file-0")
        (root / "moved").symlink_to(moved)
    names = sorted(path.name for path in tree.iterdir())
    store._write_zip(tmp_path / "earlier.zip", earlier, names)
    store._write_zip(tmp_path / "new.zip", tree, names, [tmp_path / "earlier.zip"])
    content = _zip_content(tmp_path / "new.zip")
    assert content["same"][0] == b"file-0" and content["moved"][0] == b"file-2"
    assert stat.S_ISLNK(content["same"][1]) and len(content) == len(names)


def test_a_new_web_bundle_goes_on_from_the_parents(layout, clones):
    make_version(layout, "v1", frontend="one" * 5000)
    clones.made.clear()
    make_version(layout, "v2", frontend="two" * 5000, extra={"parent": "v1"})
    first = layout.frontends / f"{store.read_manifest(layout, 'v1')['frontend_sha']}.zip"
    assert first in [source for source, _target in clones.made]
    assert len(list(layout.frontends.iterdir())) == 2
