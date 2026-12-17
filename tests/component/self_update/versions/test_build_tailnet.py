"""The embedded Tailscale sidecar: one copy in each base, and a version's own where the base cannot serve it."""
import os
from pathlib import Path
import sys

import pytest

from openprogram.host._platform import filesystem
from openprogram.host.security import remote_access
from openprogram.operations.self_update.versions import build as builder
from tests.support.sealed_versions import BASE, REPOSITORY

NAME = "openprogram-tailnet" + (".exe" if os.name == "nt" else "")
OTHER_CHANGE, SIDECAR_CHANGE = ["openprogram/x.py"], ["apps/tailnet/main.go"]


@pytest.fixture
def worktree(tmp_path):
    root = tmp_path / "worktree"
    script = root / "scripts" / "release" / "build-tailnet.py"
    script.parent.mkdir(parents=True)
    # Stands in for the Go build: writes this machine's binary where the real one does.
    script.write_text(
        "from pathlib import Path\n"
        "out = Path(__file__).resolve().parents[2] / 'apps' / 'tailnet' / 'dist' / 'here-arch' / "
        f"{NAME!r}\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_bytes(b'built')\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def with_go(tmp_path):
    bin_dir = tmp_path / "gobin"
    bin_dir.mkdir()
    go = bin_dir / ("go.exe" if os.name == "nt" else "go")
    go.write_text("#!/bin/sh\n", encoding="utf-8")
    go.chmod(0o755)
    return {"PATH": str(bin_dir)}


WITHOUT_GO = {"PATH": ""}


def _folder(path: Path, sidecar: bytes | None = None) -> Path:
    (path / "bin").mkdir(parents=True)
    if sidecar is not None:
        (path / "bin" / NAME).write_bytes(sidecar)
    return path


def _sidecar(folder: Path) -> bytes | None:
    """The folder's sidecar, if it has one; nothing else may be left beside it."""
    found = [path.name for path in folder.glob("bin/*")]
    assert found in ([], [NAME])
    return (folder / "bin" / NAME).read_bytes() if found else None


@pytest.fixture
def stage(tmp_path, worktree):
    """Stage the sidecar and say what the version's and the base's ``bin/`` then hold."""
    def run(base, parent=(), changed=OTHER_CHANGE, environment=WITHOUT_GO, shared=True):
        staging = tmp_path / "staging"
        builder._stage_tailnet(worktree, staging, base, parent, changed, environment, shared=shared)
        return _sidecar(staging), _sidecar(base)
    return run


def test_a_base_that_has_the_sidecar_serves_the_version(tmp_path, stage, with_go):
    base, parent = _folder(tmp_path / "base", b"in base"), _folder(tmp_path / "parent", b"parent's")
    # A changed sidecar changes the base's id, so what this base holds was built from it.
    for changed in (OTHER_CHANGE, SIDECAR_CHANGE, None):
        assert stage(base, (parent,), changed, with_go) == (None, b"in base")


def test_a_base_without_it_gets_the_parents_once(tmp_path, stage, with_go):
    base, seed = _folder(tmp_path / "base"), _folder(tmp_path / "seed", b"from the App")
    assert stage(base, (seed, base), environment=with_go) == (None, b"from the App")
    (seed / "bin" / NAME).unlink()
    assert stage(base, (seed, base), environment=with_go) == (None, b"from the App")


def test_a_new_base_gets_it_from_the_base_before(tmp_path, stage, with_go):
    parent, before = _folder(tmp_path / "parent"), _folder(tmp_path / "before", b"in the base before")
    assert stage(_folder(tmp_path / "base"), (parent, before), environment=with_go) == (None, b"in the base before")


def test_a_changed_sidecar_is_built_into_its_new_base(tmp_path, stage, with_go):
    parent = _folder(tmp_path / "parent", b"parent's")
    assert stage(_folder(tmp_path / "base"), (parent,), SIDECAR_CHANGE, with_go) == (None, b"built")


def test_without_go_a_changed_sidecar_falls_back_to_the_parents_in_this_version_alone(tmp_path, stage):
    parent = _folder(tmp_path / "parent", b"older")
    assert stage(_folder(tmp_path / "base"), (parent,), SIDECAR_CHANGE) == (b"older", None)


def test_with_none_at_hand_the_version_simply_has_none(tmp_path, stage):
    assert stage(_folder(tmp_path / "base"), (_folder(tmp_path / "parent"),)) == (None, None)


def test_a_version_the_base_cannot_serve_has_its_own(tmp_path, stage, with_go):
    """A build without a parent, packed for other machines, or a commit that looks only in its version."""
    assert stage(_folder(tmp_path / "base", b"in base"), shared=False) == (b"in base", b"in base")
    assert stage(_folder(tmp_path / "empty"), changed=None, environment=with_go, shared=False) == (b"built", None)


def test_a_base_that_cannot_be_written_to_leaves_the_version_its_own(tmp_path, stage, monkeypatch):
    base, parent = _folder(tmp_path / "base"), _folder(tmp_path / "parent", b"parent's")
    replace = filesystem.replace_file

    def refuse(source, target, **options):
        if Path(target).is_relative_to(base):
            raise PermissionError(13, "Permission denied", str(target))
        replace(source, target, **options)

    monkeypatch.setattr(filesystem, "replace_file", refuse)
    assert stage(base, (parent,)) == (b"parent's", None)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no executable bit")
def test_the_sidecar_can_be_run_wherever_it_is_put(tmp_path, stage):
    base, parent = _folder(tmp_path / "base"), _folder(tmp_path / "parent", b"parent's")
    stage(base, (parent,))
    stage(base, shared=False)
    for folder in (base, tmp_path / "staging"):
        assert (folder / "bin" / NAME).stat().st_mode & 0o777 == 0o755


@pytest.fixture
def store_install(tmp_path, monkeypatch):
    """This process as the Python of a sealed version on a base."""
    base, version = tmp_path / "bases" / BASE, tmp_path / "versions" / "v1"
    _folder(base)
    _folder(version)
    monkeypatch.delenv("OPENPROGRAM_TAILNET_BIN", raising=False)
    monkeypatch.setattr(remote_access, "_runtime_roots", lambda: [])
    monkeypatch.setattr(sys, "prefix", str(version / "venv"))
    monkeypatch.setattr(sys, "base_prefix", str(base / "python"))
    return version, base


def test_the_worker_runs_its_versions_own_sidecar_else_the_bases(store_install):
    version, base = store_install
    for folder in (base, version):
        (folder / "bin" / NAME).write_bytes(b"x")
        assert remote_access.binary_path() == folder / "bin" / NAME


def test_a_python_outside_the_store_is_not_taken_for_a_base(tmp_path, store_install, monkeypatch):
    """``C:\\Python312`` has ``C:\\bin`` beside it, where any user of the machine can put a program."""
    planted = _folder(tmp_path / "bases" / "elsewhere", b"planted") / "bin" / NAME
    for prefix in (tmp_path / "bases" / "elsewhere" / "python", tmp_path / BASE / "python"):
        monkeypatch.setattr(sys, "base_prefix", str(prefix))
        assert remote_access.binary_path() != planted
    planted = _folder(tmp_path / BASE, b"planted") / "bin" / NAME
    assert remote_access.binary_path() != planted


def test_the_builder_knows_which_code_looks_in_the_base(tmp_path):
    """This repository's does. When the lookup moves, ``_looks_in_base`` has to follow it."""
    assert builder._looks_in_base(REPOSITORY)
    assert not builder._looks_in_base(tmp_path)
    older = tmp_path / "openprogram" / "host" / "security" / "remote_access.py"
    older.parent.mkdir(parents=True)
    older.write_text('candidates.append(Path(sys.prefix).parent / "bin" / BINARY)\n', encoding="utf-8")
    assert not builder._looks_in_base(tmp_path)
