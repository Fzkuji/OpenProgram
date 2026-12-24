"""The scripts of a development deploy, run with a home, an Applications folder and commands of their own."""
from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import time

import pytest

from tests.support.copies import copy_checkouts, prepared
from tests.support.waiting import wait_until

ROOT = Path(__file__).resolve().parents[3]
DEV_APP = "/Applications/OpenProgram Dev.app"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="the deploy scripts are for bash on macOS and Linux")


def _script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + text)
    path.chmod(0o755)


class Machine:
    """A checkout holding the scripts under test, and stand-ins for everything they would change."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home, self.repo, self.bin = root / "home", root / "repo", root / "bin"
        self.state = self.home / ".openprogram-dev"
        self.app = root / "Applications" / "OpenProgram Dev.app"
        self.log = root / "home/log"
        self.installer = self.repo / "scripts/local-instances/install-dev-app.sh"
        self.deploy_script = self.repo / "scripts/local-instances/refresh-dev-instance.sh"

    @classmethod
    def build(cls, root: Path) -> Machine:
        self = cls(root)
        for path in (self.home, self.repo, self.app.parent, root / "tmp"):
            path.mkdir()
        self.log.touch()
        self.git("init", "-q", "-b", "dev")
        self.stub("node", "echo v22")
        self.commit("start")
        return self

    @classmethod
    def copy(cls, build, root: Path) -> Machine:
        """A copy of what ``build`` made. Its scripts name no folder but the ones of the machine they run on."""
        copy_checkouts(prepared(build)[0], root)
        return cls(root)

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                               "-c", f"core.hooksPath={os.devnull}", *arguments],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message: str, **files: str) -> str:
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def stub(self, name: str, text: str) -> None:
        _script(self.bin / name, text)

    def take(self, name: str, *changes: tuple[str, str]) -> Path:
        """The script ``name`` of this checkout, with what names the real computer replaced."""
        text = (ROOT / name).read_text(encoding="utf-8")
        for old, new in changes:
            assert old in text
            text = text.replace(old, new)
        target = self.repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        target.chmod(0o755)
        return target

    def run(self, script: Path, *arguments: str, check: bool = True, **environment: str) -> subprocess.CompletedProcess:
        done = subprocess.run(["bash", str(script), *arguments], capture_output=True, text=True, timeout=120, env={
            "HOME": str(self.home), "TMPDIR": str(self.root / "tmp"), "LOG": str(self.log),
            "PATH": os.pathsep.join([str(self.bin), os.environ["PATH"]]), **environment})
        if check:
            assert done.returncode == 0, done.stdout + done.stderr
        return done

    def did(self) -> list[str]:
        """What the stand-ins were asked since the last call."""
        lines = self.log.read_text().splitlines()
        self.log.write_text("")
        return lines


@pytest.fixture
def machine(tmp_path) -> Machine:
    return Machine.copy(Machine.build, tmp_path.resolve())


def _command(process: subprocess.Popen) -> str:
    return subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(process.pid)], capture_output=True, text=True).stdout


# The App -------------------------------------------------------------------------


APP_OF_THE_MACHINE = "${HOME%/home}/Applications/OpenProgram Dev.app"


def _build_app(root: Path) -> None:
    machine = Machine.build(root)
    machine.take("scripts/local-instances/install-dev-app.sh", (DEV_APP, APP_OF_THE_MACHINE))
    for name in ("scripts/release/local-macos-signing.py", "openprogram/operations/self_update/delivery/local_signing.py",
                 "openprogram/operations/self_update/delivery/signing_keychain.py", "openprogram/host/_platform/front.py"):
        (machine.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (machine.repo / name).write_text("import os, sys\nif 'sign' in sys.argv: print('sign', file=open(os.environ['LOG'], 'a'))\n")
    _script(machine.repo / "scripts/release/build-desktop-shell.sh", """
        echo build >> "$LOG"
        mkdir -p "$1/OpenProgram.app/Contents/Resources" "$1/OpenProgram.app/Contents/MacOS"
        cp "$(dirname "$0")/../../apps/desktop/main.js" "$1/OpenProgram.app/Contents/Resources/"
    """)
    machine.stub("uname", "echo Darwin")
    for name in ("plutil", "codesign", "lsappinfo"):
        machine.stub(name, "exit 0")
    machine.stub("open", 'echo open >> "$LOG"')
    machine.stub("osascript", f'echo quit >> "$LOG"; pkill -f "^{APP_OF_THE_MACHINE}/Contents/MacOS/OpenProgram --window"')
    machine.commit("app", **{"apps/desktop/main.js": "one", "apps/desktop/tests/a.js": "test", "package-lock.json": "{}"})
    machine.run(machine.installer)
    assert machine.did() == ["build", "sign"]


@pytest.fixture
def app(tmp_path) -> Machine:
    """A machine on which the App was installed once."""
    return Machine.copy(_build_app, tmp_path.resolve())


@pytest.fixture
def processes(app):
    """The App's window process, and the Worker's host, which macOS starts from the same executable."""
    code = "import time; time.sleep(60)"

    def start(argument: str) -> subprocess.Popen:
        return subprocess.Popen(["bash", "-c", 'exec -a "$1" "$2" -c "$3" "$4"', "_",
                                 f"{app.app}/Contents/MacOS/OpenProgram {argument}", sys.executable, code, argument])

    started = [start("--window"), start("-e")]
    wait_until(lambda: all(_command(process).startswith(str(app.app)) for process in started), timeout=30)
    yield started
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait()


def test_an_unchanged_app_is_neither_signed_nor_replaced_nor_closed(app, processes) -> None:
    before = app.app.stat().st_ino
    app.commit("other parts", **{"openprogram/a.py": "new", "apps/desktop/tests/a.js": "changed"})
    app.run(app.installer)
    assert app.did() == [] and app.app.stat().st_ino == before
    assert all(process.poll() is None for process in processes)


def test_other_packages_that_build_the_same_app_leave_it_as_it_is(app) -> None:
    app.commit("a dependency of the Web", **{"package-lock.json": '{"web": 1}'})
    app.run(app.installer)
    assert app.did() == ["build"]
    app.run(app.installer)
    assert app.did() == []


def test_a_new_shell_closes_the_app_and_not_the_worker_that_runs_from_it(app, processes) -> None:
    window, worker = processes
    app.commit("shell", **{"apps/desktop/main.js": "two"})
    app.run(app.installer, "prepare")
    assert app.did() == ["build", "sign"] and (app.app / "Contents/Resources/main.js").read_text() == "one"
    app.run(app.installer, "swap")
    assert app.did() == ["quit"] and window.wait(10) is not None
    assert worker.poll() is None, "the Worker is replaced by its successor, not stopped here"
    assert (app.app / "Contents/Resources/main.js").read_text() == "two"
    app.run(app.installer, "reopen")
    app.run(app.installer, "reopen")
    assert app.did() == ["open"]


def test_an_app_that_was_closed_stays_closed(app) -> None:
    app.commit("shell", **{"apps/desktop/main.js": "two"})
    app.run(app.installer)
    assert app.did() == ["build", "sign"]


def test_a_replaced_app_can_be_brought_back(app, processes) -> None:
    app.commit("shell", **{"apps/desktop/main.js": "two"})
    app.run(app.installer, "prepare")
    app.run(app.installer, "swap")
    app.run(app.installer, "restore")
    app.run(app.installer, "reopen")
    assert (app.app / "Contents/Resources/main.js").read_text() == "one"
    assert app.did()[-1] == "open" and not (app.state / "desktop-shell/swapped").exists()


def test_an_installation_ended_between_its_two_moves_is_repaired(app) -> None:
    app.app.rename(app.app.with_name(app.app.name + ".previous"))
    app.run(app.installer, "prepare")
    assert (app.app / "Contents/Resources/main.js").read_text() == "one" and app.did() == []



def test_the_terminal_is_built_from_no_other_web_file_than_its_inputs_name() -> None:
    web, seen = ROOT / "apps/web", set()
    waiting = [path for path in (ROOT / "apps/cli/src").rglob("*.ts*")]
    while waiting:
        path = waiting.pop()
        for name in re.findall(r"""(?:from|import|require\()\s*['"](@/|\.{1,2}/)([^'"]+)['"]""", path.read_text(encoding="utf-8")):
            base = (web if name[0] == "@/" else path.parent / name[0]) / name[1]
            found = next((file for end in ("", ".ts", ".tsx", "/index.ts") if (file := Path(f"{base}{end}")).is_file()), None)
            if found is not None and web in found.resolve().parents and found.resolve() not in seen:
                seen.add(found.resolve())
                waiting.append(found.resolve())
    assert seen, "the terminal shares the key table with the Web"
    for script in ("scripts/release/stage-release-assets.sh", "scripts/local-instances/refresh-dev-instance.sh"):
        inputs = " ".join(line for line in (ROOT / script).read_text(encoding="utf-8").splitlines() if "apps/web/lib/vim" in line)
        named = [ROOT / name for name in re.findall(r"apps/web/[\w./-]+", inputs)]
        assert not [path for path in seen if not any(name == path or name in path.parents for name in named)], script
        assert {web / "package.json", web / "tsconfig.json"} <= set(named), script


# The deploy -------------------------------------------------------------------------


def _build_deploy(root: Path) -> None:
    machine = Machine.build(root)
    machine.take("scripts/local-instances/refresh-dev-instance.sh")
    machine.take("scripts/release/product-runtime.json")
    # The interpreter of the runtime and of each release: it says what it was asked and answers from files.
    # One file with several names (ln), because macOS checks every new program file when it first runs.
    interpreter = r'''
        name="$(basename "$(dirname "$(dirname "$0")")")"
        while test "$#" -gt 0; do case "$1" in -I|-B) shift;; *) break;; esac; done
        case "$1" in *dev-release.py) shift;; -m) shift 2;; *) echo "$name $(basename "$1")" >> "$LOG"; exit 0;; esac
        echo "$1 by $name" >> "$LOG"
        runtime="$HOME/.openprogram-dev/runtime"
        case "$1" in
          reuse) case "$*" in *--package*) cat "$HOME/reuse" 2>/dev/null || echo;; *) cat "$HOME/reuse-code" 2>/dev/null || echo;; esac;;
          stage) mkdir -p "$runtime/releases/new/prefix/bin"; ln -f "$0" "$runtime/releases/new/prefix/bin/python3.12"
                 echo "$runtime/releases/new/prefix/bin/python3.12";;
          apply) if test -e "$HOME/apply-waits"; then
                   echo "$$" > "$runtime/../.refresh.lock/pid"; touch "$HOME/applying"
                   while test -e "$HOME/apply-waits"; do sleep 0.1; done
                 fi
                 printf '%s\n' "$@" > "$HOME/apply"; cat "${@: -1}" > "$HOME/phases" 2>/dev/null || true
                 cat "$HOME/apply-exit" 2>/dev/null && exit 1; exit 0;;
        esac
    '''
    _script(machine.bin / "interpreter", interpreter)
    machine.stub("uv", '''
        case "$1 $2" in
          "python install") mkdir -p "$5/prefix/bin"; ln -f "${0%/*}/interpreter" "$5/prefix/bin/python3.12";;
          export*) echo "# $@" > "${@: -1}"; echo "package==1" >> "${@: -1}";;
          build*) echo wheel >> "$LOG"; touch "$4/openprogram-1-py3-none-any.whl";;
          "pip install") echo "install into $4" >> "$LOG";;
        esac
    ''')
    machine.stub("uname", "echo Linux")
    machine.stub("go", "echo go1")
    _script(machine.repo / "scripts/git-hooks/install.sh", "exit 0")
    _script(machine.repo / "scripts/release/stage-release-assets.sh", 'echo assets >> "$LOG"')
    # The checkout's own interpreter runs the checks of the source.
    _script(machine.repo / ".venv/bin/python", '''
        case "$*" in *--all-recorded*) test -e "$HOME/all-recorded"; exit;; esac
        echo "check ${@: -1}" >> "$LOG"; exit "${CHECK_EXIT:-0}"
    ''')
    machine.commit("ignored", **{".gitignore": ".venv\n.next\n"})
    (machine.repo / "apps/web/.next/cache").mkdir(parents=True)
    machine.state.mkdir()
    (machine.state / "deploy-checks").write_text("performance=off\n")
    machine.commit("deploy", **{"openprogram/a.py": "1"})


@pytest.fixture
def deploy(tmp_path) -> Machine:
    """refresh-dev-instance.sh with stand-ins for the builds, uv and the releases module."""
    return Machine.copy(_build_deploy, tmp_path.resolve())


def test_a_deploy_installs_into_a_release_of_its_own_and_switches_last(deploy) -> None:
    deploy.run(deploy.deploy_script)
    release = f"{deploy.state}/runtime/releases/new/prefix/bin/python3.12"
    assert deploy.did() == [
        "reuse by prefix", "assets", "check scripts.testing.harness", "reuse by prefix", "wheel", "stage by prefix", f"install into {release}", f"install into {release}",
        "finish by prefix", "prefix build-tailnet.py", "performance by prefix", "apply by prefix"]
    assert "--release\nnew\n" in (deploy.home / "apply").read_text()
    assert [line.split("\t")[0] for line in (deploy.home / "phases").read_text().splitlines()] == [
        "checks", "Web, docs", "behaviour check", "speed check", "wheel", "install", "sidecar, helper"]
    assert not (deploy.state / ".refresh.lock").exists()


def test_source_maps_keep_their_time_and_go_with_those_of_the_build(deploy) -> None:
    maps, installed = deploy.repo / "apps/web/out-maps", deploy.state / "runtime/source-maps"
    with open(deploy.repo / ".git/info/exclude", "a") as exclude:
        exclude.write("out-maps\n")
    def write(folder: Path, name: str, days: float) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(name)
        os.utime(folder / name, (time.time() - days * 86400,) * 2)

    write(maps / "chunks", "in use.js.map", 20)
    write(installed / "chunks", "gone.js.map", 20)
    write(installed / "chunks", "of another checkout.js.map", 2)
    deploy.run(deploy.deploy_script)
    assert {path.name for path in (installed / "chunks").iterdir()} == {"in use.js.map", "of another checkout.js.map"}
    assert time.time() - (installed / "chunks/in use.js.map").stat().st_mtime > 19 * 86400


@pytest.mark.parametrize("installed_before", [True, False])
def test_the_development_runtime_gets_the_python_of_the_release(deploy, installed_before) -> None:
    """Once per version, and an older uv that does not know it does not stop the deploy."""
    asked = deploy.home / "asked"
    interpreter = deploy.bin / "interpreter"
    text = (deploy.bin / "uv").read_text()
    installs = """case "$1 $2 $3" in "python install "*)
        echo "$3" >> "$HOME/asked"; case "$3" in *.*.*) test -e "$HOME/unknown" && exit 2;; esac
        mkdir -p "$5/cpython-$3-test/bin"; ln -f "%s" "$5/cpython-$3-test/bin/python3.12"; exit;; --version*) echo "uv 0.1"; exit;; esac
    """ % interpreter
    _script(deploy.bin / "uv", installs + text.split("\n", 1)[1])
    pin = "scripts/release/product-runtime.json"
    if not installed_before:
        shutil.rmtree(deploy.home / ".openprogram-dev/runtime/python", ignore_errors=True)
        (deploy.home / "unknown").touch()
        deploy.commit("first", **{pin: '{\n  "python": "3.12.16",\n  "uv": "0.9"\n}\n'})
        deploy.run(deploy.deploy_script)
        assert asked.read_text() == "3.12.16\n3.12\n" and "stage by cpython-3.12-test" in deploy.did()
        return
    for _twice in range(2):
        deploy.commit("pin", **{pin: '{\n  "python": "3.12.8",\n  "uv": "0.9"\n}\n'})
        deploy.run(deploy.deploy_script)
    assert asked.read_text() == "3.12.8\n" and "stage by cpython-3.12.8-test" in deploy.did()
    (deploy.home / "unknown").touch()
    deploy.commit("next", **{pin: '{\n  "python": "3.12.16",\n  "uv": "0.9"\n}\n'})
    assert "uv 0.1 cannot install Python 3.12.16" in deploy.run(deploy.deploy_script).stdout
    assert "stage by cpython-3.12.8-test" in deploy.did()
    (deploy.home / "unknown").unlink()
    deploy.run(deploy.deploy_script)
    assert "stage by cpython-3.12.16-test" in deploy.did()


def test_a_deploy_on_a_mac_removes_what_a_killed_signing_left_before_it_builds(deploy) -> None:
    deploy.stub("uname", "echo Darwin")
    _script(deploy.repo / "scripts/release/stage-release-assets.sh", "exit 1")
    deploy.commit("a deploy that signs nothing")
    deploy.run(deploy.deploy_script, check=False)
    assert deploy.did() == ["prefix local-macos-signing.py", "reuse by prefix"]


def test_a_commit_that_changes_nothing_installed_builds_nothing(deploy) -> None:
    deploy.run(deploy.deploy_script)
    deploy.did()
    (deploy.home / "reuse").write_text(f"{deploy.state}/runtime/releases/new/prefix/bin/python3.12\n")
    deploy.run(deploy.deploy_script)
    assert [line for line in deploy.did() if "tailnet" not in line] == [
        "reuse by prefix", "performance by prefix", "apply by prefix"]


def test_a_commit_that_changes_only_pages_builds_no_wheel_and_installs_no_package(deploy) -> None:
    deploy.run(deploy.deploy_script)
    deploy.did()
    (deploy.home / "reuse-code").write_text(f"{deploy.state}/runtime/releases/new/prefix/bin/python3.12\n")
    (deploy.home / "all-recorded").touch()
    deploy.commit("pages", **{"apps/web/a.tsx": "1"})
    deploy.run(deploy.deploy_script)
    assert [line for line in deploy.did() if "tailnet" not in line] == [
        "reuse by prefix", "assets", "reuse by prefix", "stage by prefix", "finish by prefix",
        "performance by prefix", "apply by prefix"]
    assert [line.split("\t")[0] for line in (deploy.home / "phases").read_text().splitlines()] == [
        "checks", "Web, docs", "behaviour check", "speed check", "install", "sidecar, helper"]


def test_a_build_that_fails_never_reaches_the_switch(deploy) -> None:
    _script(deploy.repo / "scripts/release/stage-release-assets.sh", "exit 1")
    deploy.commit("broken build")
    assert deploy.run(deploy.deploy_script, check=False).returncode != 0
    assert deploy.did() == ["reuse by prefix"] and not (deploy.state / ".refresh.lock").exists()


def test_failed_harness_checks_never_reach_the_switch_and_passed_ones_run_once(deploy) -> None:
    done = deploy.run(deploy.deploy_script, check=False, CHECK_EXIT="1")
    assert done.returncode == 1 and "the development instance was not switched" in done.stderr
    assert deploy.did() == ["reuse by prefix", "assets", "check scripts.testing.harness"]
    for ran in (True, False):
        deploy.run(deploy.deploy_script)
        assert ("check scripts.testing.harness" in deploy.did()) is ran
    deploy.commit("changed", **{"openprogram/a.py": "2"})
    deploy.run(deploy.deploy_script)
    assert "check scripts.testing.harness" in deploy.did()


def test_commits_that_passed_the_gate_are_not_checked_again(deploy) -> None:
    (deploy.home / "all-recorded").touch()
    ran = []
    for text in ("1", "2", "3"):
        deploy.commit(text, **{"openprogram/a.py": f"changed {text}"})
        deploy.run(deploy.deploy_script)
        ran.append("check scripts.testing.harness" in deploy.did())
    assert ran == [True, False, False], "the first deploy has no passed revision to start from"
    (deploy.home / "all-recorded").unlink()
    deploy.commit("past the gate", **{"openprogram/a.py": "changed again"})
    deploy.run(deploy.deploy_script)
    assert "check scripts.testing.harness" in deploy.did()


def test_the_deploy_fails_when_the_switch_does(deploy) -> None:
    (deploy.home / "apply-exit").write_text("not switched\n")
    done = deploy.run(deploy.deploy_script, check=False)
    assert done.returncode == 1 and done.stdout.endswith("not switched\n")


def test_the_times_of_the_version_that_ends_are_compared_and_never_stop_a_deploy(deploy) -> None:
    interpreter = deploy.bin / "interpreter"
    interpreter.write_text(interpreter.read_text().replace(
        'reuse) case', 'performance) shift; echo "compared $@ for $OPENPROGRAM_PROFILE"; exit 1;;\n          reuse) case'))
    done = deploy.run(deploy.deploy_script)
    assert done.returncode == 0 and "compared report --since-deploy for dev" in done.stdout
    assert "apply by prefix" in deploy.did()


def test_what_a_part_is_built_from_decides_whether_it_is_the_same(deploy) -> None:
    """The values two deploys are compared by, taken from the script itself."""
    text = deploy.deploy_script.read_text()
    values = text[text.index("digest() {"):text.index("sidecar_inputs=")]
    probe = deploy.root / "probe.sh"
    probe.write_text(f'set -euo pipefail\nrepo_root="{deploy.repo}"\n{values}\necho "$package_inputs"\n')

    def package() -> str:
        return deploy.run(probe).stdout.strip()

    first = package()
    deploy.commit("not installed", **{"tests/a.py": "1", "README.md": "1", ".github/a.yml": "1", "apps/desktop/main.js": "1",
                                      "apps/web/tests/a.mjs": "1", "scripts/local-instances/a.sh": "1", "apps/mobile/a": "1"})
    assert package() == first
    seen = {first}
    for name in ("openprogram/a.py", "openprogram/guide.md", "docs/a.html", "apps/web/a.tsx", "apps/cli/a.ts", "uv.lock"):
        deploy.commit("installed", **{name: "changed"})
        seen.add(package())
    assert len(seen) == 7
    (deploy.repo / "openprogram/a.py").write_text("not committed")
    assert package() == "", "what Git does not hold is always built"


def test_only_what_the_wheel_merely_carries_leaves_the_code_the_same(deploy) -> None:
    text = deploy.deploy_script.read_text()
    probe = deploy.root / "probe.sh"
    probe.write_text(f'set -euo pipefail\nrepo_root="{deploy.repo}"\n'
                     f'{text[text.index("digest() {"):text.index("sidecar_inputs=")]}\necho "$code_inputs"\n')

    def code() -> str:
        return deploy.run(probe).stdout.strip()

    first = code()
    deploy.commit("pages", **{"apps/web/a.tsx": "1", "apps/web/lib/chat/a.ts": "1", "docs/a.html": "1", "tests/a.py": "1"})
    assert first and code() == first
    seen = {first}
    for name in ("openprogram/a.py", "openprogram/a.json", "apps/cli/a.ts", "apps/web/lib/vim/vim.ts",
                 "apps/web/tsconfig.json", "pyproject.toml", "scripts/release/stage-release-assets.sh"):
        deploy.commit("code", **{name: "changed"})
        seen.add(code())
    assert len(seen) == 8
    (deploy.repo / "apps/web/a.tsx").write_text("not committed")
    assert code() == "", "what Git does not hold is always installed"


def _looks_at_the_lock_quickly(deploy: Machine) -> None:
    """The script's pause between two looks at the lock is short here, and each one leaves a line."""
    deploy.stub("sleep", 'echo "$1" >> "$HOME/pauses"; exec /bin/sleep 0.05')


def test_a_lock_whose_owner_ended_is_taken_and_one_that_is_handed_over_is_kept(deploy) -> None:
    lock = deploy.state / ".refresh.lock"
    lock.mkdir()
    ended = subprocess.Popen(["true"])
    ended.wait()
    (lock / "pid").write_text(f"{ended.pid}\n")
    _looks_at_the_lock_quickly(deploy)
    deploy.run(deploy.deploy_script)
    assert not (deploy.home / "pauses").exists()
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")
    deploy.run(deploy.deploy_script, OPENPROGRAM_DEPLOY_LOCK_PID=str(os.getpid()))
    assert not lock.exists()
    lock.mkdir()  # Its owner ended before it wrote its PID.
    deploy.run(deploy.deploy_script)
    assert not lock.exists() and (deploy.home / "pauses").read_text() == "1\n" * 5


def test_a_deploy_waits_for_the_one_that_runs(deploy) -> None:
    lock = deploy.state / ".refresh.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")
    _looks_at_the_lock_quickly(deploy)
    waiting = subprocess.Popen(["bash", str(deploy.deploy_script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True, env={"HOME": str(deploy.home), "TMPDIR": str(deploy.root / "tmp"),
                                                            "LOG": str(deploy.log), "PATH": f"{deploy.bin}{os.pathsep}{os.environ['PATH']}"})
    try:
        pauses = deploy.home / "pauses"
        assert wait_until(lambda: pauses.exists() and len(pauses.read_text().splitlines()) > 7, timeout=60)
        assert waiting.poll() is None and deploy.did() == []
        shutil.rmtree(lock)
        assert waiting.wait(60) == 0 and "apply by prefix" in deploy.did()
    finally:
        if waiting.poll() is None:
            os.killpg(waiting.pid, signal.SIGKILL)
            waiting.wait()


def test_a_script_that_is_ended_during_the_switch_leaves_the_lock_to_it(deploy) -> None:
    waits, lock = deploy.home / "apply-waits", deploy.state / ".refresh.lock"
    waits.touch()
    script = subprocess.Popen(["bash", str(deploy.deploy_script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              start_new_session=True, env={"HOME": str(deploy.home), "TMPDIR": str(deploy.root / "tmp"),
                                                           "LOG": str(deploy.log), "PATH": f"{deploy.bin}{os.pathsep}{os.environ['PATH']}"})
    try:
        deadline = time.monotonic() + 60
        while not (deploy.home / "applying").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        script.terminate()
        time.sleep(1)
        assert lock.exists(), "a second deploy would switch at the same time"
    finally:
        waits.unlink()
        script.wait(30)


# The Web, the terminal UI and the documentation -------------------------------------------


def test_only_the_part_that_changed_is_built_again(machine) -> None:
    script = machine.take("scripts/release/stage-release-assets.sh")
    machine.stub("npm", '''
        case "$*" in
          *"build --workspace apps/web"*) echo web >> "$LOG"; mkdir -p apps/web/out apps/web/.next/cache
             echo '<body><div id="sidebar"></div></body>' | tee apps/web/out/chat.html > apps/web/out/index.html;;
          *build:standalone*) echo terminal >> "$LOG"; mkdir -p apps/cli/dist; touch apps/cli/dist/index-standalone.cjs;;
          *build:release*) mkdir -p openprogram/interfaces/cli/dist; touch openprogram/interfaces/cli/dist/index.mjs;;
        esac
    ''')
    machine.stub("uv", 'echo docs >> "$LOG"; mkdir -p docs/_site; touch docs/_site/index.html')
    _script(machine.repo / "scripts/release/install-node-dependencies.sh", "mkdir -p node_modules")
    actions = "openprogram/state/user/keybinding_actions.json"
    machine.commit("sources", **{
        ".gitignore": "node_modules/\n_site/\nout/\n.next/\ndist/\n_frontend/\n", "scripts/release/prune-bundled-docs.py": "",
        "package.json": "{}", "package-lock.json": "{}", "apps/web/package.json": "{}", "apps/cli/package.json": "{}",
        "openprogram/a.py": "1", actions: "{}"})

    def built(**changed: str) -> list[str]:
        if changed:
            machine.commit("change", **changed)
        machine.run(script, OPENPROGRAM_INCREMENTAL_ASSETS="1")
        return machine.did()

    assert built() == ["web", "terminal", "docs"]
    assert built() == []
    assert built(**{"docs/page.html": "new"}) == ["docs"]
    # The reference pages come from the Python code.
    assert built(**{"openprogram/a.py": "2", "openprogram/guide.md": "2"}) == ["docs"]
    assert built(**{"apps/cli/a.ts": "2"}) == ["terminal"]
    assert built(**{"apps/web/a.tsx": "2"}) == ["web"]
    assert built(**{"apps/web/lib/vim/vim.ts": "2"}) == ["web", "terminal"]
    assert built(**{actions: '{"a": 1}'}) == ["web", "terminal", "docs"]
    assert built(**{"apps/desktop/a.js": "2", "tests/a.py": "2", "scripts/testing/a.py": "2", ".github/a.yml": "2"}) == []
    machine.run(script)
    assert machine.did() == ["web", "terminal", "docs"], "a release build starts from nothing"


def test_the_web_reads_no_other_file_outside_its_folder_than_its_inputs_name() -> None:
    staging = (ROOT / "scripts/release/stage-release-assets.sh").read_text(encoding="utf-8")
    imported = r"^import .*(\.\./){2,}(openprogram|docs|scripts|examples)/.*|new URL\(.(\.\./){2,}(openprogram|docs)/.*"
    listed = subprocess.run(["git", "-C", str(ROOT), "grep", "-hoE", imported, "--", "apps/web/app", "apps/web/components",
                             "apps/web/lib", "apps/web/scripts/runtime", "apps/web/next.config.mjs", "apps/cli/src"],
                            capture_output=True, text=True).stdout
    read = {name.lstrip("./") for name in re.findall(r"(?:\.\./){2,}[A-Za-z0-9_./-]+", listed)}
    assert read and all(staging.count(name) == 2 for name in read), read
