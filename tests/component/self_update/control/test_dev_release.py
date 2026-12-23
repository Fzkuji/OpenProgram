"""A development deploy installs beside what runs and restarts only what differs."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from openprogram.host._platform import dev_releases, runtime_layout, served_version
from openprogram.host._platform.dev_releases import Releases
from openprogram.interfaces.server import frontend
from openprogram.interfaces.server.routes.settings import system
from openprogram.operations.self_update.versions import impact, takeover
from openprogram.operations.self_update.control import dev_release
from openprogram.operations.worker import library_readiness, lifecycle, services

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the development runtime is linked from bin/python, which Windows has not")

OLD, NEW, NEXT = "20260101T000000Z-aaaaaa", "20260102T000000Z-bbbbbb", "20260103T000000Z-cccccc"
CPYTHON, PORT = "cpython-3.12.13-test", 18399
FRONTEND = "openprogram/interfaces/server/_frontend/"
FILES = {
    "openprogram/runtime/loop.py": "loop",
    "openprogram/interfaces/server/routes/a.py": "route",
    "openprogram/interfaces/cli/dist/index.mjs": "terminal",
    "openprogram/_build_revision.txt": "0" * 40,
    FRONTEND + "chat.html": "<script src=/_next/static/chunks/old.js>",
    FRONTEND + "_next/static/chunks/old.js": "old",
    FRONTEND + "docs/index.html": "docs",
}
BUILT_FROM = {"package": "p", "dependencies": "d", "sidecar": "s", "helper": "h"}


def _release(releases: Releases, name: str, *, version: str = "1.0.0", remove: tuple[str, ...] = (),
             built_from: dict | None = None, **changed: str) -> str:
    """A finished release holding FILES, with ``changed`` ones in place of theirs."""
    prefix = releases.version(name) / CPYTHON
    site = prefix / "lib" / "python3.12" / "site-packages"
    info = f"openprogram-{version}.dist-info/"
    files = {**FILES, **changed, info + "METADATA": f"Version: {version}\n", info + "entry_points.txt": "[console_scripts]"}
    rows = [f"../../../bin/openprogram,sha256={name},1", info + "RECORD,,"]
    for path, text in files.items():
        if path in remove:
            continue
        (site / path).parent.mkdir(parents=True, exist_ok=True)
        (site / path).write_text(text)
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=").decode()
        rows.append(f"{path},sha256={digest},{len(text)}")
    (site / info / "RECORD").write_text("\n".join(rows) + "\n")
    (prefix / "bin").mkdir()
    (prefix / "bin" / "python3.12").write_text("python")
    releases.write_record(name, {**BUILT_FROM, "revision": name, "built_from": name, **(built_from or {}),
                                 "prefix": CPYTHON, "interpreter": "bin/python3.12"})
    return name


@pytest.fixture
def releases(tmp_path) -> Releases:
    found = Releases(tmp_path / "state" / "runtime")
    _release(found, OLD)
    found.point(found.interpreter(OLD))
    (found.root / "runtime-manifest.json").write_text("{}")
    return found


# What differs -------------------------------------------------------------------


@pytest.mark.parametrize("changed, built_from, parts, restarts_worker", [
    ({}, {}, (), False),
    ({FRONTEND + "chat.html": "new"}, {}, ("web",), False),
    ({FRONTEND + "docs/index.html": "new", "openprogram/interfaces/cli/dist/index.mjs": "new"}, {}, ("docs", "terminal"), False),
    ({"openprogram/_build_revision.txt": "1" * 40}, {"package": "other"}, (), False),
    ({"openprogram/interfaces/server/routes/a.py": "new"}, {}, ("interfaces",), True),
    ({"openprogram/runtime/loop.py": "new", FRONTEND + "chat.html": "new"}, {}, ("runtime", "web"), True),
    ({}, {"dependencies": "other"}, ("packages",), True),
    ({}, {"sidecar": "other"}, ("sidecar",), True),
    ({}, {"helper": "other"}, ("helper",), True),
])
def test_two_releases_are_compared_by_the_rules_of_an_update(releases, changed, built_from, parts, restarts_worker) -> None:
    _release(releases, NEW, version="1.0.1", built_from=built_from, **changed)
    found = impact.between_releases(releases, OLD, NEW)
    assert (found.parts, found.restarts_worker, found.restarts_app) == (parts, restarts_worker, False)


def test_a_module_taken_away_counts_and_what_cannot_be_compared_restarts(releases) -> None:
    _release(releases, NEW, remove=("openprogram/runtime/loop.py",))
    assert impact.between_releases(releases, OLD, NEW).parts == ("runtime",)
    assert impact.between_releases(releases, None, NEW).restarts_worker
    (releases.version(OLD) / dev_releases.RECORD).unlink()
    assert impact.between_releases(releases, OLD, NEW).restarts_worker


def test_a_part_built_from_changes_git_does_not_hold_counts_as_different(releases) -> None:
    """Two such builds have the same value, an empty one, and need not be the same."""
    for name in (NEW, NEXT):
        _release(releases, name, built_from={"sidecar": ""})
    assert impact.between_releases(releases, NEW, NEXT).parts == ("sidecar",)


# The running worker ----------------------------------------------------------------


@pytest.fixture
def worker(releases, monkeypatch) -> Releases:
    """This process as a worker started from OLD."""
    monkeypatch.setattr(sys, "prefix", str(releases.prefix(OLD)))
    monkeypatch.setattr(served_version, "PACKAGE", Path(os.path.realpath(releases.site_packages(OLD))) / "openprogram")
    monkeypatch.setattr(served_version, "_adopted", [])
    monkeypatch.setattr(takeover, "_seen", None)
    monkeypatch.setattr(frontend, "_export_id_cache", None)
    monkeypatch.setattr(frontend, "dev_live_upstream", lambda: None)
    monkeypatch.setattr(frontend, "out_dir", frontend.packaged_out_dir)
    served_version.note_running()
    return releases


def test_the_worker_serves_new_pages_itself_and_still_has_the_scripts_of_open_ones(worker) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    frontend.mount_frontend(app)
    client = TestClient(app)
    _release(worker, NEW, version="1.0.1", remove=(FRONTEND + "_next/static/chunks/old.js",), **{FRONTEND + "chat.html": "<p>new"})
    before = frontend.export_id()
    assert takeover.follow() is None

    worker.point(worker.interpreter(NEW))

    assert takeover.follow() == NEW and takeover.follow() is None
    assert frontend.export_id() != before
    assert client.get("/chat").text == "<p>new"
    assert client.get("/_next/static/chunks/old.js").text == "old"
    assert system._installed_revision() == NEW
    recorded = json.loads((worker.root / served_version.RECORD).read_text())
    assert (recorded["loaded"], recorded["serving"]) == (OLD, NEW)
    assert served_version.needed_by_worker(worker) == {OLD, NEW}


def test_the_utility_host_runs_the_code_of_the_worker_after_new_pages_moved_the_pointer(worker, monkeypatch) -> None:
    """It ends when it is idle and starts again; one of another release is refused until the Worker restarts."""
    from openprogram.operations.utility_host import service

    monkeypatch.setattr(sys, "executable", str(worker.pointer))
    _release(worker, NEW, **{FRONTEND + "chat.html": "new"})
    worker.point(worker.interpreter(NEW))
    assert takeover.follow() == NEW
    assert service.child_command("bulk")[0] == str(worker.python(OLD))


def test_a_release_with_other_code_waits_for_the_restart(worker) -> None:
    _release(worker, NEW, **{"openprogram/runtime/loop.py": "new"})
    worker.point(worker.interpreter(NEW))
    assert takeover.follow() is None and served_version.serving().version == OLD


def test_a_development_release_is_not_a_version_of_the_version_store(worker) -> None:
    assert runtime_layout.current_runtime() is None and not runtime_layout.managed()
    assert system._runtime_version() is None


@pytest.fixture
def interpreters(tmp_path) -> tuple[Releases, Path, str]:
    """Two releases that hold this Python itself, its base prefix, and the interpreter's name."""
    base = Path(os.path.realpath(sys.base_prefix))
    name = f"python{sys.version_info[0]}.{sys.version_info[1]}"
    if not (base / "bin" / name).is_file() or not (base / "lib" / name / "os.py").is_file() or "framework" in str(base).lower():
        pytest.skip("this Python cannot run from another folder")
    releases = Releases(tmp_path / "runtime")
    for release in (OLD, NEW):
        prefix = releases.version(release) / CPYTHON
        library = prefix / "lib" / name
        library.mkdir(parents=True)
        for path in (base / "lib" / name).iterdir():
            if path.name != "site-packages":
                (library / path.name).symlink_to(path)
        for path in (base / "lib").glob("libpython*"):
            dev_release._link(path, prefix / "lib" / path.name)  # Python finds its prefix from this file too.
        (library / "site-packages").mkdir()
        (library / "site-packages" / "imported_later.py").write_text(f"release = {release!r}\n")
        (prefix / "bin").mkdir()
        shutil.copy2(base / "bin" / name, prefix / "bin" / name)
        releases.write_record(release, {"prefix": CPYTHON, "interpreter": f"bin/{name}"})
    releases.point(releases.interpreter(OLD))
    return releases, base, name


def _switched_while_it_runs(releases: Releases, program: Path) -> None:
    """A process keeps its release when the pointer moves; the next one starts in the new release."""
    code = "import sys; print('ready', flush=True); sys.stdin.readline(); import imported_later; print(imported_later.release)"
    command = [str(program), "-I", "-B", "-c", code]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as serving:
        assert serving.stdout.readline().strip() == "ready"
        releases.point(releases.interpreter(NEW))
        answer, _ = serving.communicate("go\n", timeout=60)
    assert answer.strip() == OLD
    started_after = subprocess.run(command, input="go\n", capture_output=True, text=True, timeout=60, check=True)
    assert started_after.stdout.split() == ["ready", NEW]


def test_a_running_process_imports_from_its_own_release_after_the_switch(interpreters) -> None:
    releases, _base, _name = interpreters
    _switched_while_it_runs(releases, releases.pointer)


@pytest.fixture
def application(interpreters) -> tuple[Releases, Path]:
    """The Worker's named macOS application over the two releases."""
    if sys.platform != "darwin" or shutil.which("clang") is None:
        pytest.skip("the named application is macOS only")
    releases, base, name = interpreters
    version = name.removeprefix("python")
    if not (base / "lib" / f"libpython{version}.dylib").is_file():
        pytest.skip("this Python has no shared library")
    library = releases.root / "python" / CPYTHON / "lib" / f"libpython{version}.dylib"
    library.parent.mkdir(parents=True)
    shutil.copy2(base / "lib" / library.name, library)
    program = releases.root / "OpenProgram Dev.app" / "Contents" / "MacOS" / "OpenProgram Dev"
    program.parent.mkdir(parents=True)
    source = Path(__file__).resolve().parents[4] / "scripts" / "release" / "mac-runtime-main.c"
    subprocess.run(["clang", str(source), f"-I{base}/include/{name}", f"-L{base}/lib", f"-lpython{version}",
                    '-DPYTHON_PROGRAM_RELATIVE="../../../bin/python"', "-o", str(program)], check=True, capture_output=True)
    installed = subprocess.run(["otool", "-D", str(library)], capture_output=True, text=True, check=True).stdout.splitlines()[1]
    subprocess.run(["install_name_tool", "-change", installed.strip(),
                    "@loader_path/" + os.path.relpath(library, program.parent), str(program)], check=True, capture_output=True)
    subprocess.run(["codesign", "--force", "--sign", "-", str(program)], check=True, capture_output=True)
    return releases, program


def test_the_named_application_follows_the_release_without_being_built_again(application) -> None:
    """Its file, and so its signature and permissions, stay while the releases change under it."""
    _switched_while_it_runs(*application)


def test_sandboxed_code_starts_before_and_after_new_pages_moved_the_pointer(application, tmp_path, monkeypatch) -> None:
    """The sandbox hides the state folder, where the application finds its Python through the pointer."""
    from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox import isolation
    from openprogram.runtime.ptc import runner

    home = Path(os.path.realpath(tmp_path)) / "home"
    runtime = home / ".openprogram-dev" / "runtime"
    runtime.parent.mkdir(parents=True)
    releases, program = application
    program = runtime / program.relative_to(releases.root)
    shutil.move(releases.root, runtime)
    releases = Releases(runtime)
    (runtime / "runtime-manifest.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "executable", str(program))
    for name in ("prefix", "base_prefix"):
        monkeypatch.setattr(sys, name, str(releases.prefix(OLD)))
    code = "import imported_later; print(imported_later.release)"
    for release in (OLD, NEW):
        releases.point(releases.interpreter(release))
        command, isolation_used = runner._build_ptc_command(str(home), isolation_mode="os_sandbox", require_isolation=True, bootstrap=code)
        done = subprocess.run(command, cwd=home, capture_output=True, text=True, timeout=60)
        assert (isolation_used, done.returncode, done.stdout.strip()) == ("os_sandbox", 0, release), done.stderr
        with isolation.spawn_gui_python("import sys; print(sys.prefix)") as child:
            assert release in child.communicate(timeout=60)[0].decode()


# Installing beside what runs ----------------------------------------------------------


def test_the_same_inputs_reuse_the_release_and_an_unknown_one_never_does(releases) -> None:
    assert dev_release.reuse(releases, BUILT_FROM) == OLD
    for key in BUILT_FROM:
        assert dev_release.reuse(releases, {**BUILT_FROM, key: "other"}) is None
        assert dev_release.reuse(releases, {**BUILT_FROM, key: ""}) is None
    (releases.version(OLD) / dev_releases.RECORD).unlink()
    assert dev_release.reuse(releases, BUILT_FROM) is None


def test_a_release_in_use_whose_record_is_damaged_does_not_stop_the_next_deploy(releases, tmp_path) -> None:
    (releases.version(OLD) / dev_releases.RECORD).write_text("{")
    python = tmp_path / CPYTHON / "bin" / "python3.12"
    python.parent.mkdir(parents=True)
    python.write_text("pristine")
    assert dev_release.reuse(releases, BUILT_FROM) is None
    assert dev_release.stage(releases, python).read_text() == "pristine"
    assert releases.version(OLD).is_dir(), "the worker runs from it"


def test_a_release_the_worker_reads_is_not_removed_as_an_interrupted_install(releases, monkeypatch) -> None:
    """A deploy that could not go back leaves the Worker on a release without a record."""
    _release(releases, NEW)
    (releases.version(NEW) / dev_releases.RECORD).unlink()
    (releases.root / served_version.RECORD).write_text(json.dumps({"pid": os.getpid(), "loaded": NEW, "serving": NEW}))
    dev_release.stage(releases, Path("/unused"))
    assert releases.version(NEW).is_dir()


def test_a_new_release_is_a_copy_whose_changes_never_reach_the_running_one(releases) -> None:
    site = releases.site_packages(OLD)
    (site / "library.so").write_text("native")
    command = releases.prefix(OLD) / "bin" / "tool"
    command.write_text(f"#!{releases.python(OLD)}\nprint()\n")
    # How an installer writes it when the path is too long for the first line or has a space in it.
    long_command = releases.prefix(OLD) / "bin" / "long"
    long_command.write_text(f"#!/bin/sh\n'''exec' '{releases.python(OLD)}' \"$0\" \"$@\"\n' '''\n")
    marker = site.parent / "__pycache__" / "openprogram-native.json"
    marker.parent.mkdir()
    marker.write_text("{}")
    abandoned = releases.version(NEXT)
    abandoned.mkdir()

    python = dev_release.stage(releases, Path("/unused"))

    prefix = python.parent.parent
    copy = prefix / "lib" / "python3.12" / "site-packages"
    assert python.name == "python3.12" and prefix.name == CPYTHON
    assert not abandoned.exists(), "what an interrupted install left is removed"
    assert releases.named() == OLD and releases.finished() == [OLD]
    # The operating system checks a native library once per file, so it stays the same one.
    assert (copy / "library.so").stat().st_ino == (site / "library.so").stat().st_ino
    assert (prefix / "bin" / "tool").read_text() == f"#!{python}\nprint()\n"
    assert command.read_text() == f"#!{releases.python(OLD)}\nprint()\n"
    assert str(python) in (prefix / "bin" / "long").read_text() and OLD not in (prefix / "bin" / "long").read_text()
    assert marker.exists() and not (copy.parent / "__pycache__" / marker.name).exists()
    module = copy / "openprogram" / "runtime" / "loop.py"
    module.unlink()
    module.write_text("new")
    assert (site / "openprogram" / "runtime" / "loop.py").read_text() == "loop"


def test_other_pages_leave_what_a_wheel_with_them_would_have_installed(releases, tmp_path, monkeypatch) -> None:
    pages = tmp_path / "exported"
    for name, text in {"chat.html": "new, page", "_next/static/chunks/new.js": "new", "docs/index.html": "docs",
                       "docs/.nojekyll": "", "docs/.well-known/site": "{}"}.items():
        (pages / name).parent.mkdir(parents=True, exist_ok=True)
        (pages / name).write_text(text)
    monkeypatch.setattr(dev_release, "_clone_folder", lambda source, target: False)  # Every file is then the running one's too.
    before = impact.installed_hashes(releases.site_packages(OLD))
    python = dev_release.stage(releases, Path("/unused"))
    site = python.parent.parent / "lib" / "python3.12" / "site-packages"
    dev_release.replace_pages(site, pages, "1" * 40)
    _release(releases, NEW, remove=(FRONTEND + "_next/static/chunks/old.js",), **{
        "openprogram/_build_revision.txt": "1" * 40 + "\n", FRONTEND + "chat.html": "new, page",
        FRONTEND + "_next/static/chunks/new.js": "new"})
    installed = releases.site_packages(NEW)

    def files(root: Path) -> dict[str, str]:
        return {path.relative_to(root).as_posix(): path.read_text() for path in (root / "openprogram").rglob("*") if path.is_file()}

    assert files(site) == files(installed)
    assert impact.installed_hashes(site) == impact.installed_hashes(installed)
    old = releases.site_packages(OLD)
    assert impact.installed_hashes(old) == before and files(old)["openprogram/_build_revision.txt"] == "0" * 40
    assert (old / FRONTEND / "chat.html").read_text() == FILES[FRONTEND + "chat.html"], "the running release keeps its files"


def test_a_release_with_the_same_code_is_found_whatever_its_pages_are(releases, capsys) -> None:
    def asked(*arguments: str) -> str:
        assert dev_release.main(["reuse", "--runtime", str(releases.root), *arguments]) == 0
        return capsys.readouterr().out.strip()

    assert asked("--code", "c", "--dependencies", "d") == "", "a release from before this was recorded"
    releases.write_record(OLD, {**releases.record(OLD), "code": "c", "package": "older pages"})
    assert asked("--code", "c", "--dependencies", "d") == str(releases.python(OLD))
    assert asked("--code", "c", "--dependencies", "other") == asked("--code", "other", "--dependencies", "d") == ""
    assert asked("--code", "", "--dependencies", "d") == asked() == "", "what is unknown is never the same"


def test_the_first_release_is_made_from_the_interpreter_and_leaves_an_older_install_alone(tmp_path) -> None:
    releases = Releases(tmp_path / "runtime")
    python = releases.root / "python" / CPYTHON / "bin" / "python3.12"
    python.parent.mkdir(parents=True)
    python.write_text("python")
    releases.point("../python/" + CPYTHON + "/bin/python3.12")
    assert releases.named() is None
    staged = dev_release.stage(releases, python)
    assert staged.read_text() == "python" and staged.is_relative_to(releases.folder)
    assert os.readlink(releases.pointer) == "../python/" + CPYTHON + "/bin/python3.12"


def test_another_python_starts_a_release_from_it_and_the_one_before_goes_a_deploy_later(releases) -> None:
    folder = releases.root / "python"
    for name in ("cpython-3.12.1-test", CPYTHON, "cpython-3.12.99-test"):
        python = folder / name / "bin" / "python3.12"
        python.parent.mkdir(parents=True)
        python.write_text(name)
    staged = dev_release.stage(releases, python)
    assert staged.read_text() == "cpython-3.12.99-test" == staged.parent.parent.name
    assert not (staged.parent.parent / "lib").exists(), "no package of the other Python came along"
    # The helper that runs loads its library from the Python of the release in use.
    assert sorted(path.name for path in folder.iterdir()) == [CPYTHON, python.parent.parent.name]


def test_an_unchanged_module_keeps_its_bytecode(releases, monkeypatch) -> None:
    import importlib.util
    import py_compile

    # A release holds its compiled files beside its modules; the test run may keep its own elsewhere.
    monkeypatch.setattr(sys, "pycache_prefix", None)
    _release(releases, NEW, **{"openprogram/interfaces/server/routes/a.py": "x = 1"})
    before, after = releases.site_packages(OLD), releases.site_packages(NEW)
    kept, changed = "openprogram/runtime/loop.py", "openprogram/interfaces/server/routes/a.py"
    for path in (kept, changed):
        os.utime(before / path, (1_700_000_000, 1_700_000_000))
        py_compile.compile(str(before / path))
    dev_release._keep_bytecode(before, after)
    assert (after / kept).stat().st_mtime == 1_700_000_000
    assert Path(importlib.util.cache_from_source(str(after / kept))).is_file()
    assert not Path(importlib.util.cache_from_source(str(after / changed))).exists()


def test_what_was_done_for_the_libraries_carries_over_only_when_it_was_done(tmp_path) -> None:
    source, target = tmp_path / "one", tmp_path / "two"
    for root in (source, target):
        (root / "site-packages").mkdir(parents=True)
        (root / "__pycache__").mkdir()
    library_readiness.record_path(source, library_readiness.NATIVE).write_text(json.dumps(library_readiness.fingerprint(source.resolve())))
    library_readiness.carry_over(source, target)
    assert library_readiness.is_done(target.resolve(), library_readiness.NATIVE)
    assert not library_readiness.is_done(target.resolve(), library_readiness.BYTECODE)


# Putting it in place ---------------------------------------------------------------------


class World:
    """The worker, the App and the commands of one development instance."""

    def __init__(self, releases: Releases, monkeypatch) -> None:
        self.releases, self.calls = releases, []
        self.pid: int | None = 100
        self.healthy, self.ready = True, True
        self.shell = releases.root.parent / "desktop-shell"
        self.shell.mkdir()
        self.app_script = releases.root / "install-dev-app.sh"
        self.app_open = False
        self.note(OLD)
        monkeypatch.setattr(dev_release.Apply, "worker_pid", lambda _self: self.pid)
        monkeypatch.setattr(dev_release.Apply, "login_service_missing", lambda _self: False)
        monkeypatch.setattr(dev_release.Apply, "_openprogram", lambda _self, *arguments: self.command(*arguments))
        monkeypatch.setattr(dev_release.Apply, "app", lambda _self, action: self.app(action))
        monkeypatch.setattr("openprogram.operations.worker.dev_instance.healthy", lambda _port: self.healthy)
        monkeypatch.setattr("openprogram.host._platform.processes.process_alive", lambda pid: pid == self.pid)
        for name in ("HEALTHY_SECONDS", "TAKE_OVER_SECONDS"):
            monkeypatch.setattr(dev_release, name, 0.3)

    def note(self, loaded: str, serving: str | None = None) -> None:
        (self.releases.root / served_version.RECORD).write_text(
            json.dumps({"pid": self.pid, "loaded": loaded, "serving": serving or loaded}))

    def command(self, *arguments: str) -> int:
        named = self.releases.named()
        self.calls.append((arguments[1] if arguments[1] == "replace-worker" else " ".join(arguments), named))
        if arguments[1] == "replace-worker" and not self.ready:
            return dev_release.NOT_READY
        self.pid = (self.pid or 100) + 1
        self.note(named)
        return 0

    def app(self, action: str) -> None:
        self.calls.append(("app " + action, self.releases.named()))
        if action == "swap":
            (self.shell / "staged").rmdir()
            (self.shell / "swapped").touch()
            if self.app_open:
                (self.shell / "reopen").write_text("behind")
        elif action == "reopen":
            (self.shell / "reopen").unlink(missing_ok=True)
        elif action == "restore":
            (self.shell / "swapped").unlink(missing_ok=True)

    def new_shell(self) -> None:
        (self.shell / "staged").mkdir()

    def apply(self, release: str, revision: str = "f" * 40) -> dict:
        self.calls.clear()
        return dev_release.Apply(self.releases, release, revision, port=PORT, app_script=self.app_script,
                                 phases=[("checks", 2.0)]).run()

    @property
    def starts(self) -> list:
        return [call for call in self.calls if not call[0].startswith("app ")]


@pytest.fixture
def world(releases, monkeypatch) -> World:
    return World(releases, monkeypatch)


def test_nothing_that_differs_records_the_revision_and_restarts_nothing(world) -> None:
    result = world.apply(OLD, "e" * 40)
    assert result["restarted"] == [] and world.calls == [("app reopen", OLD)]
    assert (world.releases.root / "source-revision").read_text().strip() == "e" * 40
    assert world.releases.record(OLD)["revision"] == "e" * 40
    assert "nothing restarted" in result["summary"]


def test_pages_are_taken_over_by_the_worker_that_runs(world, monkeypatch) -> None:
    _release(world.releases, NEW, **{FRONTEND + "chat.html": "new", FRONTEND + "docs/index.html": "new"})
    point = Releases.point

    def followed(self, target) -> None:
        point(self, target)
        world.note(OLD, self.named())

    monkeypatch.setattr(Releases, "point", followed)
    result = world.apply(NEW)
    assert result["restarted"] == [] and result["changed"] == ["docs", "web"] and world.starts == []
    assert world.pid == 100 and world.releases.named() == NEW


def test_a_worker_that_does_not_take_the_pages_over_is_replaced_once(world) -> None:
    _release(world.releases, NEW, **{FRONTEND + "chat.html": "new"})
    result = world.apply(NEW)
    assert world.starts == [("replace-worker", NEW)] and "did not take over" in result["reason"]


def test_python_code_starts_one_worker_and_leaves_the_app_open(world) -> None:
    world.app_open = True
    _release(world.releases, NEW, **{"openprogram/runtime/loop.py": "new"})
    result = world.apply(NEW)
    assert world.calls == [("replace-worker", NEW), ("app reopen", NEW)]
    assert result["restarted"] == ["worker"] and result["reason"] == "changed: runtime"
    assert [item["name"] for item in result["phases"]] == ["checks", "Worker", "clean up"]
    assert json.loads((world.releases.root.parent / dev_release.RESULT).read_text())["summary"] == result["summary"]


def test_a_new_shell_is_installed_before_the_one_worker_start_and_opened_after_it(world) -> None:
    world.app_open = True
    world.new_shell()
    result = world.apply(OLD)
    assert [call[0] for call in world.calls] == ["app swap", "replace-worker", "app reopen"]
    assert result["restarted"] == ["worker", "app"]
    # The Worker names the commit its release was built from, which is not the one that was deployed.
    assert (result["revision"], result["built_from"]) == ("f" * 40, OLD)
    assert not (world.shell / "swapped").exists()


def test_a_worker_that_was_not_running_is_started_once(world) -> None:
    world.pid = None
    assert world.apply(OLD)["summary"].startswith("started the Worker once")
    assert world.starts == [("replace-worker", OLD)]


def test_a_successor_that_does_not_get_ready_leaves_the_running_version(world) -> None:
    world.app_open = True
    world.new_shell()
    world.ready = False
    _release(world.releases, NEW, **{"openprogram/runtime/loop.py": "new"})
    with pytest.raises(dev_release.ApplyError, match="did not get ready"):
        world.apply(NEW)
    assert world.pid == 100 and world.releases.named() == OLD
    assert [call[0] for call in world.calls] == ["app swap", "replace-worker", "app restore", "app reopen"]
    assert not (world.releases.root / "source-revision").exists()
    assert world.releases.finished() == [OLD], "the failed release is not one to go back to"


def test_a_new_worker_that_does_not_serve_is_replaced_by_the_version_before(world) -> None:
    world.healthy = False
    _release(world.releases, NEW, **{"openprogram/runtime/loop.py": "new"})
    with pytest.raises(dev_release.ApplyError, match="did not become healthy"):
        world.apply(NEW)
    assert world.starts == [("replace-worker", NEW), ("openprogram worker restart", OLD)]
    assert world.releases.named() == OLD


def test_an_apply_ended_after_the_switch_is_completed_by_the_next(world, monkeypatch) -> None:
    """The pointer moved and the App was replaced and closed, and then the deploy was killed."""
    _release(world.releases, NEW, **{"openprogram/runtime/loop.py": "new"})
    world.releases.point(world.releases.interpreter(NEW))
    (world.shell / "swapped").touch()
    (world.shell / "reopen").write_text("front")
    assert dev_release.reuse(world.releases, BUILT_FROM) == NEW  # so it is not built again
    result = world.apply(NEW)
    assert world.calls == [("replace-worker", NEW), ("app reopen", NEW)]
    assert result["restarted"] == ["worker", "app"] and "an earlier deploy closed it" in result["summary"]
    # The same when only the App had been replaced: the Worker still runs under the one before.
    (world.shell / "swapped").touch()
    assert world.apply(NEW)["reason"] == "the App it runs under was replaced"


def test_a_repeated_deploy_that_fails_goes_back_to_what_the_worker_runs(world) -> None:
    """The first one was killed after the pointer moved, so the pointer names the release that does not start."""
    _release(world.releases, NEW, **{"openprogram/runtime/loop.py": "new"})
    world.releases.point(world.releases.interpreter(NEW))
    world.ready = False
    with pytest.raises(dev_release.ApplyError, match="did not get ready"):
        world.apply(NEW)
    assert world.releases.named() == OLD and world.releases.finished() == [OLD]


def test_a_new_shell_that_fails_keeps_the_pages_the_worker_had_taken_over(world) -> None:
    _release(world.releases, NEW, **{FRONTEND + "chat.html": "new"})
    world.releases.point(world.releases.interpreter(NEW))
    world.note(OLD, NEW)
    world.new_shell()
    world.ready = False
    with pytest.raises(dev_release.ApplyError, match="did not get ready"):
        world.apply(NEW)
    assert world.releases.named() == NEW and world.releases.finished() == [OLD, NEW]


def test_what_the_worker_reads_and_the_version_before_are_kept(world, monkeypatch) -> None:
    for name in (NEW, NEXT):
        _release(world.releases, name, **{FRONTEND + "chat.html": name})
    world.note(OLD, NEXT)
    newest = _release(world.releases, "20260104T000000Z-dddddd", **{FRONTEND + "chat.html": "newest"})
    apply = dev_release.Apply(world.releases, newest, "f" * 40)
    apply.prune()
    assert world.releases.finished() == [OLD, NEXT, newest]
    assert not world.releases.version(NEW).exists()


def test_the_switch_holds_the_lock_also_without_the_script_that_started_it(world, tmp_path, monkeypatch) -> None:
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "pid").write_text("1\n")
    parent = [77]
    ends = []

    def run(_self) -> dict:
        assert (lock / "pid").read_text() == f"{os.getpid()}\n"
        parent[:] = ends or parent
        return {"url": "u", "summary": "s", "seconds": 1.0, "phases": []}

    monkeypatch.setattr(dev_release.Apply, "run", run)
    monkeypatch.setattr(os, "getppid", lambda: parent[0])
    command = ["apply", "--runtime", str(world.releases.root), "--release", OLD, "--revision", "f" * 40, "--lock", str(lock)]
    assert dev_release.main(command) == 0
    assert (lock / "pid").read_text() == "77\n", "the script that still runs lets it go itself"
    ends.append(1)  # The script ended during the switch.
    assert dev_release.main(command) == 0 and not lock.exists()


def test_a_successor_of_an_interrupted_deploy_does_not_wait_on_when_nothing_restarts(world, monkeypatch) -> None:
    cancelled = []
    monkeypatch.setattr(lifecycle, "cancel_successor", lambda: cancelled.append(True))
    assert world.apply(OLD)["restarted"] == [] and cancelled == [True]


# The one worker start -------------------------------------------------------------------


@pytest.fixture
def workers(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr("openprogram.host.worker.process.explicit_web_port", lambda: (PORT, "ui.web_port"))
    monkeypatch.setattr("openprogram.host.worker.process.current_worker_pid", lambda: 100)
    monkeypatch.setattr(lifecycle, "cancel_successor", lambda: calls.append("cancel"))
    monkeypatch.setattr(lifecycle, "prepare_successor", lambda **_options: calls.append("prepare") or True)
    monkeypatch.setattr(lifecycle, "hand_over", lambda: calls.append("hand over") or True)
    monkeypatch.setattr(lifecycle, "restart_worker", lambda: calls.append("restart") or 0)
    monkeypatch.setattr(lifecycle, "spawn_detached", lambda: calls.append("start") or 0)
    monkeypatch.setattr(services, "install", lambda: calls.append("install") or 0)
    monkeypatch.setattr(services, "is_supported", lambda: True)
    monkeypatch.setattr(services, "is_installed", lambda: True)
    monkeypatch.setattr(services, "runs_two_workers", lambda: True)
    return calls


def test_the_worker_is_handed_over(workers) -> None:
    assert dev_release.replace_worker(PORT) == 0
    assert workers == ["cancel", "prepare", "hand over"]


def test_nothing_is_stopped_when_the_successor_is_not_ready(workers, monkeypatch) -> None:
    monkeypatch.setattr(lifecycle, "prepare_successor", lambda **_options: False)
    assert dev_release.replace_worker(PORT) == dev_release.NOT_READY
    assert workers == ["cancel"]


def test_a_manager_that_runs_one_worker_restarts_it(workers, monkeypatch) -> None:
    monkeypatch.setattr(services, "runs_two_workers", lambda: False)
    assert dev_release.replace_worker(PORT) == 0 and workers == ["cancel", "restart"]


def test_the_first_deploy_installs_the_login_service_and_a_stopped_worker_is_started(workers, monkeypatch) -> None:
    monkeypatch.setattr("openprogram.host.worker.process.current_worker_pid", lambda: None)
    assert dev_release.replace_worker(PORT) == 0 and workers == ["cancel", "start"]
    workers.clear()
    monkeypatch.setattr(services, "is_installed", lambda: False)
    assert dev_release.replace_worker(PORT) == 0 and workers == ["cancel", "install"]


@pytest.mark.parametrize("backend, two", [("launchd", True), ("systemd", False), ("windows", False)])
def test_which_service_managers_run_a_successor(monkeypatch, backend, two) -> None:
    import importlib

    module = importlib.import_module(f"openprogram.operations.worker.services.{backend}")
    monkeypatch.setattr(services, "_backend", lambda: module)
    monkeypatch.setattr(module, "is_installed", lambda: True)
    assert services.runs_two_workers() is two


# The terminal UI --------------------------------------------------------------------


def test_each_release_opens_its_own_terminal_ui(releases, monkeypatch) -> None:
    from openprogram.interfaces.cli import ink

    monkeypatch.setattr(sys, "prefix", str(releases.prefix(OLD)))
    _release(releases, NEW)
    releases.point(releases.interpreter(NEW))
    site = Path(os.path.realpath(releases.site_packages(OLD)))
    node = site / "playwright/driver/node"
    node.parent.mkdir(parents=True)
    node.write_text("node")
    entry = ink._resolve_cli_entry()
    assert (os.path.realpath(entry), os.path.realpath(ink._resolve_node())) == (
        str(site / "openprogram/interfaces/cli/dist/index.mjs"), str(node))


@pytest.mark.parametrize("answer, code", [("something else", 0), ("OpenProgram Ink TUI ready", 1)])
def test_a_release_whose_terminal_ui_does_not_start_is_not_finished(releases, monkeypatch, answer, code) -> None:
    prefix = releases.version(NEW) / CPYTHON
    site = prefix / "lib/python3.12/site-packages"
    node = site / "playwright/driver/node"
    node.parent.mkdir(parents=True)
    node.write_text(f"#!/bin/sh\necho {answer}\nexit {code}\n")
    node.chmod(0o755)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(library_readiness, "library_root", lambda: site.parent)
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        dev_release.finish(releases, {**BUILT_FROM, "revision": NEW})
    assert NEW not in releases.finished()
