"""Update a real installation to this checkout, with something broken at each step.

An older version is installed in a temporary folder the way an installer
leaves it: a sealed version with the product's own Python, its repository, the
launcher, and a running worker. This checkout is published to a local folder
as a release is. The old version then updates as it does in the App: its own
updater first, and when that fails the App shell's route (``code-update.js``),
run by Node from this checkout.

    .venv/bin/python scripts/testing/update_drill.py --from v1.15.5
    .venv/bin/python scripts/testing/update_drill.py --from HEAD --fault repository --fault switch-killed
    .venv/bin/python scripts/testing/update_drill.py --from HEAD --fault all
    .venv/bin/python scripts/testing/update_drill.py --from HEAD --change pages

``--change`` is what the published version changes beside the checkout's own
differences: new pages have to go in without the worker ending, changed code
restarts it. For how long nothing answered is measured and printed.

The checkout's base (the product's Python with its packages) and frontend are
built first, from a copy of the newest version installed on this computer: what
the commit leaves unchanged is cloned, as in an update. The older version gets
the base it was released with, built the same way when no installation here has
it, and never the checkout's: a new base has to come in with the update.
``--runtime`` names the folder all this is built in, or was built in by an
earlier drill.
Nothing outside the temporary folder is written: it has its own home, profile
and port.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

REPOSITORY = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY))

from openprogram.host._platform import runtime_layout as paths  # noqa: E402
from openprogram.operations.self_update.official import channel as channels  # noqa: E402
from openprogram.operations.self_update.official import publish, signing  # noqa: E402
from openprogram.operations.self_update.official import repository as release_repository  # noqa: E402
from openprogram.operations.self_update.versions import build, pointer, removal, store  # noqa: E402

KEYS = "openprogram/operations/self_update/official/signing.py"
FINISH_SECONDS = 420
OWN_UPDATER = "its own updater"
BY_ITSELF = "the interrupted update itself"
# One more line in a file of each kind (versions/impact.py).
CHANGES = {
    "pages": "chat.html",
    "outer": "openprogram/interfaces/server/frontend.py",
    "core": "openprogram/runtime/__init__.py",
}
# New pages may not stop the worker, not even for a moment.
PAGES_OUTAGE_SECONDS = 2


# In a folder of build_runtime: the id of the version, once it is built.
BUILT = "built"


class DrillFailed(RuntimeError):
    """The installation did not end on the new version."""


def say(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def git(where: Path, *arguments: str, **options) -> str:
    environment = {**os.environ, "GIT_AUTHOR_NAME": "drill", "GIT_AUTHOR_EMAIL": "drill@example.invalid",
                   "GIT_COMMITTER_NAME": "drill", "GIT_COMMITTER_EMAIL": "drill@example.invalid"}
    return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *arguments], cwd=where,
                          env=environment, check=True, capture_output=True, text=True, encoding="utf-8", **options).stdout.strip()


def clone_tree(source: Path, target: Path) -> None:
    """A copy that takes no space where the filesystem can do that."""
    target.parent.mkdir(parents=True, exist_ok=True)
    flag = ["-c"] if sys.platform == "darwin" else ["--reflink=auto"]
    subprocess.run(["cp", *flag, "-R", "-p", str(source), str(target)], check=True)


class RangeHandler(SimpleHTTPRequestHandler):
    """Static files with ``Range``, as GitHub serves them; ``cut`` drops connections half way."""

    cut = 0

    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        path = Path(self.translate_path(self.path))
        if not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        wanted = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
        body = data[int(wanted[1]):int(wanted[2]) + 1] if wanted else data
        self.send_response(206 if wanted else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if wanted and type(self).cut > 0:
            type(self).cut -= 1
            body = body[:len(body) // 2]
            self.close_connection = True
        self.wfile.write(body)


class _Ok(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_arguments) -> None:
        pass


def own_silence(worker: list[tuple[float, float]], computer: list[tuple[float, float]]) -> tuple[float, float]:
    """The longest silence that was the worker's, and when it ended; less what the computer was silent itself."""
    longest = (0.0, 0.0)
    for begin, end in worker:
        both = sum(max(0.0, min(end, other_end) - max(begin, other_begin)) for other_begin, other_end in computer)
        longest = max(longest, (end - begin - both, end))
    return longest


class Outage:
    """Asks the worker all the time, and keeps the longest time without an answer.

    A busy computer, or a network filter on it, can hold back every new
    connection for seconds. So a server that does nothing is asked as well,
    and while that one is silent too, the silence is not the worker's.
    """

    def __init__(self, drill: Drill) -> None:
        self.ended, self._stop = "", threading.Event()
        self._nothing = ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
        threading.Thread(target=self._nothing.serve_forever, daemon=True).start()
        self._worker: list[tuple[float, float]] = []
        self._computer: list[tuple[float, float]] = []
        self._threads = [threading.Thread(target=self._watch, args=watched, daemon=True)
                         for watched in ((drill.port, self._worker), (self._nothing.server_port, self._computer))]
        for thread in self._threads:
            thread.start()

    def _watch(self, port: int, silences: list[tuple[float, float]]) -> None:
        answered = time.time()
        while not self._stop.is_set():
            if healthy(port):
                silences.append((answered, time.time()))
                answered = time.time()
            self._stop.wait(0.05)
        silences.append((answered, time.time()))

    def end(self) -> float:
        self._stop.set()
        for thread in self._threads:
            thread.join()
        self._nothing.shutdown()
        self._nothing.server_close()
        silent, at = own_silence(self._worker, [gap for gap in self._computer if gap[1] - gap[0] > 0.25])
        self.ended = time.strftime("%H:%M:%S", time.localtime(at))
        return silent


def healthy(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as response:
            return response.status == 200
    except OSError:
        return False


class Drill:
    def __init__(self, root: Path, *, base: Path, frontend: Path, old: str, old_base: Path, node: str, change: str) -> None:
        self.root, self.base, self.frontend, self.node, self.change = root, base, frontend, node, change
        self.home = root / "live"
        # A profile names the worker's service of this whole computer, so each drill has its own.
        profile = f"drill-{secrets.token_hex(4)}"
        self.state = self.home / f".openprogram-{profile}"
        self.layout = paths.for_state(self.state)
        self.served = root / "served"
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.environment = {
            **{name: os.environ[name] for name in ("PATH", "LANG", "TMPDIR", "USER", "LOGNAME", "SHELL") if name in os.environ},
            "HOME": str(self.home), "OPENPROGRAM_PROFILE": profile, "OPENPROGRAM_WEB_PORT": str(self.port),
            channels.POINTER_VARIABLE: "latest",
        }
        self.old_name, self.old_base = old, old_base

    # What is installed and what is published ------------------------------

    def prepare(self) -> None:
        source = self.root / "source"
        git(self.root, "clone", "--quiet", "--shared", "--no-checkout", str(REPOSITORY), str(source))
        key = self.root / "signing-key.pem"
        self.public = signing.generate_signing_key(key)
        self.pem = key.read_bytes()
        old, new = (git(REPOSITORY, "rev-parse", f"{name}^{{commit}}") for name in (self.old_name, "HEAD"))
        self.old = self._trusting(source, old, "installed")
        self.new = self._trusting(source, new, "published", CHANGES[self.change] if self.change != "pages" else None)
        self.new_frontend = self.root / "new-frontend"
        clone_tree(self.frontend, self.new_frontend)
        if self.change == "pages":
            page = self.new_frontend / CHANGES["pages"]
            _overwrite(page, page.read_bytes() + b"<!-- drill -->")

        self.layout.root.mkdir(parents=True)
        identity = build._base_id(source, self.new)
        git(source, "checkout", "--quiet", "--force", self.old)
        # The fallback belongs to the installed App, including when its Python updater fails.
        self.installed_shell = self.root / "installed-shell"
        shutil.copytree(source / "apps/desktop/shell", self.installed_shell)
        released = build._base_id(source, self.old)
        clone_tree(self.old_base, self.layout.base(released))
        if released != identity:
            say(f"{self.old_name} has the base {released}; the update brings {identity}")
        git(self.root, "init", "--quiet", "--bare", "--initial-branch=local", str(self.layout.repo))
        git(self.layout.repo, "fetch", "--quiet", str(source), f"{self.old}:refs/heads/local")
        git(self.layout.repo, "update-ref", "refs/heads/release", self.old)
        launcher = self.layout.launcher()
        launcher.parent.mkdir(parents=True)
        subprocess.run(["cc", "-O1", "-DOPENPROGRAM_LAUNCHER_EXEC", str(REPOSITORY / "scripts/release/runtime-launcher.c"),
                        "-o", str(launcher)], check=True, capture_output=True)
        shutil.copytree(REPOSITORY / "scripts/release/bootstrap", self.layout.root / "bootstrap")
        say(f"building the installed version from {self.old_name}")
        built = build.build_version(self.layout, build.BuildRequest(
            "drill-old", self.old, worktree=source, frontend_dir=self.frontend,
            official={"commit": self.old, "sequence": 1, "code_layer": "0" * 64}))
        self.old_version = built.version
        pointer.create(self.layout, pointer.Pointer(generation=1, version=built.version, base=built.base,
                                                    last_good=built.version, last_good_base=built.base, writer="drill"))
        git(source, "checkout", "--quiet", "--force", self.new)
        self._publish(source, identity)
        (self.layout.root / "repo-backups").mkdir()
        git(self.layout.repo, "bundle", "create", str(self.layout.root / "repo-backups" / "20260101T000000Z.bundle"),
            "refs/heads/local")
        clone_tree(self.home, self.root / "snapshot")

    def _trusting(self, source: Path, commit: str, name: str, changed_file: str | None = None) -> str:
        """The commit's files, trusting this drill's signing key, as a commit of its own."""
        git(source, "checkout", "--quiet", "--force", "--detach", commit)
        file = source / KEYS
        changed, count = re.subn(r'^(RELEASE_PUBLIC_KEYS[^=]*= )\(.*\)$', rf'\1("{self.public}",)',
                                 file.read_text(encoding="utf-8"), flags=re.MULTILINE)
        if count != 1:
            raise DrillFailed(f"{name}: {KEYS} has no single line of release keys")
        file.write_text(changed, encoding="utf-8")
        if changed_file is not None:
            with open(source / changed_file, "a", encoding="utf-8") as module:
                module.write("# drill\n")
            git(source, "add", changed_file)
        git(source, "add", KEYS)
        return git(source, "commit-tree", git(source, "write-tree"), "-m", f"{name} for the drill")

    def _publish(self, source: Path, identity: str) -> None:
        say("publishing this checkout")
        self.served.mkdir()
        state = self.root / "publisher"
        small = self.root / "small-base"
        python = paths.base_python(small)
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\n", encoding="utf-8")
        transport = channels.DirectoryTransport(self.served)
        live = publish.read_live(transport, trusted_keys=[self.public])
        here = release_repository.current_platform()
        for platform in publish.RUNTIME_PLATFORMS:
            publish.build_runtime_layer(self.base if platform == here else small, platform=platform, packs=self.served,
                                        state=state, live=live, base_name=identity, level=1)
        decision = publish.decide(source, self.new, live, state, transport=transport)
        publish.compose(source, self.new, self.new_frontend, live, decision, self.served, key_pem=self.pem,
                        summary="drill", level=1, trusted_keys=[self.public])
        # The installed version's own sequence is 1; a later publish counts on from it.
        live = publish.read_live(transport, trusted_keys=[self.public])
        decision = publish.decide(source, self.new, live, state, transport=transport)
        publish.compose(source, self.new, self.new_frontend, live, decision, self.served, key_pem=self.pem,
                        summary="drill", level=1, trusted_keys=[self.public])

    # One update -----------------------------------------------------------

    def restore(self) -> None:
        self.stop_everything()
        _unregister_macos_bundles(self.home)
        subprocess.run(["chmod", "-R", "u+w", str(self.home)], capture_output=True)
        shutil.rmtree(self.home)
        clone_tree(self.root / "snapshot", self.home)

    def processes(self) -> list[int]:
        """What names the drill's home, and everything those processes started: the browser an
        update checks the page with does not name it, and outlives whoever started it."""
        listing = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace").stdout
        mine = (str(self.home), os.path.realpath(self.home))
        found, children = [], {}
        for line in listing.splitlines():
            pid, parent = (int(number) for number in line.split(None, 2)[:2])
            children.setdefault(parent, []).append(pid)
            if any(path in line for path in mine) and pid != os.getpid():
                found.append(pid)
        for pid in found:  # grows while it is read
            found += [child for child in children.get(pid, ()) if child not in found]
        return found

    def stop_everything(self) -> None:
        if sys.platform == "darwin":
            jobs = [f"ai.openprogram.self-update.{record.name}" for record in (self.state / "self-updates").glob("su_*")]
            jobs += [plist.stem for plist in (self.home / "Library/LaunchAgents").glob("*.plist")]
            # Defined in the state folder; left loaded, it starts a worker again while the folder is removed.
            successor = self.state / "worker.successor.plist"
            if successor.is_file():
                jobs.append(plistlib.loads(successor.read_bytes())["Label"])
            for job in jobs:
                subprocess.run(["launchctl", "remove", job], capture_output=True)
        for _ in range(20):
            running = self.processes()
            if not running:
                return
            for pid in running:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            time.sleep(0.3)
        raise DrillFailed(f"processes of the drill do not end: {self.processes()}")

    def start_worker(self) -> None:
        log = open(self.state / "worker.log", "a", encoding="utf-8")
        subprocess.Popen([str(self.layout.launcher()), "-u", "-m", "openprogram", "worker", "run"], cwd=self.home,
                         env=self.environment, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)

    def answers(self) -> bool:
        return healthy(self.port)

    def wait_answer(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.answers():
                return True
            time.sleep(0.5)
        return False

    def own_updater(self, *arguments: str, before_end=None) -> dict:
        """``openprogram upgrade`` of the version ``current`` names, as the App runs it."""
        # The launcher repairs a damaged pointer itself; here the updater has to.
        try:
            version = pointer.read(self.layout).version
        except pointer.PointerError:
            version = self.old_version
        python = paths.venv_python(self.layout.version(version) / "venv")
        environment = {**self.environment, "OPENPROGRAM_DESKTOP_MANAGED_UPDATES": "1"}
        return self._json([str(python), "-I", "-B", "-m", "openprogram", "upgrade", *arguments, "--json",
                           "--from", str(self.served)], environment, before_end)

    def shell(self, action: str, before_end=None) -> dict:
        settings = self.root / "shell.json"
        data = self.root / "app-data"
        data.mkdir(exist_ok=True)
        settings.write_text(json.dumps({
            "shell": str(self.installed_shell), "root": str(self.layout.root), "appData": str(data),
            "shellVersion": "99.0.0", "keys": [self.public], "url": self.url}), encoding="utf-8")
        return self._json([self.node, str(Path(__file__).with_name("update_drill_shell.js")), str(settings), action],
                          self.environment, before_end)

    def _json(self, command: list[str], environment: dict, before_end=None) -> dict:
        with open(self.root / "updater.log", "a", encoding="utf-8") as log:
            try:
                process = subprocess.Popen(command, cwd=self.home, env=environment, stdout=subprocess.PIPE, stderr=log,
                                           stdin=subprocess.DEVNULL, text=True, encoding="utf-8", start_new_session=True)
            except OSError as exc:  # A Python that cannot be started at all.
                return {"ok": False, "message": str(exc)}
            if before_end is None:
                output, _ = process.communicate(timeout=3600)
            else:
                # What cuts the update short is over before anything starts again: it ends every
                # process of the drill, a worker started meanwhile too.
                with ThreadPoolExecutor(max_workers=1) as cutting:
                    cut = cutting.submit(before_end, process)
                    output, _ = process.communicate(timeout=3600)
                    cut.result()
        try:
            return json.loads(output.strip().splitlines()[-1])
        except (IndexError, ValueError):
            return {"ok": False, "message": f"no answer (exit {process.returncode}): {output[-300:]}"}

    def update(self) -> str:
        """What the App does on Update and Restart to update; which route brought the new version."""
        prepared = self.own_updater("--prepare")
        if prepared.get("prepared"):
            applied = self.own_updater("--apply-held")
            if applied.get("ok") and applied.get("applied") is not False:
                return OWN_UPDATER
            say(f"  its own switch did not work: {applied.get('detail') or applied}")
        else:
            say(f"  its own updater did not do it: {str(prepared.get('detail') or prepared)[:300]}")
        for action in ("prepare", "apply"):
            answer = self.shell(action)
            if not answer.get("ok"):
                raise DrillFailed(f"the App's route failed at {action}: {answer.get('message')}")
        return "the App's route"

    def worker_pid(self) -> str:
        try:
            return (self.state / "worker.pid").read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def switched(self) -> bool:
        try:
            return pointer.read(self.layout).version != self.old_version
        except pointer.PointerError:
            return False

    def arrived(self) -> bool:
        """The new version runs, answers, and its update is recorded as a success."""
        try:
            present = pointer.read(self.layout)
        except pointer.PointerError:
            return False
        official = (store.read_manifest(self.layout, present.version).get("official") or {}).get("commit")
        return (self._phase(present.version) == "succeeded" and official == self.new and not present.probation
                and self.answers())

    def check(self) -> None:
        """The new version answers, its update ended well, and the next update finds a free slot."""
        deadline = time.monotonic() + FINISH_SECONDS
        phase = ""
        while time.monotonic() < deadline:
            if self.arrived():
                return
            present = pointer.read_or_recover(self.layout)
            commit = store.read_manifest(self.layout, present.version)["commit"]
            phase = self._phase(present.version)
            if phase in ("rolled_back", "aborted", "needs_manual_recovery"):
                break
            time.sleep(1)
        raise DrillFailed(f"ended on {present.version} ({commit[:12]}), update {phase or 'unknown'}, "
                          f"{'answering' if self.answers() else 'silent'}: {self._reason(present.version)}")

    def check_next_update(self) -> None:
        """A healthy Worker can still have a broken updater. Ask the installed version."""
        root = self.state / "self-updates"
        if not (root / "held/running").is_dir() or (root / "other-component/data").read_bytes() != b"keep":
            raise DrillFailed("an update changed unrelated state")
        python = paths.venv_python(self.layout.version(pointer.read(self.layout).version) / "venv")
        probe = (
            "from pathlib import Path\n"
            "import sys\n"
            "from openprogram.operations.self_update.store import SelfUpdateStore\n"
            "if SelfUpdateStore(Path(sys.argv[1])).load_active() is not None:\n"
            "    sys.exit('the update slot is occupied')"
        )
        result = subprocess.run([str(python), "-I", "-B", "-c", probe, str(root)], cwd=self.home,
                                env=self.environment, capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise DrillFailed(f"the installed updater cannot check for another update: {result.stderr[-600:]}")

    def _records(self) -> list[dict]:
        found = []
        for path in (self.state / "self-updates").glob("su_*/state.json"):
            try:
                found.append({**json.loads(path.read_text(encoding="utf-8")), "id": path.parent.name})
            except ValueError:
                continue
        return sorted(found, key=lambda item: item.get("updated_at", 0))

    def _phase(self, _version: str) -> str:
        records = self._records()
        return records[-1]["phase"] if records else ""

    def _reason(self, _version: str) -> str:
        records = self._records()
        return str((records[-1].get("detail") or {}).get("error") or "")[:600] if records else ""

    def run(self, fault: str | None) -> tuple[str, float]:
        started = time.monotonic()
        self.restore()
        handler = type("Handler", (RangeHandler,), {"cut": 0})
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(handler, directory=str(self.served)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url, self.handler = f"http://127.0.0.1:{server.server_port}", handler
        try:
            if fault:
                FAULTS[fault](self)
            else:
                self._healthy_start()
                self._settled()
            outage, worker = Outage(self), self.worker_pid()
            try:
                # A switch cut short goes on by itself when the worker starts again.
                route = BY_ITSELF if self.switched() else self.update()
                if fault in BREAKS_UPDATER and route == OWN_UPDATER:
                    raise DrillFailed("this fault has no effect: the installed updater still works")
                self.check()
            finally:
                silent = outage.end()
            say(f"  nothing answered for {silent:.1f} s at most, until {outage.ended}")
            if fault is None and self.takes_pages_over:
                if self.worker_pid() != worker:
                    raise DrillFailed("new pages stopped the worker")
                if silent > PAGES_OUTAGE_SECONDS:
                    raise DrillFailed("the worker did not answer while new pages came in")
            if fault == "held-queue":
                self.check_next_update()
            return route, time.monotonic() - started
        finally:
            server.shutdown()
            self.stop_everything()

    @property
    def takes_pages_over(self) -> bool:
        """Whether only pages changed and the installed worker already follows the pointer."""
        return self.change == "pages" and (self.layout.root / "serving.json").is_file() and self.old_name == "HEAD"

    def _healthy_start(self) -> None:
        self.start_worker()
        if not self.wait_answer(180):
            raise DrillFailed("the installed version did not start")


    def _settled(self) -> None:
        """Wait until the start is over: what it loads for later answers would count as the update's silence."""
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if "] prewarm: " in (self.state / "worker.log").read_text(encoding="utf-8", errors="replace"):
                return
            time.sleep(1)


# What is broken before or during the update -------------------------------------


def _site(drill: Drill) -> Path:
    manifest = store.read_manifest(drill.layout, drill.old_version)
    return paths.site_packages(drill.layout.version(drill.old_version), manifest["base"])


def _overwrite(path: Path, data: bytes) -> None:
    path.chmod(0o644)
    path.unlink()
    path.write_bytes(data)
    # A sealed version's compiled files are used without a look at their source.
    for compiled in (path.parent / "__pycache__").glob(f"{path.stem}.*.pyc"):
        compiled.unlink()


def _release_broken(drill: Drill, module: str) -> None:
    """The version was released with a module that raises: its seal holds, so the launcher has nothing to restore."""
    _overwrite(_site(drill) / module, b"raise RuntimeError('released broken')\n")
    store.write_files_tsv(drill.layout.version(drill.old_version))


def updater_broken(drill: Drill) -> None:
    """The installed updater does not import."""
    drill._healthy_start()
    _release_broken(drill, "openprogram/operations/self_update/official/fetch.py")


def version_dead(drill: Drill) -> None:
    """The installed version does not start at all."""
    _release_broken(drill, "openprogram/operations/worker/runner.py")
    drill.start_worker()
    if drill.wait_answer(20):
        raise DrillFailed("this fault has no effect: the installed version still starts")


def python_broken(drill: Drill) -> None:
    """The only Python here does not start."""
    drill._healthy_start()
    drill.stop_everything()
    real = os.path.realpath(paths.base_python(drill.layout.base(pointer.read(drill.layout).base)))
    _overwrite(Path(real), b"not a program")


def repository(drill: Drill) -> None:
    """The repository every version is built from lost its contents."""
    drill._healthy_start()
    for path in (drill.layout.repo / "objects").rglob("*"):
        if path.is_file():
            _overwrite(path, b"")


def held_queue(drill: Drill) -> None:
    """A previous switch drained its held turns. Other components also own state here."""
    root = drill.state / "self-updates"
    (root / "held/running").mkdir(parents=True, exist_ok=True)
    (root / "other-component").mkdir()
    (root / "other-component/data").write_bytes(b"keep")
    drill._healthy_start()


def records(drill: Drill) -> None:
    """An update record is unreadable."""
    drill._healthy_start()
    folder = drill.state / "self-updates" / "su_broken"
    folder.mkdir(parents=True)
    (folder / "request.json").write_text("{ not json", encoding="utf-8")
    (folder / "state.json").write_text("", encoding="utf-8")
    (folder.parent / "active.json").write_text('{"update_id": "su_broken"', encoding="utf-8")


def objects_damaged(drill: Drill) -> None:
    """Files an earlier attempt downloaded lost their contents."""
    drill._healthy_start()
    drill.own_updater("--prepare", before_end=lambda process: (_wait_for(drill, process, "objects"), process.kill()))
    for path in (drill.layout.root / "objects").rglob("*"):
        if path.is_file():
            _overwrite(path, b"")


def download_cut(drill: Drill) -> None:
    """Connections break in the middle, again and again."""
    drill._healthy_start()
    drill.handler.cut = 6
    _release_broken(drill, "openprogram/operations/self_update/official/fetch.py")


def prepare_killed(drill: Drill) -> None:
    """The computer goes off while the update is being built."""
    drill._healthy_start()
    drill.own_updater("--prepare", before_end=lambda process: (_wait_for(drill, process, "building"), _kill_group(process)))


def switch_killed(drill: Drill) -> None:
    """The computer goes off right after the switch to the new version."""
    drill._healthy_start()
    if drill.own_updater("--prepare").get("prepared"):
        apply = partial(drill.own_updater, "--apply-held")
    else:
        drill.shell("prepare")
        apply = partial(drill.shell, "apply")

    def power_off(process) -> None:
        ended = False
        while pointer.read_or_recover(drill.layout).version == drill.old_version:
            if ended:
                raise DrillFailed("the update ended before it switched to the new version")
            ended = process.poll() is not None
            time.sleep(0.05)
        drill.stop_everything()

    apply(before_end=power_off)
    drill.start_worker()
    drill.wait_answer(180)


def pointer_lost(drill: Drill) -> None:
    """The file naming the version that runs is unreadable, and there is no copy of it."""
    drill._healthy_start()
    drill.layout.previous_pointer.unlink(missing_ok=True)
    drill.layout.pointer.write_bytes(b"\x00\x00")


def _kill_group(process) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _wait_for(drill: Drill, process, what: str) -> None:
    """Until the update is at ``what``; a drill that never gets there cut nothing short."""
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline and process.poll() is None:
        if what == "objects" and len(list((drill.layout.root / "objects").glob("*/*"))) > 200:
            return
        if what == "building" and any(drill.layout.versions.glob(".staging-*")):
            time.sleep(1)
            return
        time.sleep(0.05)
    raise DrillFailed(f"the update never got to {what}")


FAULTS = {
    "updater": updater_broken, "version": version_dead, "python": python_broken, "repository": repository,
    "held-queue": held_queue, "records": records, "objects": objects_damaged, "download": download_cut, "prepare-killed": prepare_killed,
    "switch-killed": switch_killed, "pointer": pointer_lost,
}
# With these the update can only come in by the App's route.
BREAKS_UPDATER = frozenset({"updater", "python", "download"})


def _built(place: Path) -> tuple[paths.Layout, dict] | None:
    """The version whose build in ``place`` was finished."""
    layout = paths.for_state(place)
    try:
        return layout, store.read_manifest(layout, (place / BUILT).read_text(encoding="ascii"))
    except (FileNotFoundError, NotADirectoryError):
        return None


def _parent(wanted: str, folder: Path) -> tuple[paths.Layout, dict]:
    """The newest version installed on this computer or built in ``folder``, one on the base ``wanted`` before any other."""
    found = [(layout, manifest) for profile in ("", "-dev")
             for layout in [paths.for_state(Path.home() / f".openprogram{profile}")]
             for manifest in store.list_versions(layout) if layout.base(manifest["base"]).is_dir()]
    if not found:
        raise SystemExit("no version is installed on this computer to build this checkout's from")
    found += filter(None, map(_built, folder.iterdir()))
    return max(found, key=lambda one: (one[1]["base"] == wanted, one[1]["id"]))


def _pin_uv(source: Path, base: Path, folder: Path) -> None:
    """Give a copied base the uv ``source`` pins: build-base.sh takes no other, and a build uses its parent's tools."""
    pinned = json.loads((source / "scripts/release/product-runtime.json").read_text(encoding="utf-8"))["uv"]
    uv = base / "bin/uv"
    if subprocess.run([str(uv), "--version"], capture_output=True, text=True, check=True).stdout.split()[1] == pinned:
        return
    subprocess.run([str(uv), "pip", "install", "--quiet", "--no-deps", "--only-binary", ":all:", "--target", str(folder),
                    "--python", str(paths.base_python(base)), f"uv=={pinned}"], check=True,
                   env={**os.environ, "UV_CACHE_DIR": str(folder / "cache")})
    uv.unlink()
    shutil.copy2(folder / "bin/uv", uv)


def build_runtime(folder: Path, commit: str, *, frontend: bool = True) -> tuple[Path, Path]:
    """The base and the frontend of ``commit``, built in a place of its own in ``folder`` unless they are there.

    No installation has the base of a commit that changed the dependencies. Without ``frontend``
    only the base is the commit's own.
    """
    place = folder / commit[:12]
    if _built(place) is None:
        removal.remove_tree(place)  # What a build that did not end left behind.
        place.mkdir(parents=True)
        layout, source = paths.for_state(place), place / "source"
        git(REPOSITORY, "clone", "--quiet", "--shared", "--no-checkout", str(REPOSITORY), str(source))
        git(source, "checkout", "--quiet", "--detach", commit)
        origin, parent = _parent(build._base_id(source, commit), folder)
        say(f"building the base {'and the frontend ' if frontend else ''}of {commit[:12]}, from {parent['id']}")
        for copied in (origin.version(parent["id"]), origin.base(parent["base"]), origin.toolchain):
            if copied.is_dir():
                clone_tree(copied, layout.root / copied.relative_to(origin.root))
        _pin_uv(source, layout.base(parent["base"]), place / "uv")
        made = build.build_version(layout, build.BuildRequest(
            "drill-runtime", commit, worktree=source, parent=parent["id"], built_by="update drill",
            frontend_dir=None if frontend else _frontend(layout, parent)))
        say(f"  {'built' if made.new_base else 'kept'} the base {made.base}"
            + (f", {'built' if made.frontend_rebuilt else 'kept'} the frontend" if frontend else ""))
        (place / BUILT).write_text(made.version, encoding="ascii")
    layout, manifest = _built(place)
    return layout.base(manifest["base"]), _frontend(layout, manifest)


def _frontend(layout: paths.Layout, manifest: dict) -> Path:
    return paths.frontend_bundle(paths.site_packages(layout.version(manifest["id"]), manifest["base"]))


def build_both(folder: Path, old: str) -> dict[str, Path]:
    """What a drill updates to, and the base it updates from."""
    new, released = (git(REPOSITORY, "rev-parse", f"{name}^{{commit}}") for name in ("HEAD", old))
    base, frontend = build_runtime(folder, new)
    return {"base": base, "frontend": frontend, "old_base": build_runtime(folder, released, frontend=False)[0]}


def _unregister_macos_bundles(*roots: Path) -> None:
    """Unregister any temporary ``*.app`` bundles under ``roots`` from macOS LaunchServices."""
    if sys.platform != "darwin":
        return
    lsregister = Path("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister")
    if not lsregister.is_file():
        return
    bundles: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        if entry.name.lower().endswith(".app"):
                            bundles.append(entry.path)
                        stack.append(Path(entry.path))
            except OSError:
                continue
    if bundles:
        try:
            subprocess.run([str(lsregister), "-u", *bundles], capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="old", default="HEAD", help="the installed version: a tag or a commit")
    parser.add_argument("--fault", action="append", default=[], choices=["all", "none", *FAULTS])
    parser.add_argument("--change", default="core", choices=list(CHANGES), help="what the published version changes")
    parser.add_argument("--runtime", type=Path, help="where the bases and this checkout's frontend are built, or have been")
    parser.add_argument("--build-only", action="store_true", help="build them in --runtime, with the base of --from, and update nothing")
    parser.add_argument("--root", type=Path, help="the folder to work in; a temporary one by default")
    parser.add_argument("--node", default=shutil.which("node"))
    parser.add_argument("--keep", action="store_true")
    options = parser.parse_args()
    if options.build_only:
        if options.runtime is None:
            parser.error("--build-only needs --runtime")
        build_both(options.runtime.resolve(), options.old)
        return 0
    if options.node is None:
        parser.error("no Node found here; pass --node")
    faults: list[str | None] = [None] if not options.fault else []
    for name in options.fault:
        faults += [None, *FAULTS] if name == "all" else [None if name == "none" else name]
    if options.root is not None:
        options.root.mkdir(parents=True)
    root = Path(os.path.realpath(options.root or tempfile.mkdtemp(prefix="openprogram-drill-")))
    drill, failed = None, []
    try:
        built = build_both((options.runtime or root / "built").resolve(), options.old)
        drill = Drill(root, **built, old=options.old, node=options.node, change=options.change)
        drill.prepare()
        for fault in faults:
            name = fault or "nothing broken"
            say(f"{options.old} -> this checkout with changed {options.change}, {name}")
            try:
                route, seconds = drill.run(fault)
                say(f"  passed through {route} in {seconds:.0f} s")
            except (DrillFailed, subprocess.SubprocessError, OSError) as exc:
                failed.append(name)
                say(f"  FAILED: {exc}")
                kept = root / f"failed-{name.replace(' ', '-')}"
                for item in ("worker.log", "self-updates", "runtime/recovery.log"):
                    source = drill.state / item
                    if source.exists():
                        target = kept / item
                        target.parent.mkdir(parents=True, exist_ok=True)
                        (shutil.copytree if source.is_dir() else shutil.copy2)(source, target)
    finally:
        if drill is not None:
            drill.stop_everything()
        _unregister_macos_bundles(root)
        if not options.keep and not failed:
            removal.remove_tree(root)
    say(f"{len(faults) - len(failed)} of {len(faults)} updates ended on the new version"
        + (f"; failed: {', '.join(failed)} (kept in {root})" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
