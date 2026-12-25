"""The development instance of a source checkout, beside the official App.

The stable instance is the official release App
(``/Applications/OpenProgram.app``, port 18100, ``~/.openprogram``): it is
installed from a GitHub Release and updated only by its own updater, so
nothing here builds or installs it. The development instance is a runtime
(port 18200, ``~/.openprogram-dev``) that runs whatever ``dev`` commit was
deployed to it last, opened in ``/Applications/OpenProgram Dev.app`` on
macOS or in a browser. It builds from a managed detached worktree of the
source repository, so it does not depend on the state of a developer's
checkout.
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit
from openprogram.host._platform import processes
from openprogram.host._platform.filesystem import replace_file
from openprogram.host._platform.language import tr
from openprogram.host._platform.process_ownership import process_tree_popen_kwargs

DEV_PROFILE = "dev"
DEV_PORT = 18200
DEV_LIVE_PORT = 18201
DEV_LIVE_UPSTREAM_FILE = "web-dev-upstream.json"
DEV_LIVE_LOG_FILE = "web-dev-live.log"
# Browser debugging port of the development App (scripts/local-instances/install-dev-app.sh);
# the stable App uses 9223.
DEV_APP_DEBUG_PORT = 9224
STABLE_PORT = 18100
DEV_BRANCH = "dev"
APP_PATH = Path("/Applications/OpenProgram.app")
DEV_APP_PATH = Path("/Applications/OpenProgram Dev.app")
SOURCE_REPO_FILE = "source-repo"
# What a deploy checks, each of which can be off on this machine. The deploy
# script (scripts/local-instances/refresh-dev-instance.sh) reads the file.
DEPLOY_CHECKS_FILE = "deploy-checks"
# What the last deploy did (operations/self_update/control/dev_release.py writes it).
DEPLOY_RESULT_FILE = "deploy.json"
# Held by whoever deploys; the deploy script knows the same folder.
DEPLOY_LOCK = ".refresh.lock"
DEPLOY_LOCK_ENV = "OPENPROGRAM_DEPLOY_LOCK_PID"
DEPLOY_CHECKS = {
    "harness": ("Offline Harness regression tests before switching the development runtime",
                "切换开发版运行时之前的离线 Harness 回归测试"),
    "performance": ("Interaction scenarios and the bundle budget; a failure stops the deploy",
                    "交互场景与打包体积上限；失败会停止部署"),
    "docs": ("Docs problems since the last deploy; reported, never stops the deploy",
             "上次部署以来的文档问题；只报告，不停止部署"),
    "gate": ("Commits since the last deploy without a recorded test run; reported, never stops the deploy",
             "上次部署以来没有测试记录的提交；只报告，不停止部署"),
    "uncommitted": ("Refuses a checkout with uncommitted changes when the script is run in it",
                    "在检出中运行脚本时，拒绝有未提交改动的检出"),
}
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


class InstanceError(Exception):
    """A deploy was refused; the message says why, in the language of whoever asked for it."""


def stable_state_dir() -> Path:
    return Path.home() / ".openprogram"


def dev_state_dir() -> Path:
    return Path.home() / f".openprogram-{DEV_PROFILE}"


def dev_runtime_dir() -> Path:
    return dev_state_dir() / "runtime"


def dev_live_upstream_path() -> Path:
    return dev_state_dir() / DEV_LIVE_UPSTREAM_FILE


def dev_live_log_path() -> Path:
    return dev_state_dir() / DEV_LIVE_LOG_FILE


def _pid_alive(pid: int) -> bool:
    return not isinstance(pid, bool) and processes.process_alive(pid)


def _upstream_ready(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/chat", timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.HTTPError):
        return False


def _read_live_pointer() -> dict | None:
    path = dev_live_upstream_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def live_ui_status() -> dict:
    """Status of the managed Next.js HMR server proxied into the Dev worker."""
    log_path = str(dev_live_log_path())
    data = _read_live_pointer()
    if not data:
        return {
            "active": False,
            "url": None,
            "port": None,
            "pid": None,
            "web_dir": None,
            "log_path": log_path,
            "healthy": False,
        }
    pid = data.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or not _pid_alive(pid):
        try:
            dev_live_upstream_path().unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "active": False,
            "url": None,
            "port": None,
            "pid": None,
            "web_dir": None,
            "log_path": log_path,
            "healthy": False,
        }
    port = data.get("port")
    valid_port = isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535
    is_healthy = _upstream_ready(port) if valid_port else False
    return {
        "active": True,
        "url": data.get("url"),
        "port": port if valid_port else None,
        "pid": pid,
        "web_dir": data.get("web_dir"),
        "log_path": str(data.get("log_path") or log_path),
        "healthy": is_healthy,
    }


def _kill_process_tree(pid: int | None, pgid: int | None) -> None:
    if pid is None or not _pid_alive(pid):
        return
    if sys.platform == "win32":  # no process groups and no SIGKILL
        processes.kill_process_tree(pid)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            if pgid and pgid > 0:
                os.killpg(pgid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            pass
        deadline = time.monotonic() + (5.0 if sig == signal.SIGTERM else 1.5)
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return
            time.sleep(0.1)


def _log_tail(path: Path, lines: int = 30) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


def start_live_ui(port: int = DEV_LIVE_PORT, timeout: float = 60.0) -> dict:
    """Start Next.js dev HMR for ``apps/web`` and point the Dev worker proxy at it."""
    from openprogram.host._platform.terminal import node_tool_cmd

    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise InstanceError(tr(f"invalid live UI port: {port!r} (expected 1024..65535)",
                               f"实时界面的端口无效：{port!r}（应为 1024..65535）"))
    if port in (DEV_PORT, STABLE_PORT):
        raise InstanceError(tr(f"live UI port {port} conflicts with worker ports ({STABLE_PORT}, {DEV_PORT})",
                               f"实时界面的端口 {port} 与 Worker 的端口（{STABLE_PORT}、{DEV_PORT}）冲突"))

    web_dir = source_repo() / "apps" / "web"
    if not (web_dir / "package.json").is_file():
        raise InstanceError(tr(f"web app directory not found at {web_dir}", f"没有找到网页应用的文件夹：{web_dir}"))

    current = live_ui_status()
    if current["active"] and current["healthy"] and current["port"] == port:
        return current
    if current["active"]:
        stop_live_ui()

    prep = subprocess.run(
        node_tool_cmd(["node", "scripts/runtime/prepare-document-assets.mjs"]),
        cwd=str(web_dir),
        capture_output=True,
        text=True,
        encoding="utf-8", errors="replace",
    )
    if prep.returncode != 0:
        detail = ((prep.stderr or "") + "\n" + (prep.stdout or "")).strip()[-1000:]
        raise InstanceError(tr(f"prepare-document-assets failed (exit {prep.returncode}): {detail}",
                               f"prepare-document-assets 失败（退出码 {prep.returncode}）：{detail}"))

    state_dir = dev_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = dev_live_log_path()
    env = {
        **os.environ,
        "OPENPROGRAM_WEB_DEV_LIVE": "1",
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    cmd = node_tool_cmd(["npx", "next", "dev", "--turbopack", "-H", "127.0.0.1", "-p", str(port)])
    with log_path.open("wb") as log_handle:
        proc = subprocess.Popen(
            cmd,
            cwd=str(web_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **process_tree_popen_kwargs(),
        )

    deadline = time.monotonic() + timeout
    ready = False
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            tail = _log_tail(log_path)
            raise InstanceError(
                tr(f"next dev exited early (code {rc}); see {log_path}", f"next dev 提前退出（退出码 {rc}）；日志：{log_path}")
                + (f":\n{tail}" if tail else "")
            )
        if _upstream_ready(port):
            ready = True
            break
        time.sleep(0.25)

    try:
        pgid = os.getpgid(proc.pid)
    except (AttributeError, OSError):  # Windows has no process groups
        pgid = None

    if not ready:
        _kill_process_tree(proc.pid, pgid)
        tail = _log_tail(log_path)
        raise InstanceError(
            tr(f"next dev did not respond on 127.0.0.1:{port} within {timeout:.0f}s; see {log_path}",
               f"next dev 在 {timeout:.0f} 秒内没有在 127.0.0.1:{port} 上响应；日志：{log_path}")
            + (f":\n{tail}" if tail else "")
        )

    pointer = dev_live_upstream_path()
    staged = pointer.with_suffix(".json.incoming")
    payload = {
        "url": f"http://127.0.0.1:{port}",
        "port": port,
        "pid": proc.pid,
        "pgid": pgid,
        "web_dir": str(web_dir),
        "log_path": str(log_path),
        "started_at": time.time(),
    }
    staged.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(staged, 0o600)
    replace_file(staged, pointer)
    return live_ui_status()


def stop_live_ui() -> dict:
    """Stop the managed Next.js dev server and return Dev to its static bundle."""
    data = _read_live_pointer()
    try:
        dev_live_upstream_path().unlink(missing_ok=True)
    except OSError:
        pass
    if not data:
        return {"stopped": False, "pid": None}
    pid = data.get("pid")
    pgid = data.get("pgid")
    pid_val = pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None
    pgid_val = pgid if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0 else None
    was_alive = _pid_alive(pid_val) if pid_val else False
    _kill_process_tree(pid_val, pgid_val)
    return {"stopped": was_alive, "pid": pid_val}


def source_repo() -> Path:
    """The source checkout the development instance builds from.

    ``OPENPROGRAM_SOURCE_REPO`` wins; otherwise the path the last deploy
    recorded in ``~/.openprogram-dev/source-repo``.
    """
    value = os.environ.get("OPENPROGRAM_SOURCE_REPO", "").strip()
    if not value:
        try:
            value = (dev_state_dir() / SOURCE_REPO_FILE).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            value = ""
    if not value:
        raise InstanceError(tr(
            "no source checkout is known; set OPENPROGRAM_SOURCE_REPO or "
            "run scripts/local-instances/refresh-dev-instance.sh from the checkout once",
            "没有记录源码检出的位置；请设置 OPENPROGRAM_SOURCE_REPO，或在检出中运行一次 scripts/local-instances/refresh-dev-instance.sh"))
    repo = Path(value).expanduser()
    if not (repo / ".git").exists():
        raise InstanceError(tr(f"the recorded source checkout is not a Git repository: {repo}", f"记录的源码检出不是 Git 仓库：{repo}"))
    return repo


def _git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args],
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        raise InstanceError(result.stderr.strip() or tr(f"git {' '.join(args)} failed", f"git {' '.join(args)} 失败"))
    return result.stdout.strip()


def _ref(repo: Path, ref: str) -> str | None:
    value = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return value or None


def _read_revision(path: Path) -> str | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return value or None


def dev_revision() -> str | None:
    """The commit the development instance was last deployed from."""
    return _read_revision(dev_runtime_dir() / "source-revision")


def dev_python() -> Path:
    """The development runtime's interpreter, from its manifest."""
    runtime = dev_runtime_dir()
    try:
        manifest = json.loads((runtime / "runtime-manifest.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise InstanceError(tr("the development instance is not deployed; run `openprogram dev deploy`",
                               "开发版还没有部署；请运行 `openprogram dev deploy`")) from None
    return runtime / manifest["python"]


def validate_session_id(session_id: str) -> str:
    value = session_id.strip()
    if not _SESSION_ID_RE.fullmatch(value):
        raise InstanceError(tr(f"invalid session id: {session_id!r}", f"对话的 ID 无效：{session_id!r}"))
    return value


def auth_url(session_id: str | None = None) -> str:
    """A sign-in link for the development instance's current worker.

    The worker mints a new owner token every time it starts, so a browser
    signed in before a deploy has to sign in again with a fresh link.
    """
    validated = validate_session_id(session_id) if session_id is not None else None
    result = subprocess.run(
        [str(dev_python()), "-I", "-B", "-m", "openprogram", "web", "auth-url",
         "--base-url", f"http://127.0.0.1:{DEV_PORT}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "OPENPROGRAM_PROFILE": DEV_PROFILE})
    url = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if result.returncode != 0 or not url.startswith("http"):
        raise InstanceError(result.stderr.strip() or tr("the development instance gave no sign-in link; is it running?",
                                                        "开发版没有返回登录链接；请确认它正在运行"))
    if validated is None:
        return url
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/chat", urlencode({"open_session": validated}), parts.fragment))


def _dev_app_running() -> bool:
    # The Worker's launchd job runs the same executable as Node, "OpenProgram -e ...".
    pattern = f"^{DEV_APP_PATH.as_posix()}/Contents/MacOS/OpenProgram( --| [^-]|$)"
    result = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    return result.returncode == 0


def open_dev_app(session_id: str | None = None) -> None:
    """Open the macOS development desktop App, optionally jumping to ``session_id``."""
    if sys.platform != "darwin":
        raise InstanceError(tr("the development desktop App is macOS only", "开发版桌面 App 只支持 macOS"))
    if not DEV_APP_PATH.exists():
        raise InstanceError(tr(f"{DEV_APP_PATH} is not installed; run `openprogram dev deploy`",
                               f"没有安装 {DEV_APP_PATH}；请运行 `openprogram dev deploy`"))
    validated = validate_session_id(session_id) if session_id is not None else None
    if _dev_app_running() and validated is not None:
        executable = DEV_APP_PATH / "Contents" / "MacOS" / "OpenProgram"
        try:
            subprocess.Popen(
                [str(executable), f"--open-session={validated}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise InstanceError(tr(f"failed to signal {DEV_APP_PATH}: {exc}", f"无法通知 {DEV_APP_PATH}：{exc}")) from exc
        return
    command = ["open", "-a", str(DEV_APP_PATH)]
    if validated is not None:
        command.extend(["--args", f"--open-session={validated}"])
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise InstanceError(result.stderr.strip() or tr(f"failed to open {DEV_APP_PATH}", f"无法打开 {DEV_APP_PATH}"))


def stable_version() -> str | None:
    """The release version of the installed official App."""
    try:
        with (APP_PATH / "Contents" / "Info.plist").open("rb") as stream:
            value = plistlib.load(stream).get("CFBundleShortVersionString")
    except (OSError, plistlib.InvalidFileException):
        return None
    return value if isinstance(value, str) and value else None


def healthy(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
            return response.status == 200
    except OSError:
        return False


def _pending(repo: Path, deployed: str | None) -> list[dict]:
    """Commits on ``dev`` the development instance does not serve yet."""
    span = f"{deployed}..{DEV_BRANCH}" if deployed and _ref(repo, deployed) else DEV_BRANCH
    out = _git(repo, "log", "--format=%H%x1f%s", "--max-count=200", span, check=False)
    return [dict(zip(("sha", "subject"), line.split("\x1f", 1)))
            for line in out.splitlines() if "\x1f" in line]


def status() -> dict:
    """Both instances, and the ``dev`` commits a deploy would bring."""
    repo = source_repo()
    dev = dev_revision()
    return {
        "source_repo": str(repo),
        "stable": {
            "app": str(APP_PATH),
            "version": stable_version(),
            "port": STABLE_PORT,
            "healthy": healthy(STABLE_PORT),
        },
        "dev": {
            "branch": DEV_BRANCH,
            "branch_revision": _ref(repo, DEV_BRANCH),
            "deployed_revision": dev,
            "port": DEV_PORT,
            "url": f"http://127.0.0.1:{DEV_PORT}",
            "healthy": healthy(DEV_PORT),
        },
        "undeployed": _pending(repo, dev.removesuffix("-dirty") if dev else None),
        "live_ui": live_ui_status(),
    }


# Credentials the development instance may share. An API key is static, and an
# imported login reads another tool's login by reference. OAuth logins are not
# copied: their refresh tokens rotate, so two instances refreshing one login
# would sign each other out.
SHAREABLE_KINDS = frozenset({"api_key", "import"})
MODEL_CONFIG_KEYS = ("providers", "last_used_model")


def copy_models() -> dict:
    """Give the development instance the stable instance's model setup.

    Copies provider settings and the shareable credentials the development
    instance does not hold yet; returns what was copied and which providers'
    sign-ins must be signed in again there. The credential of a paired
    computer is not shared: the development instance is a device of its own,
    pairs itself, and its remotes then get its own credential
    (``remote_openprogram.renewed``). The stable instance's files are
    only read: its store is opened without the carry-over, which is the
    stable instance's own to run.
    """
    from openprogram.host.machines.proof import row_of
    from openprogram.models.auth.store import AuthStore

    from openprogram.models.auth.company_keys import COMPANY_MARK, KEYS_DIR

    source = AuthStore(root=stable_state_dir(), carry_over=False)
    target = AuthStore(root=dev_state_dir())
    copied, skipped = [], []
    # API keys are the companies' (``company_keys.py``): copy each company's.
    keys_dir = source.base_dir() / KEYS_DIR
    for path in sorted(keys_dir.glob("*.json")) if keys_dir.is_dir() else []:
        held = {(k.get("value") or "").strip() for k in target.company_keys(path.stem)}
        fresh = [k for k in source.company_keys(path.stem)
                 if (k.get("value") or "").strip() not in held and not row_of(k.get("value") or "")]
        for key in fresh:
            target.add_company_key(path.stem, key["value"], label=key.get("label") or "",
                                   source=key.get("source") or "web", key_id=key["id"])
        if fresh:
            copied.append(path.stem)
    for provider in source.providers():
        stored = [c for c in source.stored(provider).credentials if not c.metadata.get(COMPANY_MARK)]
        stored = [c for c in stored if not row_of(c.payload.auth_value or "")]
        shareable = [c for c in stored if c.kind in SHAREABLE_KINDS]
        if len(shareable) < len(stored):
            skipped.append(provider)
        held = target.stored(provider).credentials
        ids = {c.id for c in held}
        secrets = {c.payload.auth_value for c in held if c.payload.auth_value}
        added = 0
        for cred in shareable:
            if cred.id in ids or (cred.payload.auth_value and cred.payload.auth_value in secrets):
                continue
            target.add_credential(cred)
            added += 1
        if added:
            copied.append(provider)

    from openprogram.state.files.last_good import load_json
    from openprogram.state.files.private import _private_atomic_update
    from openprogram.state.user.config import clear_config_cache

    stable_config_path = stable_state_dir() / "config.json"
    try:
        stable_raw = stable_config_path.read_bytes()
    except FileNotFoundError:
        stable_raw = None
    loaded_stable = load_json(stable_config_path, stable_raw) if stable_raw is not None else {}
    stable_config = loaded_stable if isinstance(loaded_stable, dict) else {}

    model_updates = {key: stable_config[key] for key in MODEL_CONFIG_KEYS if key in stable_config}
    dev_dir = dev_state_dir()
    config_path = dev_dir / "config.json"
    if model_updates or config_path.exists():
        def _apply_model_config(raw: bytes | None) -> bytes:
            loaded_dev = load_json(config_path, raw) if raw is not None else {}
            dev_config = dict(loaded_dev) if isinstance(loaded_dev, dict) else {}
            dev_config.update(model_updates)
            return (json.dumps(dev_config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        _private_atomic_update(config_path, _apply_model_config, root=dev_dir)
        clear_config_cache()
    return {"copied": copied, "oauth_not_copied": skipped}


def _managed_worktree(repo: Path, path: Path, revision: str) -> Path:
    """A clean detached worktree at ``revision``; ignored build caches stay."""
    if not (path / ".git").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "worktree", "add", "--detach", str(path), revision)
        return path
    _git(path, "checkout", "--force", "--detach", revision)
    _git(path, "clean", "-fd")
    return path


def deploy_log() -> Path:
    """What the last deploy that was followed line by line printed."""
    return dev_state_dir() / "logs" / "deploy.log"


def last_deploy() -> dict | None:
    """What the last deploy that finished restarted, why, and how long its phases took."""
    try:
        value = json.loads((dev_state_dir() / DEPLOY_RESULT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _takes_the_lock_over(script: Path) -> bool:
    try:
        return DEPLOY_LOCK_ENV in script.read_text(encoding="utf-8")
    except OSError:
        return False


@contextmanager
def _deploy_lock() -> Iterator[Callable[[], None]]:
    """One deploy at a time on this machine, the checkout of its worktree included.

    The deploy script takes the lock over from here, so it stays held for as
    long as the script runs, whatever becomes of this process. Yields what
    lets it go earlier.
    """
    lock = dev_state_dir() / DEPLOY_LOCK
    holder = lock / "pid"
    lock.parent.mkdir(parents=True, exist_ok=True)
    unnamed_since = None
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            pass
        try:
            alive = _pid_alive(int(holder.read_text(encoding="ascii")))
            unnamed_since = None
        except (OSError, ValueError):
            # Its owner writes the PID right after it made the folder, or ended in between.
            unnamed_since = unnamed_since or time.monotonic()
            alive = time.monotonic() - unnamed_since < 5
        if alive:
            time.sleep(0.5)
        else:
            shutil.rmtree(lock, ignore_errors=True)
    holder.write_text(f"{os.getpid()}\n", encoding="ascii")

    def release() -> None:
        try:
            if int(holder.read_text(encoding="ascii")) == os.getpid():
                shutil.rmtree(lock, ignore_errors=True)
        except (OSError, ValueError):
            pass  # The script had it and let it go.

    try:
        yield release
    finally:
        release()


def _run(script: Path, cwd: Path, on_line: Callable[[str], None] | None = None) -> None:
    """Run ``script``; with ``on_line`` its output goes there and to :func:`deploy_log`."""
    environment = {**os.environ, DEPLOY_LOCK_ENV: str(os.getpid())}
    if on_line is None:
        code = subprocess.run(["bash", str(script)], cwd=str(cwd), env=environment).returncode
    else:
        deploy_log().parent.mkdir(parents=True, exist_ok=True)
        with open(deploy_log(), "w", encoding="utf-8") as log, subprocess.Popen(
            ["bash", str(script)], cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", env=environment,
        ) as process:
            for line in process.stdout:
                log.write(line)
                log.flush()
                on_line(line.rstrip("\n"))
            code = process.wait()
    if code != 0:
        raise InstanceError(tr(f"{script.name} failed (exit {code})", f"{script.name} 失败（退出码 {code}）"))


def deploy_checks() -> dict[str, bool]:
    """Which checks a deploy makes; every one that was not switched off."""
    try:
        lines = (dev_state_dir() / DEPLOY_CHECKS_FILE).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    return {name: f"{name}=off" not in lines for name in DEPLOY_CHECKS}


def set_deploy_check(name: str, on: bool) -> dict[str, bool]:
    """Switch one check (or ``all``) for every later deploy on this machine."""
    if name != "all" and name not in DEPLOY_CHECKS:
        raise InstanceError(tr(f"unknown check: {name} (there are {', '.join(DEPLOY_CHECKS)})",
                               f"没有检查 {name}（可用的有 {'、'.join(DEPLOY_CHECKS)}）"))
    checks = {each: on if name in (each, "all") else now for each, now in deploy_checks().items()}
    path = dev_state_dir() / DEPLOY_CHECKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    partial.write_text("".join(f"{each}=off\n" for each, now in checks.items() if not now), encoding="utf-8")
    replace_file(partial, path)
    return checks


def can_deploy() -> bool:
    """The deploy script and the runtime it switches use POSIX paths and symbolic links."""
    return sys.platform != "win32"


def deploy_dev(ref: str = DEV_BRANCH, on_line: Callable[[str], None] | None = None) -> str:
    """Build ``ref`` into the development runtime and restart what it changed.

    ``on_line`` gets each line the build prints, instead of the terminal;
    :func:`last_deploy` then says what restarted."""
    if not can_deploy():
        raise InstanceError(tr("deploying the development instance needs macOS or Linux", "部署开发版需要 macOS 或 Linux"))
    repo = source_repo()
    revision = _ref(repo, ref)
    if not revision:
        raise InstanceError(tr(f"unknown ref: {ref}", f"没有 Git 引用 {ref}"))
    with _deploy_lock() as release_lock:
        tree = _managed_worktree(repo, dev_state_dir() / "source", revision)
        script = tree / "scripts" / "local-instances" / "refresh-dev-instance.sh"
        if not _takes_the_lock_over(script):
            release_lock()  # The script of an older commit waits for the lock itself.
        _run(script, tree, on_line)
    return revision


def as_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)
