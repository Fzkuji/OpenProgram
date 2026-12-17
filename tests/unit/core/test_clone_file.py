"""A clone shares its source's disk space, and nothing written to one reaches the other.

The real clones run where the temporary folder's filesystem has them (APFS;
Btrfs or XFS on Linux). Linux's ioctl and the platforms without clones are
named through the seam's own ``_sys``; those cases were not run there.
"""
from __future__ import annotations

import errno
import os
import sys
from types import SimpleNamespace

import pytest

from openprogram.host._platform import filesystem


@pytest.fixture
def real_clones(tmp_path):
    (tmp_path / "probe").write_bytes(b"probe")
    if not filesystem.clone_file(tmp_path / "probe", tmp_path / "probe-clone"):
        pytest.skip("the temporary folder's filesystem has no clones")


def _linux(monkeypatch, ioctl):
    monkeypatch.setattr(filesystem, "_sys", SimpleNamespace(platform="linux"))
    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=ioctl))


def test_an_edit_in_place_reaches_only_the_file_it_was_made_to(tmp_path, real_clones):
    source, clone = tmp_path / "source", tmp_path / "clone"
    source.write_bytes(b"a" * 100_000)
    assert filesystem.clone_file(source, clone)
    assert clone.read_bytes() == b"a" * 100_000
    with open(clone, "r+b") as stream:
        stream.write(b"clone")
    assert source.read_bytes() == b"a" * 100_000
    with open(source, "r+b") as stream:
        stream.seek(50_000)
        stream.write(b"source")
    assert clone.read_bytes() == b"clone" + b"a" * 99_995


def test_a_clone_outlives_its_source(tmp_path, real_clones):
    source, clone = tmp_path / "source", tmp_path / "clone"
    source.write_bytes(os.urandom(100_000))
    content = source.read_bytes()
    assert filesystem.clone_file(source, clone)
    source.unlink()
    assert clone.read_bytes() == content


def test_a_missing_source_leaves_nothing(tmp_path):
    assert filesystem.clone_file(tmp_path / "missing", tmp_path / "clone") is False
    assert not (tmp_path / "clone").exists()


def test_linux_clones_with_one_ioctl(tmp_path, monkeypatch):
    def ioctl(target, request, source):
        assert request == 0x40049409
        os.write(target, os.read(source, 100))

    _linux(monkeypatch, ioctl)
    (tmp_path / "source").write_bytes(b"content")
    assert filesystem.clone_file(tmp_path / "source", tmp_path / "clone") is True
    assert (tmp_path / "clone").read_bytes() == b"content"


@pytest.mark.parametrize("code", [errno.EOPNOTSUPP, errno.EXDEV, errno.EINVAL])
def test_linux_without_clones_leaves_nothing(tmp_path, monkeypatch, code):
    def ioctl(*_arguments):
        raise OSError(code, os.strerror(code))

    _linux(monkeypatch, ioctl)
    (tmp_path / "source").write_bytes(b"content")
    assert filesystem.clone_file(tmp_path / "source", tmp_path / "clone") is False
    assert [path.name for path in tmp_path.iterdir()] == ["source"]


def test_windows_has_no_clones(tmp_path, monkeypatch):
    monkeypatch.setattr(filesystem, "_sys", SimpleNamespace(platform="win32"))
    (tmp_path / "source").write_bytes(b"content")
    assert filesystem.clone_file(tmp_path / "source", tmp_path / "clone") is False
    assert [path.name for path in tmp_path.iterdir()] == ["source"]
