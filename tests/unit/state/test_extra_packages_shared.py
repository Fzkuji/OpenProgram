"""A dependency several on-demand groups need (numpy) is installed once and deleted with the last of them."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state import extra_packages
from openprogram.state.extra_packages import NUMPY, ExtraPackages


ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def state(tmp_path, monkeypatch):
    import openprogram.state.paths as paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(sys, "path", list(sys.path))
    return tmp_path / "state"


def _distribution(root: Path, name: str, version: str) -> None:
    package = name.replace("-", "_")
    (root / package).mkdir(parents=True, exist_ok=True)
    (root / package / "__init__.py").write_text("", encoding="utf-8")
    info = root / f"{package}-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")
    (info / "RECORD").write_text(f"{package}/__init__.py,,\n{info.name}/METADATA,,\n", encoding="utf-8")


def _pip(calls: list[list[str]]):
    """pip --target that installs each requirement and, as pip does, numpy again."""
    def run(command, **_kwargs):
        calls.append(command)
        staging = Path(command[command.index("--target") + 1])
        for requirement in command[command.index("--constraint") + 2:]:
            name, version = re.match(r"([\w-]+)==([^;\s]+)", requirement).groups()
            _distribution(staging, name, version)
        if not (staging / "numpy").exists():
            _distribution(staging, "numpy", "2.4.6")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return run


def test_numpy_is_installed_once_and_removed_with_the_last_group_that_needs_it(state, monkeypatch):
    first = ExtraPackages("first", ("alpha==1.0",), ("alpha",), needs=(NUMPY,))
    second = ExtraPackages("second", ("beta==1.0",), ("beta",), needs=(NUMPY,))
    calls: list[list[str]] = []
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: [])
    monkeypatch.setattr(extra_packages, "_runtime_versions", lambda: {})
    monkeypatch.setattr(extra_packages.subprocess, "run", _pip(calls))
    # As in a runtime without numpy: only the shared folder provides it.
    monkeypatch.setattr(
        extra_packages.importlib.util, "find_spec",
        lambda name: SimpleNamespace() if any(
            (Path(p) / name).is_dir() for p in sys.path if Path(p).is_relative_to(state)) else None)

    first.install()
    second.install()

    assert [call[-1] for call in calls] == ["numpy==2.4.6", "alpha==1.0", "beta==1.0"]
    for group in (first, second):
        assert not (group.folder() / "numpy").exists()
        assert (group.folder() / extra_packages.NEEDS_FILE).read_text(encoding="utf-8") == "numpy\n"
        assert group.available()
    assert (NUMPY.folder() / "numpy").is_dir()
    assert first.paths() == (NUMPY.folder(), first.folder())

    first.remove()
    assert NUMPY.folder().is_dir()
    second.remove()
    assert [path.name for path in (state / "extras").iterdir()] == [".locks"]
    assert not first.available() and not second.available()


def test_a_group_whose_shared_dependency_is_gone_is_not_available(state, monkeypatch):
    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",), needs=(NUMPY,))
    (group.folder() / "alpha").mkdir(parents=True)
    monkeypatch.setattr(
        extra_packages.importlib.util, "find_spec",
        lambda name: SimpleNamespace() if name == "alpha" else None)
    assert group.available() is False


def test_the_numpy_pin_matches_uv_lock():
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    (requirement,) = NUMPY.requirements
    name, version = re.match(r"([\w-]+)==([^;\s]+)", requirement).groups()
    assert f'name = "{name}"\nversion = "{version}"' in lock


def test_the_runtime_ships_no_numpy():
    """BM25 is computed without it, so only the on-demand features bring it."""
    import tomllib

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = {package["name"]: package for package in lock["package"]}
    project = packages["openprogram"]
    wanted = [d["name"] for d in project.get("dependencies", [])]
    wanted += [d["name"] for d in project.get("optional-dependencies", {}).get("all", [])]
    seen: set[str] = set()
    while wanted:
        name = wanted.pop()
        if name not in seen:
            seen.add(name)
            wanted += [d["name"] for d in packages.get(name, {}).get("dependencies", [])]
    assert "numpy" not in seen


def test_a_shared_groups_dependencies_are_not_kept_again(state, monkeypatch):
    shared = ExtraPackages("shared", ("beta==1.0",), ("beta",))
    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",), needs=(shared,))
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: [])
    monkeypatch.setattr(extra_packages, "_runtime_versions", lambda: {})

    def pip(command, **_kwargs):
        staging = Path(command[command.index("--target") + 1])
        # Each requirement with a dependency of the shared group's, as pip --target brings again.
        name, version = re.match(r"([\w-]+)==(\S+)", command[-1]).groups()
        _distribution(staging, name, version)
        _distribution(staging, "gamma", "2.0")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(extra_packages.subprocess, "run", pip)
    monkeypatch.setattr(
        extra_packages.importlib.util, "find_spec",
        lambda name: SimpleNamespace() if any(
            (Path(p) / name).is_dir() for p in sys.path if Path(p).is_relative_to(state)) else None)
    group.install()
    assert (shared.folder() / "gamma").is_dir()
    assert sorted(p.name for p in group.folder().iterdir() if not p.name.startswith(".")) == [
        "alpha", "alpha-1.0.dist-info"]


def test_every_group_that_imports_numpy_needs_the_shared_one():
    from openprogram.interfaces.speech import diarize, speech_to_text
    from openprogram.programs.tools.code.semble import shared
    from openprogram.state.memory.retrieval import embedding_model

    for group in (diarize.PACKAGES, speech_to_text.LOCAL_PACKAGES, shared.PACKAGES,
                  embedding_model.EMBEDDING_PACKAGES):
        assert NUMPY in group.needs, group.name
    # The two that load Hugging Face models share tokenizers and huggingface_hub too.
    for group in (shared.PACKAGES, embedding_model.EMBEDDING_PACKAGES):
        assert extra_packages.HUGGINGFACE in group.needs, group.name


def test_the_shared_pins_match_uv_lock():
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    for group in extra_packages.SHARED:
        for requirement in group.requirements:
            name, version = re.match(r"([\w-]+)==([^;\s]+)", requirement).groups()
            assert f'name = "{name}"\nversion = "{version}"' in lock, requirement



def test_an_install_another_finished_while_this_one_waited_is_not_repeated(state, monkeypatch):
    from contextlib import contextmanager

    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",))
    calls: list[list[str]] = []
    monkeypatch.setattr(extra_packages.subprocess, "run", _pip(calls))
    monkeypatch.setattr(
        extra_packages.importlib.util, "find_spec",
        lambda name: SimpleNamespace() if (group.folder() / name).is_dir() else None)

    @contextmanager
    def held_by_another(self):
        # The other installer finishes while this one waits for the lock.
        _distribution(self.folder(), "alpha", "1.0")
        (self.folder() / extra_packages.RECEIPT_FILE).write_text(
            json.dumps({**self._wanted(), "borrowed": {}}), encoding="utf-8")
        yield

    monkeypatch.setattr(ExtraPackages, "_installing", held_by_another)
    group.install()
    assert calls == [] and group.available()


def test_the_install_lock_is_kept_beside_the_groups(state):
    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",))
    with group._installing():
        pass
    assert [path.name for path in (state / "extras" / ".locks").iterdir()] == [f"group-{group.folder().name}"]


def test_a_shared_group_an_install_in_progress_needs_is_kept(state, monkeypatch):
    first = ExtraPackages("first", ("alpha==1.0",), ("alpha",), needs=(NUMPY,))
    second = ExtraPackages("second", ("beta==1.0",), ("beta",), needs=(NUMPY,))
    (NUMPY.folder() / "numpy").mkdir(parents=True)
    first.folder().mkdir(parents=True)
    (first.folder() / extra_packages.NEEDS_FILE).write_text("numpy\n", encoding="utf-8")
    # The second is still installing: its staging folder already says what it needs.
    staging = second.folder().with_name(f"{second.folder().name}.installing")
    staging.mkdir(parents=True)
    (staging / extra_packages.NEEDS_FILE).write_text("numpy\n", encoding="utf-8")

    first.remove()
    assert (NUMPY.folder() / "numpy").is_dir()


def _pip_with(dependency: tuple[str, str]):
    """pip --target that installs each requirement and ``dependency`` beside it."""
    def run(command, **_kwargs):
        staging = Path(command[command.index("--target") + 1])
        for requirement in command[command.index("--constraint") + 2:]:
            name, version = re.match(r"([\w-]+)==([^;\s]+)", requirement).groups()
            _distribution(staging, name, version)
        _distribution(staging, *dependency)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return run


def _importable_from(state):
    return lambda name: SimpleNamespace() if any(
        (Path(p) / name).is_dir() for p in sys.path if Path(p).is_relative_to(state)) else None


def test_a_group_an_earlier_version_installed_for_other_pins_is_outdated_and_replaced(state, monkeypatch):
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: [])
    monkeypatch.setattr(extra_packages, "_runtime_versions", lambda: {})
    monkeypatch.setattr(extra_packages.subprocess, "run", _pip_with(("gamma", "2.0")))
    monkeypatch.setattr(extra_packages.importlib.util, "find_spec", _importable_from(state))
    earlier = ExtraPackages("group", ("alpha==1.0",), ("alpha",))
    earlier.install()
    assert earlier.current() and not earlier.outdated() and earlier.available()

    now = ExtraPackages("group", ("alpha==1.1",), ("alpha",))
    assert now.outdated() and not now.available()
    now.install()
    assert now.current() and now.available()
    assert (now.folder() / "alpha-1.1.dist-info").is_dir()
    assert not (now.folder() / "alpha-1.0.dist-info").exists()


def test_a_group_whose_borrowed_runtime_package_is_gone_is_outdated(state, tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    _distribution(runtime, "gamma", "2.0")
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: ["gamma==2.0"])
    monkeypatch.setattr(extra_packages, "_runtime_versions", lambda: {"gamma": "2.0"})
    monkeypatch.setattr(extra_packages, "_runtime_folders", lambda: [runtime])
    monkeypatch.setattr(extra_packages.subprocess, "run", _pip_with(("gamma", "2.0")))
    monkeypatch.setattr(extra_packages.importlib.util, "find_spec", _importable_from(state))
    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",))
    group.install()
    # The runtime's copy was deleted from the group: it borrows it.
    assert not (group.folder() / "gamma").exists()
    assert group.current()

    # A runtime that no longer ships it, or ships another version.
    import shutil
    shutil.rmtree(runtime / "gamma-2.0.dist-info")
    _distribution(runtime, "gamma", "3.0")
    assert group.outdated() and not group.available()


def test_a_group_that_needs_an_outdated_shared_group_is_outdated(state, monkeypatch):
    shared = ExtraPackages("shared", ("beta==1.0",), ("beta",))
    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",), needs=(shared,))
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: [])
    monkeypatch.setattr(extra_packages, "_runtime_versions", lambda: {})
    monkeypatch.setattr(extra_packages.subprocess, "run", _pip_with(("gamma", "2.0")))
    monkeypatch.setattr(extra_packages.importlib.util, "find_spec", _importable_from(state))
    group.install()
    assert group.current()

    newer = ExtraPackages("shared", ("beta==1.1",), ("beta",))
    assert ExtraPackages("group", ("alpha==1.0",), ("alpha",), needs=(newer,)).outdated()


def test_packages_with_no_receipt_are_outdated(state):
    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",))
    _distribution(group.folder(), "alpha", "1.0")
    assert group.outdated()
    assert not ExtraPackages("other", ("beta==1.0",), ("beta",)).outdated()


def test_an_earlier_revision_of_a_model_goes_with_the_blobs_only_it_used(tmp_path):
    hub = tmp_path / "hub"
    blobs = hub / "blobs"
    blobs.mkdir(parents=True)
    for name in ("shared", "old-only", "other-model"):
        (blobs / name).write_bytes(name.encode())
    model = hub / "models--a--model"

    def link(snapshot, name, blob):
        path = snapshot / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(blobs / blob)

    link(model / "snapshots" / "old", "tokenizer.json", "shared")
    link(model / "snapshots" / "old", "model.bin", "old-only")
    link(model / "snapshots" / "new", "tokenizer.json", "shared")
    link(hub / "models--b--other" / "snapshots" / "x", "model.bin", "other-model")

    assert [p.name for p in extra_packages.huggingface_other_revisions(model, "new")] == ["old"]
    extra_packages.remove_huggingface_other_revisions(model, "new")
    assert not (model / "snapshots" / "old").exists()
    assert sorted(p.name for p in blobs.iterdir()) == ["other-model", "shared"]
    assert extra_packages.huggingface_other_revisions(model, "new") == []


def test_a_deleted_distributions_scripts_go_with_it(tmp_path):
    staging = tmp_path / "group"
    _distribution(staging, "alpha", "1.0")
    (staging / "bin").mkdir()
    (staging / "bin" / "alpha-cli").write_text("#!/bin/sh\n", encoding="utf-8")
    info = staging / "alpha-1.0.dist-info"
    with (info / "RECORD").open("a", encoding="utf-8") as record:
        # As pip writes it: beside the interpreter, which --target maps to bin/.
        record.write("../../../bin/alpha-cli,,\n")
    extra_packages._delete_distribution(staging, info)
    assert sorted(p.name for p in staging.iterdir()) == []


def _reports_until(seen, wanted):
    """A progress callback recording what it gets, and an event set once ``wanted`` arrives."""
    import threading
    arrived = {value: threading.Event() for value in wanted}

    def report(fraction):
        seen.append(fraction)
        for value, event in arrived.items():
            if fraction == pytest.approx(value):
                event.set()
    return report, arrived


def test_a_hugging_face_download_reports_the_bytes_its_blobs_gain(tmp_path):
    from openprogram.state.extra_packages import following_huggingface_download

    folder = tmp_path / "models--x--y"
    (folder / "blobs").mkdir(parents=True)
    # Another revision's blob was there before: it is not this download's.
    (folder / "blobs" / "earlier").write_bytes(b"x" * 500)
    seen = []
    report, arrived = _reports_until(seen, (0.7, 1.0))
    with following_huggingface_download(folder, 1000, report, start=0.4, share=0.6, every=0.01):
        unfinished = folder / "blobs" / "abc.incomplete"
        unfinished.write_bytes(b"x" * 500)
        assert arrived[0.7].wait(5)
        unfinished.rename(folder / "blobs" / "abc")
        (folder / "blobs" / "abc").write_bytes(b"x" * 1000)
        assert arrived[1.0].wait(5)
    assert seen == sorted(seen)


def test_a_progress_that_raises_ends_the_reports_and_not_the_download(tmp_path):
    import threading
    from openprogram.state.extra_packages import following_huggingface_download

    folder = tmp_path / "models--x--y"
    (folder / "blobs").mkdir(parents=True)
    calls, called = [], threading.Event()

    def stop(fraction):
        calls.append(fraction)
        called.set()
        raise KeyboardInterrupt

    with following_huggingface_download(folder, 100, stop, every=0.01):
        (folder / "blobs" / "a").write_bytes(b"x" * 50)
        assert called.wait(5)
        (folder / "blobs" / "a").write_bytes(b"x" * 100)
    # The block ended the watcher: nothing more was reported after the first raise.
    assert calls == [pytest.approx(0.5)]
    # Nothing to report to, or nothing to expect: the block just runs.
    with following_huggingface_download(folder, 0, stop):
        pass
    with following_huggingface_download(folder, 100, None):
        pass


@pytest.fixture
def loaded_library():
    """Loads a copy of a library in a folder, as a worker does; frees it when the test ends or says so."""
    import _ctypes
    import _queue
    import ctypes
    import shutil

    held = []

    def load(folder: Path) -> Path:
        copy = folder / "loaded.pyd"
        shutil.copyfile(_queue.__file__, copy)
        held.append(ctypes.WinDLL(str(copy))._handle)
        return copy

    def free():
        while held:
            _ctypes.FreeLibrary(held.pop())

    load.free = free
    yield load
    free()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows keeps the file of a loaded library")
def test_a_group_with_a_loaded_library_is_removed_and_replaced(state, monkeypatch, loaded_library):
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: [])
    monkeypatch.setattr(extra_packages, "_runtime_versions", lambda: {})
    monkeypatch.setattr(extra_packages.subprocess, "run", _pip_with(("gamma", "2.0")))
    monkeypatch.setattr(extra_packages.importlib.util, "find_spec", _importable_from(state))
    earlier = ExtraPackages("group", ("alpha==1.0",), ("alpha",))
    earlier.install()
    loaded_library(earlier.folder() / "alpha")
    now = ExtraPackages("group", ("alpha==1.1",), ("alpha",))
    now.install()
    assert now.current() and not (now.folder() / "alpha" / "loaded.pyd").exists()

    loaded_library(now.folder() / "alpha")
    now.remove()
    assert not now.folder().exists() and not now.available()
    removed = state / "extras" / ".removed"
    assert {path.name for path in removed.rglob("*") if path.is_file()} == {"loaded.pyd"}
    # The next start: nothing holds the libraries any more.
    loaded_library.free()
    extra_packages.delete_removed()
    assert not removed.exists()


def test_a_shared_group_in_use_does_not_fail_the_removal_of_the_group(state, monkeypatch):
    shared = ExtraPackages("shared", ("beta==1.0",), ("beta",))
    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",), needs=(shared,))
    _distribution(shared.folder(), "beta", "1.0")
    _distribution(group.folder(), "alpha", "1.0")
    remove = ExtraPackages.remove

    def refused(self):
        if self is shared:
            raise PermissionError(13, "a file of it is open")
        remove(self)

    monkeypatch.setattr(ExtraPackages, "remove", refused)
    group.remove()
    assert not group.folder().exists() and shared.folder().is_dir()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows does not move a folder with an open file")
def test_a_group_with_an_open_file_stays_whole_when_it_cannot_be_removed(state, monkeypatch):
    group = ExtraPackages("group", ("alpha==1.0",), ("alpha",))
    _distribution(group.folder(), "alpha", "1.0")
    (group.folder() / "alpha" / "A.py").touch()
    before = sorted(group.folder().rglob("*"))
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))
    with open(group.folder() / "alpha" / "__init__.py", encoding="utf-8"), pytest.raises(PermissionError):
        group.remove()
    assert sorted(group.folder().rglob("*")) == before
