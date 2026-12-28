"""A whole update on Windows: fetched, built, switched to, and gone back from.

The updates are published into a local folder and taken from there. The
installation is in a home whose name has non-ASCII characters, spaces and
characters cmd.exe treats specially, as long as a Windows user name may make
it. The build, the store, Git and the switch are the real ones; the trial and
the worker are stand-ins. ``test_updates.py`` covers the details elsewhere.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
import pytest

from openprogram.host._platform import runtime_layout as paths
from openprogram.host._platform.filesystem import link_directory
from openprogram.host._platform.process_ownership import no_window_creation_flags
from openprogram.host._platform.runtime_layout import Layout
from openprogram.operations.self_update.control import official_update, switch, undo
from openprogram.operations.self_update.official import assemble, fetch, publish, replay, repository, signing
from openprogram.operations.self_update.official import channel as channels
from openprogram.operations.self_update.official import shell as shells
from openprogram.operations.self_update.store import SelfUpdateStore
from openprogram.operations.self_update.versions import build as builder
from openprogram.operations.self_update.versions import pointer as pointers

on_windows = pytest.mark.skipif(sys.platform != "win32", reason="a Windows installation")
PEM = Ed25519PrivateKey.generate().private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
TRUSTED = [signing.public_key_hex(PEM)]
# As long as the longest files a real version has.
MODULE = "openprogram/programs/tools/computer_use/computer_use/desktop/cross_platform/protected_bundles.py"
PAGE = "docs/reference/design/runtime/agent-configuration/agent-capability-configuration-ui.zh.html"
SOURCES = {
    "openprogram/__init__.py": "", "openprogram/module.py": "number = 1\n", MODULE: "x = 1\n",
    "pyproject.toml": '[project]\nname = "openprogram"\nversion = "9.9.9"\ndependencies = ["a"]\n',
    "uv.lock": "one\n", "scripts/release/product-runtime.json": '{"python": "%d.%d.1"}\n' % sys.version_info[:2],
    "apps/desktop/main.js": "exports.start = () => {};\n",
    "apps/desktop/shell/compat.json": '{"shell_compat": 1, "min": 1, "max": 1}\n',
}


def git(where: Path, *arguments: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false", *arguments],
        cwd=where, capture_output=True, text=True, encoding="utf-8", creationflags=no_window_creation_flags(),
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class Host(switch.LiveHost):
    """The real effects on the store and its repository, with a worker that always answers."""

    broken = False

    def trial(self, record, version): return {}
    def wait_idle(self, until): return True
    def takes_over(self): return False
    def probe_old(self, record): return {"gate": {}}
    def running_worker(self): return 1
    def prepare_successor(self): return True
    def hand_over(self): return True
    def stop_worker(self): pass
    def start_worker(self): pass
    def is_up(self, record, commit, *, loaded=True): return 1
    def turn_check(self, record): return "ok"
    def probation(self, *_arguments): pass
    def probe_restored(self, *_arguments): return {}

    def probe_candidate(self, *_arguments, **_options):
        if self.broken:
            raise switch.Failed("the new version is broken")
        return {}


class Installation:
    def __init__(self, tmp_path: Path, state: Path) -> None:
        self.source, self.served, self.publisher = (tmp_path / name for name in ("source", "served", "publisher"))
        self.source.mkdir()
        self.served.mkdir()
        self.tmp = tmp_path
        git(self.source, "init", "-q", "--initial-branch=local")
        first = self.commit(SOURCES)
        self.layout = layout = Layout(state / "runtime")
        layout.repo.mkdir(parents=True)
        git(layout.repo, "init", "-q", "--bare", "--initial-branch=local", ".")
        git(layout.repo, "fetch", "-q", str(self.source), f"{first}:refs/heads/local")
        git(layout.repo, "update-ref", "refs/heads/release", first)
        base = builder._base_id(self.source, first)
        layout.base(base).mkdir(parents=True)
        link_directory(sys.base_prefix, layout.base(base) / "python")
        built = builder.build_version(layout, builder.BuildRequest("su_" + "0" * 32, first, frontend_dir=self.web("one")))
        pointers.create(layout, pointers.Pointer(1, built.version, base, last_good=built.version, last_good_base=base))
        git(layout.repo, "update-ref", f"refs/openprogram/version/{built.version}", first)
        self.updates = SelfUpdateStore()
        assert self.updates.root.parent == state
        self.host = Host(self.updates, layout)

    def commit(self, files: dict[str, str]) -> str:
        for name, content in files.items():
            (self.source / name).parent.mkdir(parents=True, exist_ok=True)
            (self.source / name).write_bytes(content.encode())
        git(self.source, "add", "-A")
        git(self.source, "commit", "-qm", "change")
        return git(self.source, "rev-parse", "HEAD")

    def web(self, text: str) -> Path:
        bundle = self.tmp / f"web-{text}"
        for name in ("index.html", PAGE):
            (bundle / name).parent.mkdir(parents=True, exist_ok=True)
            (bundle / name).write_text(text)
        return bundle

    def publish(self, files: dict[str, str]) -> str:
        head = self.commit(files)
        live = publish.read_live(channels.DirectoryTransport(self.served), trusted_keys=TRUSTED)
        base = publish.base_id(self.source, head)
        runtime = self.tmp / "base"
        (runtime / "python").mkdir(parents=True, exist_ok=True)
        (runtime / "python" / "python.exe").write_text("python")
        for platform in publish.RUNTIME_PLATFORMS:
            layer = live.layers.get(f"runtime-{platform}")
            if layer is None or layer[1].meta["base"] != base:
                publish.build_runtime_layer(runtime, platform=platform, packs=self.served, state=self.publisher,
                                            live=live, base_name=base, level=1)
        decision = publish.decide(self.source, head, live, self.publisher)
        publish.compose(self.source, head, self.web(head[:8]), live, decision, self.served, key_pem=PEM, level=1,
                        trusted_keys=TRUSTED)
        return base

    def update(self) -> replay.ReplayResult:
        def apply(plan, marks):
            return official_update.apply_plan(plan, store=self.updates, host=self.host, layout=self.layout,
                                              controller_version=pointers.read(self.layout).version, hold=marks)

        return fetch.update(layout=self.layout, transport=channels.DirectoryTransport(self.served),
                            trusted_keys=TRUSTED, apply=apply)

    def running_number(self) -> str:
        """What the version the pointer names answers when its own Python runs its code."""
        python = paths.venv_python(self.layout.version(pointers.read(self.layout).version) / "venv")
        done = subprocess.run([str(python), "-I", "-B", "-c", "import openprogram.module as m; print(m.number)"],
                              capture_output=True, text=True, timeout=60, creationflags=no_window_creation_flags())
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()


@pytest.fixture
def installation(tmp_path, monkeypatch) -> Installation:
    from openprogram.state import paths as state_paths

    # In the place of ``C:\Users\<name>``, with a name of 20 characters or more.
    name = "José 用户 O'Neil&Co%A%"
    home = tmp_path / (name + "n" * max(0, 9 + 24 - len(str(tmp_path)) - 1 - len(name)))
    state = home / ".openprogram"
    state.mkdir(parents=True)
    monkeypatch.setattr(state_paths, "get_state_dir", lambda: state)
    monkeypatch.setenv(channels.POINTER_VARIABLE, "latest")
    for variable in (shells.APP_PATH, shells.SHELL_VERSION):
        monkeypatch.delenv(variable, raising=False)
    return Installation(tmp_path, state)


@on_windows
def test_taken_and_gone_back(installation) -> None:  # A short name: the folder is named after it.
    assert installation.running_number() == "1"

    installation.publish({"openprogram/module.py": "number = 2\n"})
    result = installation.update()
    assert result.outcome == replay.ACTIVATED, result.message
    assert installation.running_number() == "2"
    good = pointers.read(installation.layout).version

    installation.host.broken = True
    base = installation.publish({"openprogram/module.py": "number = 3\n", "uv.lock": "two\n"})
    transport = channels.DirectoryTransport(installation.served)
    found = fetch.discover(layout=installation.layout, transport=transport, trusted_keys=TRUSTED)
    assemble.download(installation.layout, found.plan, transport)
    assert assemble.assemble_base(installation.layout, found.plan)
    assert (installation.layout.base(base) / "python" / "python.exe").read_text() == "python"
    # The published base holds no real Python; the version is built on this one.
    (installation.layout.base(base) / "python" / "python.exe").unlink()
    (installation.layout.base(base) / "python").rmdir()
    link_directory(sys.base_prefix, installation.layout.base(base) / "python")

    result = installation.update()
    assert result.outcome == replay.ROLLED_BACK, result.message
    assert "broken" in result.message
    assert pointers.read(installation.layout).version == good and installation.running_number() == "2"
    layout = installation.layout
    assert not [path.name for folder in (layout.versions, layout.bases, layout.work) for path in folder.iterdir()
                if path.name.startswith(".")], "nothing an update worked in is left"


def _windows_git(monkeypatch, sleep) -> None:
    # Only Git retries should see these replacements. subprocess uses the real platform and sleep to wait for Git.
    monkeypatch.setattr(repository, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(repository, "time", SimpleNamespace(sleep=sleep))


def test_an_object_a_scanner_has_open_is_written_again(tmp_path, monkeypatch) -> None:
    calls = []

    def refuse_once(command, **_options):
        calls.append(command)
        refused = len(calls) == 1
        return subprocess.CompletedProcess(command, 128 if refused else 0, b"" if refused else b"abc\n",
                                           b"error: unable to write file objects/96/15: Permission denied")

    waits = []
    _windows_git(monkeypatch, waits.append)
    monkeypatch.setattr(repository, "run_with_deadline", refuse_once)

    assert repository.git_output(tmp_path, "write-tree") == "abc"
    assert len(calls) == 2
    assert len(waits) == 1
    calls.clear()
    assert repository.git(tmp_path, "cherry-pick", "abc").returncode == 128, "not repeatable, so not repeated"
    assert len(calls) == 1


@on_windows
@pytest.mark.parametrize("write", ["official", "switch", "undo"])
def test_a_ref_that_is_read_meanwhile_still_moves(tmp_path, write) -> None:
    layout = Layout(tmp_path / "runtime")
    layout.repo.mkdir(parents=True)
    git(layout.repo, "init", "-q", "--bare", "--initial-branch=local", ".")
    tree = repository.git_output(layout.repo, "mktree", input="")
    old, new = (git(layout.repo, "commit-tree", tree, "-m", name) for name in ("old", "new"))
    git(layout.repo, "update-ref", "refs/heads/local", old)
    reader = open(layout.repo / "refs" / "heads" / "local", "rb")
    letting_go = threading.Timer(0.7, reader.close)
    letting_go.start()

    if write == "official":
        repository.git_output(layout.repo, "update-ref", repository.LOCAL_REF, new, old)
    elif write == "switch":
        switch.LiveHost(SelfUpdateStore(tmp_path / "self-updates"), layout).move_local(new, old, "v2")
    else:
        undo.commit_going_back(layout, "su_1", new, expected_tip=old)

    letting_go.join()
    assert git(layout.repo, "rev-parse", "refs/heads/local") == new


def test_a_ref_that_moved_is_refused_at_once(tmp_path, monkeypatch) -> None:
    _windows_git(monkeypatch, lambda _seconds: pytest.fail("the answer stays the same"))
    git(tmp_path, "init", "-q", "--bare", "--initial-branch=local", ".")
    tree = repository.git_output(tmp_path, "mktree", input="")
    old, new = (git(tmp_path, "commit-tree", tree, "-m", name) for name in ("old", "new"))
    git(tmp_path, "update-ref", "refs/heads/local", old)

    with pytest.raises(repository.ReleaseError, match="expected"):
        repository.git_output(tmp_path, "update-ref", "refs/heads/local", new, new)


def _flushed(monkeypatch) -> set[int]:
    seen, sync = set(), os.fsync
    monkeypatch.setattr(os, "fsync", lambda descriptor: (seen.add(os.fstat(descriptor).st_ino), sync(descriptor)))
    return seen


@on_windows
def test_a_base_built_here_is_on_the_disk_before_it_is_in_place(installation, monkeypatch) -> None:
    def build_base(_layout, _worktree, staged, _clone_from, _environment) -> None:
        (staged / "bin").mkdir(parents=True)
        (staged / "bin" / "verify-product-runtime.py").write_text("")
        (staged / "module.dll").write_text("a library")
        link_directory(sys.base_prefix, staged / "python")

    head = installation.commit({"uv.lock": "three\n"})
    monkeypatch.setattr(builder, "_build_base", build_base)
    flushed, move = _flushed(monkeypatch), builder.filesystem.move_folder

    def checked(source, target) -> None:
        if Path(target).parent == installation.layout.bases:
            assert (Path(source) / "module.dll").stat().st_ino in flushed
        move(source, target)

    monkeypatch.setattr(builder.filesystem, "move_folder", checked)
    built = builder.build_version(installation.layout, builder.BuildRequest(
        "su_" + "1" * 32, head, worktree=installation.source, frontend_dir=installation.web("base"),
        parent=pointers.read(installation.layout).version))

    assert built.new_base and (installation.layout.base(built.base) / "module.dll").is_file()


@on_windows
def test_a_staged_app_is_on_the_disk_before_it_is_recorded(tmp_path, monkeypatch) -> None:
    app = shells.RunningApp(tmp_path / "OpenProgram", "1.0.0", "windows")
    app.root.mkdir()
    program = app.root / "OpenProgram.exe"
    program.write_bytes(b"MZ")
    digest = assemble.objects.sha256_file(program)
    entry = SimpleNamespace(path=program.name, symlink=None, sha256=digest, mode=0o755)
    layer = SimpleNamespace(entries=[entry], objects={}, sizes=dict, meta={})
    flushed, recorded = _flushed(monkeypatch), []
    monkeypatch.setattr(shells, "verify", lambda *_arguments: None)
    monkeypatch.setattr(shells, "record", lambda _layout, *, path, **_: recorded.append(
        (path / program.name).stat().st_ino in flushed))

    assemble.stage_shell(
        Layout(tmp_path / "runtime"),
        SimpleNamespace(shell=layer, shell_app=app, shell_local={digest: program}, shell_manifest="m"), None)

    assert recorded == [True]


def test_a_signature_is_read_whatever_powershell_7_and_the_code_page_say(tmp_path, monkeypatch) -> None:
    seen = {}

    def answer(command, **options):
        seen.update(options)
        return subprocess.CompletedProcess(command, 0, json.dumps({"status": "Valid", "subject": "CN=X"}).encode(),
                                           "警告".encode("gbk"))

    monkeypatch.setenv("PSModulePath", r"C:\Program Files\PowerShell\7\Modules")
    monkeypatch.setattr(shells.subprocess, "run", answer)

    assert shells.authenticode(tmp_path / "OpenProgram.exe") == ("Valid", "CN=X")
    assert "PSMODULEPATH" not in {name.upper() for name in seen["env"]}
    assert not seen.get("text"), "a strict decode of another code page loses the answer"


@on_windows
def test_a_signature_refusal_is_reported_in_the_systems_own_words(tmp_path) -> None:
    with pytest.raises(assemble.ReleaseError, match="could not"):
        shells._run([sys.executable, "-I", "-c", "import sys; sys.stderr.buffer.write(b'\\xb2\\xe9 no'); sys.exit(1)"],
                    "it could not be read")
