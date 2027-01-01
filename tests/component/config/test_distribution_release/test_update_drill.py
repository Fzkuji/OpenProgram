"""What the update drill measures and breaks is the update, not the drill's own doing."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from openprogram.host._platform import runtime_layout as paths
from tests.component.self_update.versions.test_build import build, commit_change, log, repo  # noqa: F401 - two are fixtures

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(scope="module")
def drill():
    spec = importlib.util.spec_from_file_location("update_drill", ROOT / "scripts/testing/update_drill.py")
    module = sys.modules["update_drill"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("update_drill", None)


def test_the_worker_alone_silent_counts_whole(drill):
    assert drill.own_silence([(0, 0.1), (1, 7)], []) == (6, 7)


def test_the_time_the_computer_was_silent_too_does_not_count(drill):
    # Six seconds without an answer; an idle server gave none for four of them.
    assert drill.own_silence([(10, 16)], [(9, 12), (13, 15), (40, 50)]) == (2, 16)


def test_a_restart_on_a_slow_computer_is_still_found(drill):
    assert drill.own_silence([(0, 5), (20, 40)], [(0, 5)]) == (20, 40)


@pytest.fixture
def cut_short(drill, tmp_path):
    """A drill without an installation: its processes are the ones named after its home."""
    found = object.__new__(drill.Drill)
    found.root, found.home, found.state = tmp_path, tmp_path / "live", tmp_path / "live/state"
    found.state.mkdir(parents=True)
    found.environment = {}
    program = found.home / "program.py"
    program.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    return found, [sys.executable, str(program)]


@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_what_starts_after_the_power_cut_is_left_alone(cut_short):
    found, command = cut_short
    found._json(command, {}, lambda _process: found.stop_everything())
    worker = subprocess.Popen(command)
    try:
        time.sleep(1.5)
        assert worker.poll() is None
    finally:
        worker.kill()
        worker.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_what_a_process_of_the_drill_started_ends_with_it(cut_short, tmp_path):
    """The browser that checks a page names nothing of the drill."""
    found, command = cut_short
    noted = tmp_path / "browser.pid"
    Path(command[1]).write_text(
        "import pathlib, subprocess, sys, time\n"
        "browser = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
        f"pathlib.Path({str(noted)!r}).write_text(str(browser.pid))\n"
        "time.sleep(60)\n", encoding="utf-8")
    parent = subprocess.Popen(command)
    try:
        deadline = time.monotonic() + 20
        while not (noted.exists() and noted.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        browser = int(noted.read_text())
        assert {parent.pid, browser} <= set(found.processes())
        for pid in found.processes():
            os.kill(pid, signal.SIGKILL)
    finally:
        parent.kill()
        parent.wait()


def test_an_update_that_was_not_cut_short_fails_the_drill(drill, cut_short):
    found, _command = cut_short
    found.layout = type("Layout", (), {"root": found.home, "versions": found.home})
    with pytest.raises(drill.DrillFailed, match="never got to building"):
        found._json([sys.executable, "-c", "pass"], {}, lambda process: drill._wait_for(found, process, "building"))


INSTALLED_UV = """#!/bin/sh
if [ "$1" = --version ]; then echo "uv 0 (a build)"; exit; fi
while [ $# -gt 1 ]; do [ "$1" != --target ] || target=$2; shift; done
mkdir -p "$target/bin"
printf '#!/bin/sh\\necho "uv %s (a build)"\\n' "${1#uv==}" > "$target/bin/uv"
chmod 755 "$target/bin/uv"
"""


# The six builds using this fixture check for 4.2 GiB of free space before
# writing. Even an empty test RAM disk holds at most 4 GiB.
@pytest.fixture
def installed(drill, repo, log, tmp_path, monkeypatch):  # noqa: F811
    """A computer with one installed version of the checkout ``repo``."""
    layout = paths.for_state(tmp_path / "home/.openprogram")
    layout.root.mkdir(parents=True)
    base = layout.base(build(layout, repo).base)
    (base / "bin/uv").write_text(INSTALLED_UV)
    (base / "bin/uv").chmod(0o755)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(drill, "REPOSITORY", repo)
    log.write_text("")
    return layout


def new_dependencies(repo) -> str:  # noqa: F811
    """A commit with another lock and another uv, whose base build notes the uv it finds and keeps it."""
    script = repo / "scripts/release/build-base.sh"
    commit_change(repo, "scripts/release/build-base.sh", script.read_text()
                  + 'uv --version >> "$OPENPROGRAM_TEST_LOG"\ncp "$(command -v uv)" "$dest/bin/uv"\n')
    commit_change(repo, "scripts/release/product-runtime.json",
                  json.dumps({"python": f"{sys.version_info.major}.{sys.version_info.minor}.1", "uv": "7"}) + "\n")
    return commit_change(repo, "uv.lock", "lock two\n")


@pytest.mark.much_disk
@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_a_commit_with_new_dependencies_gets_its_own_base_and_pages(drill, installed, repo, log, tmp_path):  # noqa: F811
    """No installation has that base before the release, and the build takes only the uv the commit pins."""
    there = sorted(installed.root.rglob("*"))
    head = new_dependencies(repo)

    base, frontend = drill.build_runtime(tmp_path / "gate", head)

    assert base.name not in {found.name for found in installed.bases.iterdir()} and paths.base_python(base).exists()
    assert (frontend / "index.html").read_text().strip() == f"built from {head}"
    assert base.is_relative_to(tmp_path / "gate") and frontend.is_relative_to(tmp_path / "gate")
    lines = log.read_text().splitlines()
    [cloned_from] = [line.split("--clone-from ")[1] for line in lines if line.startswith("base ")]
    assert Path(cloned_from).is_relative_to(tmp_path / "gate")
    assert "uv 7 (a build)" in lines
    assert sorted(installed.root.rglob("*")) == there

    log.write_text("")
    assert drill.build_runtime(tmp_path / "gate", head) == (base, frontend), "the next drill takes what is there"
    later = commit_change(repo, "openprogram/module.py", "number = 2\n")
    assert drill.build_runtime(tmp_path / "gate", later)[0].name == base.name, "and so does another commit"
    assert not [line for line in log.read_text().splitlines() if line.startswith("base ")]


@pytest.mark.much_disk
@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_a_build_that_failed_is_done_again(drill, installed, repo, log, tmp_path, monkeypatch):  # noqa: F811
    head = new_dependencies(repo)
    monkeypatch.setenv("FAIL_BASE", "1")
    with pytest.raises(drill.build.BuildError, match="building the base"):
        drill.build_runtime(tmp_path / "gate", head)
    monkeypatch.delenv("FAIL_BASE")
    base, frontend = drill.build_runtime(tmp_path / "gate", head)
    assert paths.base_python(base).exists() and (frontend / "index.html").is_file()


@pytest.mark.much_disk
@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_a_failed_build_leaves_no_temporary_folder(drill, installed, repo, log, tmp_path, monkeypatch):  # noqa: F811
    new_dependencies(repo)
    monkeypatch.setenv("FAIL_BASE", "1")
    monkeypatch.setattr(sys, "argv", ["update_drill.py", "--node", "node", "--root", str(tmp_path / "root")])
    with pytest.raises(drill.build.BuildError, match="building the base"):
        drill.main()
    assert not (tmp_path / "root").exists()


@pytest.mark.much_disk
@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_the_old_version_has_its_own_base_only(drill, installed, repo, log, tmp_path, monkeypatch):  # noqa: F811
    """The checkout's base is what every installation has to fetch: it is not there before the update."""
    [old_base] = installed.bases.iterdir()
    (old_base / "released").write_text("the old packages")
    for name in ("scripts/release/runtime-launcher.c", "scripts/release/bootstrap/versions.py", "apps/desktop/shell/code-update.js"):
        commit_change(repo, name, (ROOT / name).read_text(encoding="utf-8"))
    old = commit_change(repo, drill.KEYS, "RELEASE_PUBLIC_KEYS: tuple[str, ...] = ()\n")
    commit_change(repo, drill.CHANGES["core"], "")
    new_dependencies(repo)

    root = tmp_path / "root"
    root.mkdir()
    built = drill.build_both(tmp_path / "gate", old)
    prepared = drill.Drill(root, **built, old=old, node="node", change="core")
    monkeypatch.setattr(prepared, "_publish", lambda _source, identity: named.append(identity))
    named: list[str] = []
    prepared.prepare()

    assert named == [built["base"].name] and named != [old_base.name]
    for home in (prepared.home, root / "snapshot"):
        bases = home / prepared.layout.bases.relative_to(prepared.home)
        assert [base.name for base in bases.iterdir()] == [old_base.name]
        assert (bases / old_base.name / "released").read_text() == "the old packages"
        assert "uv 0 " in subprocess.run([bases / old_base.name / "bin/uv", "--version"], capture_output=True, text=True).stdout


@pytest.mark.much_disk
@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_the_base_of_a_release_that_is_not_installed_is_built(drill, installed, repo, log, tmp_path):  # noqa: F811
    old = new_dependencies(repo)
    commit_change(repo, "uv.lock", "lock three\n")
    log.write_text("")
    built = drill.build_both(tmp_path / "gate", old)
    names = {built["base"].name, built["old_base"].name, *(base.name for base in installed.bases.iterdir())}
    assert len(names) == 3
    lines = log.read_text().splitlines()
    assert len([line for line in lines if line.startswith("base ")]) == 2
    assert len([line for line in lines if line.startswith("stage ")]) == 1, "its pages are not needed"


@pytest.mark.much_disk
@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_what_a_commit_leaves_unchanged_is_taken_from_the_installation(drill, installed, repo, log, tmp_path):  # noqa: F811
    head = commit_change(repo, "openprogram/module.py", "number = 2\n")
    base, frontend = drill.build_runtime(tmp_path / "gate", head)
    assert [base.name] == [found.name for found in installed.bases.iterdir()]
    assert (frontend / "index.html").is_file() and not log.read_text()


def test_unregister_macos_bundles_passes_nested_app_dirs_to_lsregister(drill, tmp_path, monkeypatch):
    outer = tmp_path / "live" / "identity" / "OpenProgram.app"
    inner = outer / "Contents" / "Resources" / "Helper.app"
    inner.mkdir(parents=True)
    link_target = tmp_path / "elsewhere"
    link_target.mkdir()
    if os.name != "nt":
        (tmp_path / "Linked.app").symlink_to(link_target)

    calls: list[list[str]] = []
    monkeypatch.setattr(drill.sys, "platform", "darwin")
    real_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: True if self.name == "lsregister" else real_is_file(self),
    )
    monkeypatch.setattr(
        drill.subprocess,
        "run",
        lambda cmd, **_kwargs: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )

    drill._unregister_macos_bundles(tmp_path)
    assert len(calls) == 1
    assert calls[0][0].endswith("/lsregister")
    assert calls[0][1] == "-u"
    assert set(calls[0][2:]) == {str(outer), str(inner)}
