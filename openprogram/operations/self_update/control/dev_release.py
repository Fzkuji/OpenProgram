"""Install and switch the releases of the development runtime (``host/_platform/dev_releases.py``).

``scripts/local-instances/refresh-dev-instance.sh`` builds and calls these in turn:

``reuse``   the release in use, when it was built from the same inputs
``stage``   a new release: a copy of the one in use, for the packages to be installed into,
            or with other pages in it when only those changed
``finish``  its bytecode, the first-use checks of its libraries, and its record
``apply``   compare it with what the running Worker loaded, by the rules of
            ``self_update/versions/impact.py``, and restart only what differs

``apply`` moves the pointer before it starts anything and moves it back when
the new Worker does not serve. Every step of it can be repeated: what differs
is asked again of the running Worker, so a deploy that was interrupted is
completed by the next one.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress

from openprogram.host._platform import dev_releases, served_version
from openprogram.host._platform.dev_releases import Releases
from openprogram.host._platform.filesystem import replace_file, write_json_atomic
from openprogram.operations.self_update.versions import impact

#: What a release is built from: two with the same values hold the same files.
INPUTS = ("package", "dependencies", "sidecar", "helper")
#: What its packages are built from, the exported pages and documentation left out.
CODE = "code"
PAGES = "openprogram/interfaces/server/_frontend"
REVISION = "openprogram/_build_revision.txt"
RESULT = "deploy.json"
PORT = 18200
#: The successor imports beside the serving Worker, so on a busy computer waiting longer costs nothing.
READY_SECONDS = 480.0
HEALTHY_SECONDS = 300.0
#: The Worker looks at the pointer every two seconds (``interfaces/server/frontend.py``).
TAKE_OVER_SECONDS = 60.0
NOT_READY = 3
NOT_RUNNING = "it was not running"
#: Why the Worker was restarted, in Chinese; the result of a deploy keeps both.
_REASONS_ZH = {
    NOT_RUNNING: "它没有在运行",
    "its login service was not installed": "没有安装它的登录服务",
    "what it runs cannot be compared": "无法比较它运行的内容",
    "the App it runs under was replaced": "启动它的 App 已被替换",
    "it did not take over the new files by itself": "它没有自行接管新文件",
}
_NATIVE = (".so", ".dylib")


class ApplyError(RuntimeError):
    """The release could not be put in place; what ran before it runs again or still."""


# Installing beside what runs ---------------------------------------------------


def reuse(releases: Releases, inputs: dict[str, str]) -> str | None:
    """The release in use when it was built from ``inputs``; an empty value is an unknown one."""
    name = releases.in_use()
    if name is None or not inputs or not all(inputs.values()):
        return None
    record = releases.record(name)
    return name if all(record.get(key) == value for key, value in inputs.items()) else None


def stage(releases: Releases, pristine: Path) -> Path:
    """Start a release and return its interpreter.

    Copy the prefix in use, or the ``pristine`` interpreter's before the first
    release and when that is another Python than the release in use has."""
    if releases.folder.is_dir():
        kept = {*releases.finished(), releases.named(), *served_version.needed_by_worker(releases)}
        for path in releases.folder.iterdir():
            if path.name not in kept:
                shutil.rmtree(path, ignore_errors=True)  # An interrupted install, or removal.
    present = releases.in_use()
    changed = present is not None and pristine.is_file() and releases.prefix(present).name != pristine.parent.parent.name
    if present is not None and pristine.is_file():
        # The helper loads its library from the Python the release in use was made
        # with until this deploy builds it again.
        needed = {pristine.parent.parent.name, releases.prefix(present).name}
        for path in (releases.root / "python").glob("cpython-*"):
            if path.name not in needed and path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
    if present is None or changed:
        interpreter = pristine
        source = pristine.parent.parent
    else:
        interpreter, source = releases.python(present), releases.prefix(present)
    release = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)
    target = releases.version(release) / source.name
    target.parent.mkdir(parents=True)
    _copy_prefix(source, target)
    _name_interpreter(target / "bin", source, target)
    for record in target.glob("lib/python3*/__pycache__/openprogram-*.json"):
        record.unlink()  # They name the prefix they were made for; ``finish`` writes this one's.
    return target / interpreter.relative_to(source)


def replace_pages(site: Path, pages: Path, revision: str) -> None:
    """Give a staged release other exported pages: what installing a wheel with them would leave.

    Nothing is written into a file: outside macOS it may be the running release's too."""
    shutil.rmtree(site / PAGES)
    # The wheel has no hidden files: its ``_frontend`` patterns (pyproject.toml) match none.
    shutil.copytree(pages, site / PAGES, ignore=shutil.ignore_patterns(".*"))
    staged = site / f"{REVISION}.tmp"
    staged.write_text(revision + "\n", encoding="ascii")
    replace_file(staged, site / REVISION)
    record = next(site.glob("openprogram-*.dist-info/RECORD"))
    with open(record, encoding="utf-8", newline="") as stream:
        rows = [row for row in csv.reader(stream) if row and not row[0].startswith(PAGES + "/") and row[0] != REVISION]
    for path in [site / REVISION, *sorted(path for path in (site / PAGES).rglob("*") if path.is_file())]:
        content = path.read_bytes()
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode("ascii")
        rows.append([path.relative_to(site).as_posix(), f"sha256={digest}", str(len(content))])
    staged = record.with_name("RECORD.tmp")
    with open(staged, "w", encoding="utf-8", newline="") as stream:
        csv.writer(stream, lineterminator="\n").writerows(rows)
    replace_file(staged, record)


def _copy_prefix(source: Path, target: Path) -> None:
    """Copy a Python prefix without copying its data, native libraries included.

    macOS checks a native library the first time each file of it is loaded,
    which takes tens of seconds for all of them, so those stay the same files.
    Installing replaces files and never writes into them.
    """
    if _clone_folder(source, target):
        for folder, _folders, names in os.walk(source):
            for name in names:
                original = Path(folder, name)
                if name.endswith(_NATIVE) and not original.is_symlink():
                    copy = target / original.relative_to(source)
                    copy.unlink()
                    _link(original, copy)
    else:
        shutil.copytree(source, target, symlinks=True, copy_function=_link)


def _clone_folder(source: Path, target: Path) -> bool:
    """APFS clones a folder in one call, in a tenth of the time of its files one by one."""
    if sys.platform != "darwin":
        return False
    import ctypes

    clone = getattr(ctypes.CDLL(None, use_errno=True), "clonefile", None)
    return clone is not None and clone(os.fsencode(source), os.fsencode(target), 0) == 0


def _link(source: str | Path, target: str | Path) -> None:
    try:
        os.link(source, target, follow_symlinks=False)
    except OSError:  # Another volume, or a filesystem without links.
        shutil.copy2(source, target, follow_symlinks=False)


def _name_interpreter(commands: Path, source: Path, target: Path) -> None:
    """The commands in ``bin/`` name the interpreter that runs them; make it this release's."""
    old, new = os.fsencode(source) + b"/", os.fsencode(target) + b"/"
    for path in commands.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        with open(path, "rb") as stream:
            if stream.read(2) != b"#!":
                continue
            # A path too long for the first line, or with a space in it, is in the second one, after ``#!/bin/sh``.
            head, rest = b"#!" + stream.readline() + stream.readline(), stream.read()
        if old in head:
            staged = path.with_name(f".{path.name}.tmp")
            staged.write_bytes(head.replace(old, new) + rest)
            shutil.copymode(path, staged)
            replace_file(staged, path)


def finish(releases: Releases, values: dict[str, str]) -> None:
    """Prepare what the packages of this interpreter's release cost a first start, then record it."""
    from openprogram.operations.worker import library_readiness

    prefix = Path(os.path.realpath(sys.prefix))
    release = prefix.parent.name
    if prefix.parent != Path(os.path.realpath(releases.version(release))):
        raise ValueError("a release is finished by its own interpreter")
    present = releases.in_use()
    before = releases.record(present) if present is not None else {}
    site = library_readiness.library_root() / "site-packages"
    _probe_terminal_ui(site)
    if present is not None:
        _keep_bytecode(releases.site_packages(present), site)
    # The Worker runs with -B: without these files every start compiles the whole package.
    subprocess.run([sys.executable, "-I", "-m", "compileall", "-q", "-j", "2", "-x", r"[\\/]_frontend[\\/]",
                    str(site / "openprogram")], stdout=subprocess.DEVNULL)
    if before.get("dependencies") == values["dependencies"]:
        library_readiness.carry_over(releases.site_packages(present).parent, site.parent)
    else:
        library_readiness.main()
    releases.write_record(release, {**values, "built_from": values["revision"], "prefix": prefix.name, "created": time.time(),
                                    "interpreter": f"bin/{Path(sys.executable).name}"})


def _probe_terminal_ui(site: Path) -> None:
    """Start the release's terminal UI without a Worker or a terminal; a release it fails in is not finished."""
    bundle, node = dev_releases.terminal_ui(site)
    probe = subprocess.run([str(node), str(bundle), "--probe"], check=True, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
    if probe.stdout.strip() != "OpenProgram Ink TUI ready":
        raise ValueError("the terminal UI of this release did not start")


def _keep_bytecode(before: Path, after: Path) -> None:
    """Give each module that did not change the time and the bytecode it had in the release before."""
    try:
        old, new = impact.installed_hashes(before), impact.installed_hashes(after)
    except OSError:
        return
    for name, digest in new.items():
        if not name.endswith(".py") or not digest or old.get(name) != digest:
            continue
        source, target = before / name, after / name
        compiled = Path(importlib.util.cache_from_source(str(source)))
        copy = Path(importlib.util.cache_from_source(str(target)))
        try:
            info = source.stat()
            os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
            if compiled.is_file():
                copy.parent.mkdir(exist_ok=True)
                copy.unlink(missing_ok=True)
                _link(compiled, copy)
        except OSError:
            continue  # It is compiled again.


# Putting a release in place ------------------------------------------------------


def _running(releases: Releases, pid: int | None) -> tuple[str, str] | None:
    """``(loaded, serving)`` of the Worker ``pid``; None for one that runs from no release."""
    try:
        found = json.loads((releases.root / served_version.RECORD).read_text(encoding="utf-8"))
        return (str(found["loaded"]), str(found["serving"])) if pid is not None and found["pid"] == pid else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class Apply:
    """One ``apply``: the switch, its way back, and what it did."""

    def __init__(self, releases: Releases, release: str, revision: str, *, port: int = PORT,
                 app_script: Path | None = None, phases: list[tuple[str, float]] | None = None,
                 worker_python: str = "") -> None:
        self.releases, self.release, self.revision, self.port = releases, release, revision, port
        self.app_script, self.worker_python = app_script, worker_python
        self.phases = list(phases or [])
        self.shell = releases.root.parent / "desktop-shell"

    def say(self, text: str) -> None:
        print(f"[dev refresh {time.strftime('%H:%M:%S')}] {text}", flush=True)

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        began = time.monotonic()
        yield
        self.phases.append((name, time.monotonic() - began))

    def worker_pid(self) -> int | None:
        from openprogram.host.worker.process import current_worker_pid

        return current_worker_pid()

    def app(self, action: str) -> None:
        if self.app_script is not None:
            subprocess.run(["bash", str(self.app_script), action], check=True)

    def new_shell(self) -> bool:
        return self.app_script is not None and (self.shell / "staged").is_dir()

    def swapped_shell(self) -> bool:
        """Whether an interrupted deploy replaced the App under the Worker that still runs."""
        return self.app_script is not None and (self.shell / "swapped").exists()

    def run(self) -> dict:
        pid = self.worker_pid()
        running = _running(self.releases, pid)
        new_shell = self.new_shell()
        shell = new_shell or self.swapped_shell()
        found = impact.between_releases(self.releases, running and running[0], self.release,
                                        others=[("app", "app")] if shell else [])
        before = self.way_back(running)
        if pid is None:
            why = NOT_RUNNING
        elif self.login_service_missing():
            why = "its login service was not installed"
        elif "unknown" in found.parts:
            why = "what it runs cannot be compared"
        elif found.restarts_worker:
            why = "changed: " + ", ".join(part for part in found.parts if part != "app")
        elif shell:
            # macOS gives the Worker its permissions through the App bundle it was started from.
            why = "the App it runs under was replaced"
        else:
            why = ""
        if not why:
            self.cancel_left_over()
        app_replaced = False
        try:
            if new_shell:
                self.say("installing the App")
                app_replaced = True
                with self.phase("App"):
                    self.app("swap")
            self.point(before)
            if why:
                self.say(f"restarting the dev worker ({why})")
                with self.phase("Worker"):
                    self.replace_worker()
            elif running[1] != self.release:
                self.say("the running dev worker takes over the new files")
                with self.phase("take over"):
                    taken = self.wait(TAKE_OVER_SECONDS, lambda: (_running(self.releases, pid) or ("", ""))[1] == self.release)
                if not taken:
                    why = "it did not take over the new files by itself"
                    self.say(f"restarting the dev worker ({why})")
                    with self.phase("Worker"):
                        self.replace_worker()
        except BaseException:
            self.go_back(before, pid, app_replaced)
            raise
        (self.shell / "swapped").unlink(missing_ok=True)
        app_closed = (self.shell / "reopen").exists()
        self.app("reopen")
        with self.phase("clean up"):
            self.prune()
        return self.record(found, why, app_replaced, app_closed)

    def cancel_left_over(self) -> None:
        """A successor an interrupted deploy started has other code than this release; ``replace_worker`` does the same."""
        from openprogram.operations.worker import lifecycle

        lifecycle.cancel_successor()

    def way_back(self, running: tuple[str, str] | None) -> str | None:
        """What the pointer named before this deploy.

        An interrupted deploy left it on this very release; then it is what the Worker still serves."""
        if running is not None and running[1] != self.release == self.releases.named():
            try:
                return self.releases.interpreter(running[1])
            except (OSError, ValueError):
                pass  # Its record is gone: there is nothing else to go back to.
        return os.readlink(self.releases.pointer) if self.releases.pointer.is_symlink() else None

    def login_service_missing(self) -> bool:
        from openprogram.operations.worker import services

        return services.is_supported() and not services.is_installed()

    def point(self, before: str | None) -> None:
        write_json_atomic(self.releases.root / "runtime-manifest.json", {
            "python": self.releases.pointer.relative_to(self.releases.root).as_posix(),
            "worker_python": self.worker_python or self.releases.pointer.relative_to(self.releases.root).as_posix(),
        })
        target = self.releases.interpreter(self.release)
        if target != before:
            self.releases.point(target)

    def _openprogram(self, *arguments: str) -> int:
        """Run a command of the release the pointer names, as every later start does."""
        return subprocess.run([str(self.releases.pointer), "-I", "-B", "-m", *arguments]).returncode

    def replace_worker(self) -> None:
        code = self._openprogram("openprogram.operations.self_update.control.dev_release", "replace-worker", "--port", str(self.port))
        if code == NOT_READY:
            raise ApplyError("the new Worker did not get ready beside the running one")
        if code != 0:
            raise ApplyError(f"the Worker could not be started (exit {code})")
        if not self.wait(HEALTHY_SECONDS, self.serves):
            raise ApplyError(f"the new Worker did not become healthy on port {self.port}")

    def serves(self) -> bool:
        from openprogram.operations.worker.dev_instance import healthy

        found = _running(self.releases, self.worker_pid())
        return found is not None and found[0] == self.release and healthy(self.port)

    def wait(self, seconds: float, condition: Callable[[], bool]) -> bool:
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)
        return True

    def go_back(self, before: str | None, pid: int | None, app_replaced: bool) -> None:
        """Leave what ran before this deploy running."""
        self.say("the deploy failed; the version before it goes on" if pid is not None else "the deploy failed")
        if before is not None:
            self.releases.point(before)
        if self.releases.named() != self.release:
            # Not finished any more: the next deploy removes it, and keeps the one before for going back.
            (self.releases.version(self.release) / dev_releases.RECORD).unlink(missing_ok=True)
        try:
            if app_replaced:
                self.app("restore")
            if before is not None and pid is not None and self.worker_pid() != pid:
                from openprogram.operations.worker.dev_instance import healthy

                self._openprogram("openprogram", "worker", "restart")
                back = self.wait(HEALTHY_SECONDS, lambda: self.worker_pid() is not None and healthy(self.port))
                self.say("the version before it serves again" if back else "the version before it does not answer either")
        finally:
            self.app("reopen")

    def prune(self) -> None:
        """Keep the release in use, the one before it, and what the Worker reads."""
        finished = self.releases.finished()
        keep = {self.release, *served_version.needed_by_worker(self.releases)}
        keep.update([name for name in finished if name != self.release][-1:])
        for name in finished:
            if name not in keep:
                # Without its record it is an interrupted install, which the next deploy removes.
                (self.releases.version(name) / dev_releases.RECORD).unlink(missing_ok=True)
                shutil.rmtree(self.releases.version(name), ignore_errors=True)

    def record(self, found: impact.Impact, why: str, app_replaced: bool, app_closed: bool) -> dict:
        built = self.releases.record(self.release)
        self.releases.write_record(self.release, {**built, "revision": self.revision})
        restarted = [name for name, did in (("worker", bool(why)), ("app", app_closed)) if did]
        result = {
            # A commit that changed nothing installed is served by a release built from an earlier one.
            "revision": self.revision, "release": self.release, "built_from": built.get("built_from"), "app_replaced": app_replaced, "url": f"http://127.0.0.1:{self.port}",
            "restarted": restarted, "reason": why, "changed": list(found.parts),
            "phases": [{"name": name, "seconds": round(seconds, 1)} for name, seconds in self.phases],
            "seconds": round(sum(seconds for _name, seconds in self.phases), 1), "finished_at": time.time(),
        }
        result["summary"], result["summary_zh"] = summary(result), summary_zh(result)
        write_json_atomic(self.releases.root.parent / RESULT, result)
        marker = self.releases.root / "source-revision"
        staged = marker.with_name(f".{marker.name}.tmp")
        staged.write_text(self.revision + "\n", encoding="ascii")
        replace_file(staged, marker)
        return result


def summary(result: dict) -> str:
    """What a deploy restarted and why, in one sentence."""
    changed, reason = ", ".join(result["changed"]), result["reason"]
    if "worker" not in result["restarted"]:
        did = f"nothing restarted; new files served: {changed}" if changed else "nothing restarted; nothing it runs changed"
    elif reason == NOT_RUNNING:
        did = f"started the Worker once ({reason})"
    else:
        did = f"restarted the Worker once ({reason})"
    if "app" in result["restarted"]:
        return f"{did}; restarted the App" + (" (its shell changed)" if result["app_replaced"] else " (an earlier deploy closed it)")
    return f"{did}; replaced the App, which was closed" if result["app_replaced"] else did


def summary_zh(result: dict) -> str:
    """:func:`summary` in Chinese."""
    changed, reason = "、".join(result["changed"]), result["reason"]
    why = _REASONS_ZH.get(reason) or "发生变化的部分：" + "、".join(part for part in result["changed"] if part != "app")
    if "worker" not in result["restarted"]:
        did = f"没有重启；已提供新文件：{changed}" if changed else "没有重启；它运行的内容没有变化"
    elif reason == NOT_RUNNING:
        did = f"已启动 Worker 一次（{why}）"
    else:
        did = f"已重启 Worker 一次（{why}）"
    if "app" in result["restarted"]:
        return f"{did}；已重启 App" + ("（它的外壳有变化）" if result["app_replaced"] else "（之前的部署关闭了它）")
    return f"{did}；已替换 App，它当时没有打开" if result["app_replaced"] else did


def replace_worker(port: int) -> int:
    """Start the Worker of this release in place of the running one, once."""
    from openprogram.host.worker.process import current_worker_pid, explicit_web_port
    from openprogram.operations.worker import lifecycle, services
    from openprogram.state.user.preferences import set_ui_ports

    if (explicit_web_port() or (None,))[0] != port:
        set_ui_ports(web_port=port)
    lifecycle.cancel_successor()  # One an interrupted deploy left waiting.
    if services.is_supported() and not services.is_installed():
        return services.install()
    if current_worker_pid() is not None and services.runs_two_workers():
        if not lifecycle.prepare_successor(ready_seconds=READY_SECONDS):
            return NOT_READY  # The running Worker goes on; nothing was stopped.
        if lifecycle.hand_over():
            return 0
    if current_worker_pid() is None:
        return lifecycle.spawn_detached()
    return lifecycle.restart_worker()


@contextmanager
def _held(lock: Path | None) -> Iterator[None]:
    """Name this process in the deploy lock: the switch goes on when only the script that started it is ended."""
    if lock is None:
        yield
        return
    script = os.getppid()

    def name(pid: int) -> None:
        staged = lock / f"pid.{os.getpid()}"
        staged.write_text(f"{pid}\n", encoding="ascii")
        replace_file(staged, lock / "pid")

    name(os.getpid())
    try:
        yield
    finally:
        if os.getppid() == script:
            with suppress(OSError):  # The switch is done; without its folder there is no lock to give back.
                name(script)  # It still holds the lock, so no waiting deploy takes it from a process that ended.
        else:
            shutil.rmtree(lock, ignore_errors=True)


def _phases(path: str) -> list[tuple[str, float]]:
    if not path:
        return []
    rows = (line.split("\t") for line in Path(path).read_text(encoding="utf-8").splitlines())
    return [(name, float(seconds)) for name, seconds in rows]


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("reuse", "stage", "finish", "apply"):
        action = actions.add_parser(name)
        action.add_argument("--runtime", type=Path, required=True)
        if name in ("reuse", "finish"):
            for key in (*INPUTS, CODE):
                action.add_argument(f"--{key}")
        if name in ("finish", "apply"):
            action.add_argument("--revision", required=True)
        if name == "stage":
            action.add_argument("--python", type=Path, required=True)
            action.add_argument("--pages", type=Path)
            action.add_argument("--revision")
        if name == "apply":
            action.add_argument("--release", required=True)
            action.add_argument("--port", type=int, default=PORT)
            action.add_argument("--app-script", type=Path)
            action.add_argument("--lock", type=Path)
            action.add_argument("--worker-python", default="")
            action.add_argument("--phases", default="")
    actions.add_parser("replace-worker").add_argument("--port", type=int, required=True)
    options = parser.parse_args(arguments)
    if options.action == "replace-worker":
        return replace_worker(options.port)
    releases = Releases(options.runtime.absolute())
    if options.action == "reuse":
        # Those that are named: ``code`` and ``dependencies`` are the same when only pages changed.
        named = {key: getattr(options, key) for key in (*INPUTS, CODE)}
        found = reuse(releases, {key: value for key, value in named.items() if value is not None})
        print(releases.python(found) if found else "")
    elif options.action == "stage":
        python = stage(releases, options.python)
        if options.pages is not None:
            replace_pages(next(python.parent.parent.glob("lib/python3*/site-packages")), options.pages, options.revision)
        print(python)
    elif options.action == "finish":
        finish(releases, {"revision": options.revision, **{key: getattr(options, key) or "" for key in (*INPUTS, CODE)}})
    else:
        try:
            with _held(options.lock):
                result = Apply(releases, options.release, options.revision, port=options.port, app_script=options.app_script,
                               phases=_phases(options.phases), worker_python=options.worker_python).run()
        except (ApplyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"the development instance was not switched: {exc}", file=sys.stderr)
            return 1
        times = ", ".join(f"{item['name']} {item['seconds']:g} s" for item in result["phases"])
        print(f"refreshed the development instance ({result['url']}) from {options.revision}: "
              f"{result['summary']}; {result['seconds']:g} s ({times})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
