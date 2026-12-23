"""Sealed versions on Windows: long paths, files a scanner holds, and a power cut.

A user name of 18 characters or more puts the longest files of a version that
is being built past ``MAX_PATH`` (260 characters).
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import pytest

from openprogram.host._platform import runtime_layout as paths
from openprogram.host._platform.filesystem import deep_directory, filesystem_path
from openprogram.host._platform.runtime_layout import Layout
from openprogram.operations.self_update.control import maintenance, switch
from openprogram.operations.self_update.store import SelfUpdateStore
from openprogram.operations.self_update.trial import data_copy, instance
from openprogram.operations.self_update.versions import build, store

on_windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows' path length and file sharing")
REPOSITORY = Path(__file__).resolve().parents[4]
BASE = "py3.12-0123456789abcdef"
VERSION = "20261108T000000Z-aaaaaaaaaaaa"
DEEP = "a-folder-of-the-package/another-folder-in-it/a-third-folder-below-them/and-a-long-file-name.html"


def _deep_home(tmp_path: Path) -> Path:
    """A folder so long that ``DEEP`` in a version of a store below it passes ``MAX_PATH``, and the store does not."""
    padding = 120 - len(str(tmp_path))
    home = tmp_path / ("用户 " + "n" * max(1, padding - 4))
    home.mkdir()
    return home


def _staging(layout: Layout) -> Path:
    staging = layout.versions / ".staging-u1"
    package = deep_directory(paths.site_packages(staging, BASE) / "openprogram")
    (package / "interfaces/server/_frontend" / DEEP).parent.mkdir(parents=True)
    (package / "interfaces/server/_frontend" / DEEP).write_text("a page")
    (package / "module.py").write_text("value = 1\n")
    (staging / "desktop").mkdir()
    (staging / "desktop" / "main.js").write_text("exports.start = () => {};\n")
    return staging


def _seal(layout: Layout) -> Path:
    return store.seal(layout, _staging(layout), {
        "id": VERSION, "commit": "a" * 40, "base": BASE, "shell_compat": 1, "built_by": "test",
        "built_at": "2026-11-08T00:00:00Z", "components": ["python"], "parent": None,
    })


def _held(path: Path, seconds: float) -> threading.Thread:
    stream = open(path, "rb")

    def let_go() -> None:
        time.sleep(seconds)
        stream.close()

    holder = threading.Thread(target=let_go)
    holder.start()
    return holder


@pytest.fixture
def layout(tmp_path) -> Layout:
    root = _deep_home(tmp_path) / "runtime"
    root.mkdir()
    return Layout(root)


def test_a_version_with_files_past_max_path_matches_its_seal(layout) -> None:
    version = _seal(layout)

    recorded = store.read_files_tsv(version)
    assert any(name.endswith(DEEP) for name in recorded)
    assert store.changed_files(version, BASE) == []


def _bootstrap(name: str):
    spec = importlib.util.spec_from_file_location(
        f"bootstrap_{name}_long", REPOSITORY / "scripts/release/bootstrap" / f"{name}.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


def test_a_direct_edit_past_max_path_is_put_back(layout) -> None:
    tool = _bootstrap("restore_version")
    version = _seal(layout)
    page = deep_directory(version) / next(name for name in store.read_files_tsv(version) if name.endswith(DEEP))
    page.write_text("edited by hand")

    result = tool.capture(layout.root, VERSION)

    assert page.read_text() == "a page"
    assert store.changed_files(version, BASE) == []
    saved = Path(result["saved"])
    assert saved.is_dir() and json.loads((saved / "manifest.json").read_text())["changed"]


def test_a_web_bundle_is_copied_whole_past_max_path(layout) -> None:
    source = layout.root / "bundle"
    deep_directory(source / DEEP).parent.mkdir(parents=True)
    deep_directory(source / DEEP).write_text("a page")
    target = layout.root / "versions" / ("t" * 60) / "_frontend"

    build._clone_tree(source, target)

    assert deep_directory(target / DEEP).read_text() == "a page"


def test_the_copy_before_a_switch_holds_files_past_max_path(layout) -> None:
    source = layout.root / "projects"
    deep_directory(source / DEEP).parent.mkdir(parents=True)
    deep_directory(source / DEEP).write_text("a conversation")
    target = layout.root / "backups" / ("pre-switch-" + "0" * 32) / "projects"

    switch._copy_tree(source, target)
    switch._copy_tree(source, target)  # A resumed switch copies again.

    assert deep_directory(target / DEEP).read_text() == "a conversation"


def _git_repository(folder: Path) -> Path:
    """A repository with a commit, as the memory folder is one; Git marks its objects read-only."""
    from openprogram.host._platform.process_ownership import no_window_creation_flags

    folder.mkdir(parents=True)
    (folder / "note.md").write_text("remember")
    for arguments in (["init", "-q"], ["add", "note.md"],
                      ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "a note"]):
        subprocess.run(["git", *arguments], cwd=folder, check=True, creationflags=no_window_creation_flags(),
                       env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    found = next(path for path in (folder / ".git" / "objects").glob("??/*"))
    assert not found.stat().st_mode & 0o222
    return found


def _database(path: Path, value: str) -> None:
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(filesystem_path(path))
    connection.execute("CREATE TABLE t (v)")
    connection.execute("INSERT INTO t VALUES (?)", (value,))
    connection.commit()
    connection.close()


def _value(path: Path) -> str:
    import sqlite3

    connection = sqlite3.connect(filesystem_path(path))
    try:
        return connection.execute("SELECT v FROM t").fetchone()[0]
    finally:
        connection.close()


def test_a_resumed_switch_copies_read_only_files_again(layout) -> None:
    state = layout.root.parent
    _git_repository(state / "memory")
    host = switch.LiveHost(SelfUpdateStore(state / "self-updates"), layout)

    host.snapshot_databases("su_1")
    (state / "memory" / "note.md").write_text("changed since")
    backup = Path(host.snapshot_databases("su_1"))

    assert (backup / "memory" / "note.md").read_text() == "changed since"
    assert not (backup / "memory" / "memory").exists()


def _deep_database(state: Path, folder: str) -> Path:
    """A database whose own path stays below ``MAX_PATH`` and whose copies pass it."""
    path = state / folder / ("d" * (225 - len(str(state / folder)))) / "facts.db"
    _database(path, "a fact")
    assert len(str(path)) < 240
    return path


def test_databases_are_copied_and_restored_past_max_path(layout) -> None:
    state = layout.root.parent
    source = _deep_database(state, "memory")
    host = switch.LiveHost(SelfUpdateStore(state / "self-updates"), layout)

    backup = Path(host.snapshot_databases("su_" + "0" * 32))
    copied = backup / source.relative_to(state)
    assert len(str(copied)) > 260 and _value(copied) == "a fact"

    import sqlite3

    connection = sqlite3.connect(source)
    connection.execute("UPDATE t SET v = 'migrated'")
    connection.commit()
    connection.close()
    tool = _bootstrap("versions")
    assert tool.main(["--root", str(layout.root), "restore-data", backup.name]) == 0
    assert _value(source) == "a fact"
    safety = next((state / "backups").glob("before-restore-*"))
    assert _value(safety / source.relative_to(state)) == "migrated"


def test_a_trials_copy_of_the_data_holds_databases_past_max_path(layout) -> None:
    source = _deep_database(layout.root.parent, "skills")
    target = layout.root / ("t" * 50) / "skills"

    data_copy._copy_scrubbed_tree(layout.root.parent / "skills", target)

    copied = target / source.parent.name / source.name
    assert len(str(copied)) > 260 and _value(copied) == "a fact"


def test_a_trials_copy_of_the_data_holds_files_past_max_path(layout) -> None:
    source, target = layout.root / "skills", layout.root / ("t" * 50) / "skills"
    page = deep_directory(source / DEEP).with_suffix(".json")
    page.parent.mkdir(parents=True)
    page.write_text('{"name": "kept", "api_key": "secret"}')

    data_copy._copy_scrubbed_tree(source, target)

    copied = deep_directory(target / DEEP).with_suffix(".json")
    assert json.loads(copied.read_text()) == {"name": "kept"}


def test_a_retired_tree_goes_with_its_files_past_max_path(layout) -> None:
    from openprogram.operations.self_update.versions import removal

    tree = layout.trash / "retired"
    deep_directory(tree / DEEP).parent.mkdir(parents=True)
    deep_directory(tree / DEEP).write_text("a page")

    assert removal.remove_tree(tree) == []
    assert not tree.exists()


@on_windows
def test_what_a_running_program_holds_is_named_by_its_plain_path(layout) -> None:
    from openprogram.operations.self_update.versions import removal

    held = layout.trash / "retired" / "python.exe"
    held.parent.mkdir(parents=True)
    held.write_text("python")
    with open(held, "rb"):
        assert removal.remove_tree(held.parent) == [str(held)]
    assert removal.remove_tree(held.parent) == []


@on_windows
def test_sealing_waits_for_a_scanner_that_takes_seconds(layout, monkeypatch) -> None:
    move, holders = store.filesystem.os.replace, []

    def scanned(source, target):
        if not holders and Path(source).name == ".staging-u1":
            holders.append(_held(Path(source) / "desktop" / "main.js", 1.5))
        move(source, target)

    monkeypatch.setattr(store.filesystem.os, "replace", scanned)
    version = _seal(layout)

    holders[0].join()
    assert store.changed_files(version, BASE) == []


@on_windows
def test_every_file_is_on_the_disk_before_the_version_is_in_place(layout, monkeypatch) -> None:
    flushed, sync = [], os.fsync

    def record(descriptor: int) -> None:
        assert not layout.version(VERSION).exists()
        flushed.append(os.fstat(descriptor).st_ino)
        sync(descriptor)

    monkeypatch.setattr(store.os, "fsync", record)
    version = deep_directory(_seal(layout))

    assert {(version / name).stat().st_ino for name in store.iter_files(version)} <= set(flushed)
    assert store.changed_files(version, BASE) == [], "a flush leaves the recorded times"


@on_windows
def test_admission_reopens_while_the_worker_reads_the_marker(tmp_path, monkeypatch) -> None:
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path)
    updates = SelfUpdateStore()
    updates.root.mkdir(parents=True)
    marker = updates.root / "maintenance.json"
    updates._write_json(marker, {"schema": 1, "update_id": "su_done", "entered_at": time.time()})
    holder = _held(marker, 0.3)

    maintenance.leave_maintenance("su_done")

    holder.join()
    assert not marker.exists()


@on_windows
def test_a_controller_ends_well_while_the_worker_reads_its_record(tmp_path) -> None:
    with switch.controlling(tmp_path) as acquired:
        assert acquired
        reader = open(tmp_path / switch.CONTROLLER, "rb")
    reader.close()


@on_windows
def test_a_trial_links_folders_whose_names_hold_command_characters(tmp_path) -> None:
    target, link = tmp_path / "Tom&Ann%PATH%" / "base", tmp_path / "Tom&Ann%PATH%" / "fake" / "base"
    target.mkdir(parents=True)
    (target / "python.exe").write_text("python")

    instance._link(target, link)

    assert (link / "python.exe").read_text() == "python"
    instance._remove(link.parent)
    assert (target / "python.exe").exists(), "only the link goes"


@on_windows
def test_the_installed_command_restores_data_from_the_data_folder(tmp_path) -> None:
    """``bin\\openprogram.cmd`` names the store as ``<root>\\bin\\..``; the data is beside the store."""
    import _winapi
    import sqlite3

    from openprogram.host._platform.process_ownership import no_window_creation_flags

    spec = importlib.util.spec_from_file_location(
        "install_seed_windows", REPOSITORY / "scripts/release/bootstrap/install_seed.py")
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)
    state = tmp_path / "José 用户 & Co" / ".openprogram"
    root = state / "runtime"
    (root / "bases" / BASE).mkdir(parents=True)
    _winapi.CreateJunction(sys.base_prefix, str(root / "bases" / BASE / "python"))
    (root / "current").write_text(f"schema=1\ngeneration=1\nversion={VERSION}\nbase={BASE}\n", encoding="ascii")
    seed.install_tools(REPOSITORY / "scripts/release", root)
    backup = state / "backups" / "pre-switch-su_1"
    backup.mkdir(parents=True)
    (backup / "config.json").write_text('{"from": "backup"}')
    kept = _git_repository(state / "memory").relative_to(state)
    shutil.copytree(state / "memory", backup / "memory")
    for folder, value in ((backup, "backup"), (state, "live")):
        connection = sqlite3.connect(folder / "store.db")
        connection.execute("CREATE TABLE t (v)")
        connection.execute("INSERT INTO t VALUES (?)", (value,))
        connection.commit()
        connection.close()

    done = subprocess.run(
        [str(root / "bin" / "openprogram.cmd"), "versions", "restore-data", "pre-switch-su_1"],
        capture_output=True, timeout=120, creationflags=no_window_creation_flags())

    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert json.loads((state / "config.json").read_text()) == {"from": "backup"}
    connection = sqlite3.connect(state / "store.db")
    assert connection.execute("SELECT v FROM t").fetchall() == [("backup",)]
    connection.close()
    assert (state / kept).read_bytes() == (backup / kept).read_bytes()


def test_what_a_cut_off_update_was_working_in_goes_after_a_day(layout, monkeypatch) -> None:
    from openprogram.operations.self_update.versions import pointer, retention

    _seal(layout)
    pointer.create(layout, pointer.Pointer(generation=1, version=VERSION, base=BASE))
    monkeypatch.setattr(store, "committed_versions", lambda _layout: {VERSION})
    folders = [layout.versions / ".staging-su_1", layout.bases / f".staging-{BASE}", layout.work / ".frontend-su_1",
               layout.root / ".fetch-abc"]
    for folder in folders:
        (folder / "part").mkdir(parents=True)

    assert retention.run(layout, layout.root.parent).cut_off == [], "an update may be working there now"
    decided = retention.run(layout, layout.root.parent, now=time.time() + 2 * 86400)

    assert len(decided.cut_off) == 4 and decided.remaining == []
    assert not any(folder.exists() for folder in folders) and layout.version(VERSION).is_dir()
