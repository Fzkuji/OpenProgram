"""What installing and uninstalling a plugin does to the disk, and what npm is given."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.extensions.plugins import installer, loader, paths, trust


@pytest.fixture
def plugin_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    with loader._lock:
        loader._plugins.clear()
    yield tmp_path
    loader._plugins.clear()


def write_plugin(root: Path, name: str) -> Path:
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    return root


# --------------------------------------------------------------------------- npm

HOSTILE = ["nice-plugin&echo.INJECTED>pwned.txt&rem.", "x@^1.2.0", "x@>=1.0.0", "x|y", 'x"&calc&"', "%PATH%"]


@pytest.fixture
def windows_npm(plugin_home, monkeypatch):
    """Windows' ``npm.cmd``; the argument lists that would be started."""
    folder = plugin_home / "nodejs"
    script = folder / "node_modules" / "npm" / "bin" / "npm-cli.js"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    (folder / "npm.cmd").write_text("@echo off\n", encoding="utf-8")
    (folder / "node.exe").write_bytes(b"")
    started: list[list[str]] = []

    def run(cmd, cwd=None):
        started.append([str(part) for part in cmd])
        return True, ""

    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("shutil.which", lambda name, *args, **kwargs: (
        str(folder / "npm.cmd") if name == "npm" else None))
    monkeypatch.setattr(installer, "_run", run)
    return SimpleNamespace(folder=folder, script=script, started=started)


@pytest.mark.parametrize("spec", HOSTILE)
def test_npm_reads_the_package_as_written_and_no_cmd_exe_does(windows_npm, spec):
    installer.install("npm", spec)
    first = windows_npm.started[0]
    assert first[:2] == [str(windows_npm.folder / "node.exe"), str(windows_npm.script)]
    assert first[-1] == spec
    assert not any("cmd.exe" in part.lower() or part.lower().endswith(".cmd")
                   for command in windows_npm.started for part in command)


@pytest.mark.parametrize("spec", HOSTILE)
def test_an_npm_batch_file_without_npm_beside_it_is_given_plain_names_only(windows_npm, spec):
    windows_npm.script.unlink()
    result = installer.install("npm", spec)
    assert not result["success"] and "cmd.exe" in result["log"]
    assert windows_npm.started == []
    assert installer.install("npm", "@scope/plain-name@1.2.0")["success"]
    assert windows_npm.started[0][-1].count("@scope/plain-name@1.2.0") == 1


# --------------------------------------------------------------------------- git

def _read_only_object(plugin: Path) -> None:
    """git keeps its objects read-only."""
    stored = plugin / ".git" / "objects" / "ab" / "cdef"
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b"object")
    stored.chmod(stat.S_IREAD)


def test_uninstall_removes_a_git_clone_and_it_installs_again(plugin_home, monkeypatch):
    def clone(cmd, cwd=None):
        if "clone" not in cmd:
            return True, ""  # A question about the clone's files or settings.
        _read_only_object(write_plugin(Path(cmd[-1]), "demo"))
        return True, "cloned"

    monkeypatch.setattr(installer, "_run", clone)
    monkeypatch.setattr("shutil.which", lambda name, *args, **kwargs: name)
    for _ in range(2):
        installed = installer.install("git", "https://example.test/demo.git")
        assert installed["success"], installed
        loader.rescan()
        assert installer.uninstall("demo")["success"]
        assert not (paths.plugins_dir() / "demo").exists()
        loader.rescan()


def test_a_plugin_that_takes_the_name_of_an_uninstalled_one_is_not_trusted(plugin_home):
    write_plugin(paths.plugins_dir() / "demo", "demo")
    write_plugin(paths.plugins_dir() / "other", "other")
    for name in ("demo", "other"):
        trust.set_trust(name, "verified")
    loader.rescan()
    assert installer.uninstall("demo")["success"]
    assert (trust.get_trust("demo"), trust.get_trust("other")) == ("untrusted", "verified")


def test_a_clone_whose_checkout_fails_leaves_nothing_behind(plugin_home, monkeypatch):
    def clone(cmd, cwd=None):
        _read_only_object(write_plugin(Path(cmd[-1]), "demo"))
        return False, "Clone succeeded, but checkout failed."

    monkeypatch.setattr(installer, "_run", clone)
    monkeypatch.setattr("shutil.which", lambda name, *args, **kwargs: name)
    assert not installer.install("git", "https://example.test/demo.git")["success"]
    assert not (paths.plugins_dir() / "demo").exists()


def test_uninstall_reports_files_it_could_not_remove(plugin_home, monkeypatch):
    from openprogram.state.safeguards.extension_supply_chain import (
        compute_directory_sha256, get_extension_supply_chain_store,
    )

    root = write_plugin(paths.plugins_dir() / "demo", "demo")
    pins = get_extension_supply_chain_store()
    pins.record_pin("plugin", "demo", compute_directory_sha256(root), source="git")
    trust.set_trust("demo", "community")
    loader.rescan()
    remove_tree = installer.remove_tree

    def refuse(directory, **_kwargs):
        raise OSError(f"in use: {directory}")

    monkeypatch.setattr(installer, "remove_tree", refuse)
    result = installer.uninstall("demo")
    assert not result["success"] and "in use" in result["log"]

    # What is left is still checked against its install.
    assert pins.get_pin("plugin", "demo") is not None
    (root / "plugin.json").write_text(json.dumps({"name": "demo", "version": "9"}), encoding="utf-8")
    loader.rescan()
    with pytest.raises(PermissionError):
        loader.load_plugin("demo")

    monkeypatch.setattr(installer, "remove_tree", remove_tree)
    assert trust.get_trust("demo") == "community", "it is still there"
    assert installer.uninstall("demo")["success"]
    assert pins.get_pin("plugin", "demo") is None


# --------------------------------------------------------------------------- path

def _no_symlink_privilege(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError(22, "A required privilege is not held by the client", None, 1314)

    monkeypatch.setattr(os, "symlink", refuse)


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_a_folder_installs_as_a_link_without_the_symlink_privilege(plugin_home, monkeypatch):
    _no_symlink_privilege(monkeypatch)
    root = write_plugin(plugin_home / "src" / "demo", "demo")
    try:
        assert installer.install("path", str(root))["success"]
    except (OSError, pytest.skip.Exception) as exc:  # tests/conftest.py skips a missing privilege
        pytest.fail(f"asked for a privilege: {exc}")
    again = installer.install("path", str(root))
    assert again["success"] and "already links" in again["log"]

    loader.rescan()
    plugin = loader.get_plugin("demo")
    assert plugin.manifest.source_kind == "link"
    assert Path(plugin.manifest.root) == root.resolve()

    assert installer.uninstall("demo")["success"]
    assert not os.path.lexists(paths.plugins_dir() / "demo")
    assert (root / "plugin.json").is_file()


def test_a_folder_that_cannot_be_linked_is_an_answer_not_an_exception(plugin_home, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError(5, "links are not supported here")

    monkeypatch.setattr(os, "symlink", refuse)
    root = write_plugin(plugin_home / "src" / "demo", "demo")
    result = installer.install("path", str(root))
    assert not result["success"] and "links are not supported here" in result["log"]
