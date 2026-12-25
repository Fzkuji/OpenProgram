"""Explicit stable-Release or source-checkout upgrades."""
from __future__ import annotations

import contextlib
import io
import logging
import importlib.metadata
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from openprogram.host._platform.language import tr
from openprogram.host._platform.processes import console_text
from openprogram.interfaces.cli import terminal
from openprogram.state.user.update_channels import CHANNELS, CONFIG_KEY, DEFAULT_CHANNEL

_log = logging.getLogger(__name__)

PRODUCT_REPOSITORY = "Fzkuji/OpenProgram"
_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class UpgradeError(Exception):
    """Aborts the step chain. ``reason`` is the structured failure code."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def resolve_channel(name: Optional[str] = None) -> tuple[str, str, str]:
    """Resolve a channel to ``(channel_name, remote, ref)``.

    ``name`` wins; otherwise the persisted ``update.channel`` setting;
    otherwise the default. An unknown name is an error naming the known
    ones — never a silent fallback to stable.
    """
    if name is None:
        name = _configured_channel()
    if name not in CHANNELS:
        known = ", ".join(sorted(CHANNELS))
        raise UpgradeError(
            "unknown-channel",
            tr(f"unknown channel {name!r} — known channels: {known}", f"没有更新通道 {name!r}；可用的通道：{known}"),
        )
    remote, ref = CHANNELS[name]
    return name, remote, ref


def _configured_channel() -> str:
    try:
        from openprogram.state.user.config import read_config
        value = ((read_config().get("update") or {}).get("channel"))
    except Exception:
        return DEFAULT_CHANNEL
    return value if isinstance(value, str) and value else DEFAULT_CHANNEL


def _version_parts(value: str) -> tuple[int, int, int]:
    match = _VERSION.fullmatch(value)
    if match is None:
        raise UpgradeError("invalid-version", tr(f"invalid release version: {value!r}", f"发行版本号无效：{value!r}"))
    return tuple(int(part) for part in match.groups())


def _installed_version() -> str:
    try:
        return importlib.metadata.version("openprogram")
    except importlib.metadata.PackageNotFoundError as exc:
        raise UpgradeError(
            "unknown-version",
            tr("cannot read the installed OpenProgram version", "无法读取已安装的 OpenProgram 版本"),
        ) from exc


def _platform_runtime_names(version: str) -> tuple[str, str]:
    from openprogram.host._platform import environment

    target = environment.managed_release_target()
    if target is None:
        import platform

        raise UpgradeError(
            "unsupported-platform",
            tr(f"managed releases do not support {platform.system()} {platform.machine()}",
               f"正式发行版不支持 {platform.system()} {platform.machine()}"),
        )
    platform_name, arch, suffix, _installer_name = target
    archive = f"OpenProgram-{version}-runtime-{platform_name}-{arch}{suffix}"
    return archive, f"{archive}.sha256"


def _managed_release_status() -> dict[str, Any]:
    from openprogram.operations.self_update.github_release import github

    current = _installed_version()
    _version_parts(current)
    release = github.latest_release()
    if release is None:
        raise UpgradeError(
            "release-unavailable",
            tr("cannot read the latest stable GitHub Release. Check your connection "
               "(behind a proxy, set HTTPS_PROXY) and run `openprogram upgrade` again.",
               "无法读取 GitHub 上最新的正式 Release。请检查网络连接（使用代理时设置 HTTPS_PROXY），"
               "然后重新运行 `openprogram upgrade`。"),
        )
    moved = github.moved_repository(release)
    target = release["tag_name"][1:]
    _version_parts(target)
    archive, checksum = _platform_runtime_names(target)
    assets: dict[str, dict] = {}
    for asset in release["assets"]:
        if (
            not isinstance(asset, dict)
            or not isinstance(asset.get("name"), str)
            or not isinstance(asset.get("size"), int)
            or asset["size"] < 0
            or asset["name"] in assets
        ):
            raise UpgradeError("incomplete-release", tr("latest Release asset metadata is invalid", "最新 Release 的文件信息无效"))
        assets[asset["name"]] = asset
    required = ("release-manifest.json", archive, checksum)
    missing = [name for name in required if name not in assets]
    if missing:
        raise UpgradeError(
            "incomplete-release",
            tr(f"latest Release lacks the complete runtime asset(s): {', '.join(missing)}",
               f"最新 Release 缺少运行时文件：{'、'.join(missing)}"),
        )
    manifest = github.release_manifest(target, *moved)
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != 1
        or manifest.get("version") != target
        or not isinstance(manifest.get("files"), list)
    ):
        raise UpgradeError("incomplete-release", tr("latest Release manifest is invalid", "最新 Release 的清单无效"))
    files: dict[str, dict] = {}
    for item in manifest["files"]:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise UpgradeError("incomplete-release", tr("latest Release manifest entry is invalid", "最新 Release 的清单条目无效"))
        name = PurePosixPath(item["path"].replace("\\", "/")).name
        if (
            not name
            or name in files
            or not isinstance(item.get("bytes"), int)
            or item["bytes"] < 0
            or re.fullmatch(r"[a-f0-9]{64}", str(item.get("sha256", ""))) is None
        ):
            raise UpgradeError("incomplete-release", tr("latest Release manifest entry is invalid", "最新 Release 的清单条目无效"))
        files[name] = item
    for name in (archive, checksum):
        if name not in files or files[name]["bytes"] != assets[name]["size"]:
            raise UpgradeError(
                "incomplete-release",
                tr(f"latest Release manifest does not match {name}", f"最新 Release 的清单与 {name} 不一致"),
            )
    return {
        "current_version": current,
        "latest_version": target,
        "update_available": _version_parts(target) > _version_parts(current),
        "archive": archive,
        "repository": "/".join(moved) or PRODUCT_REPOSITORY,
    }


def _print_versions(status: dict[str, Any]) -> None:
    print(_line("current", "当前版本", status["current_version"]))
    print(_line("latest", "最新版本", status["latest_version"]))


def _line(en: str, zh: str, value: str) -> str:
    return f"  {terminal.fit(tr(en, zh), 15)}{value}"


def _whether_newer(available: bool) -> str:
    return _line("update", "更新", tr("available", "有可用更新") if available else tr("up to date", "已是最新"))


def run_managed_release_upgrade(
    *,
    check_only: bool,
    as_json: bool,
    dry_run: bool = False,
) -> int:
    from openprogram.operations.self_update.github_release import github

    try:
        status = _managed_release_status()
        if check_only or not status["update_available"]:
            if as_json:
                print(json.dumps({"ok": True, **status, "dry_run": dry_run}, indent=2))
            elif not check_only and terminal.is_tty(sys.stdout):
                terminal.say("done", tr(f"{status['current_version']} is the latest version.", f"{status['current_version']} 已是最新版本。"))
            else:
                _print_versions(status)
                print(_whether_newer(status["update_available"]))
            return 0

        if dry_run:
            payload = {
                "ok": True,
                **status,
                "dry_run": True,
                "planned": [
                    "download-versioned-installer",
                    "verify-complete-runtime",
                    "activate-current",
                ],
            }
            if as_json:
                print(json.dumps(payload, indent=2))
            else:
                _print_versions(status)
                print(_line("dry run", "试运行", tr("no files or processes changed", "没有更改任何文件或进程")))
            return 0

        target = status["latest_version"]
        from openprogram.host._platform import environment

        installer_name = (
            "install-release.ps1"
            if status["archive"].endswith(".zip")
            else "install-release.sh"
        )
        repository = status.get("repository", PRODUCT_REPOSITORY)
        moved = tuple(repository.split("/")) if repository != PRODUCT_REPOSITORY else ()
        installer = (
            github.release_installer(target, *moved, script_name=installer_name)
            if installer_name.endswith(".ps1")
            else github.release_installer(target, *moved)
        )
        if installer is None:
            raise UpgradeError(
                "installer-unavailable",
                tr(f"cannot read the versioned installer for v{target}", f"无法读取 v{target} 的安装程序"),
            )
        installer_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                prefix=f"openprogram-{target}-installer-",
                suffix=Path(installer_name).suffix,
                delete=False,
            ) as temporary:
                temporary.write(installer)
                installer_path = temporary.name
            if installer_name.endswith(".sh"):
                os.chmod(installer_path, 0o700)
            from openprogram.host.security import http_proxy

            allowed_environment = {
                "PATH", "HOME", "TMPDIR", "TMP", "TEMP",
                "USERPROFILE", "LOCALAPPDATA", "APPDATA", "SystemRoot",
                "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "ComSpec", "COMSPEC", "PATHEXT",
                "LANG", "LC_ALL", "LC_CTYPE",
                *http_proxy.PROXY_ENV_KEYS,
                "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
                "XDG_STATE_HOME", "OPENPROGRAM_STATE_DIR", "OPENPROGRAM_BIN_DIR",
            }
            env = http_proxy.subprocess_proxy_env({
                key: value
                for key, value in os.environ.items()
                if key in allowed_environment
            })
            env["OPENPROGRAM_VERSION"] = target
            env["OPENPROGRAM_REPOSITORY"] = repository
            command = environment.release_installer_command(installer_path)
            try:
                completed = subprocess.run(
                    command,
                    env=env,
                    capture_output=as_json,
                )
            except FileNotFoundError:
                fallback = environment.release_installer_fallback_command(
                    installer_path
                )
                if fallback is None:
                    raise
                completed = subprocess.run(
                    fallback,
                    env=env,
                    capture_output=as_json,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise UpgradeError(
                "installer-execution-failed",
                tr(f"cannot execute the versioned installer: {type(exc).__name__}", f"无法运行该版本的安装程序：{type(exc).__name__}"),
            ) from exc
        finally:
            if installer_path:
                try:
                    Path(installer_path).unlink(missing_ok=True)
                except OSError:
                    pass
        if completed.returncode != 0:
            detail = (console_text(completed.stderr) or console_text(completed.stdout)).strip()[-1000:]
            raise UpgradeError(
                "installer-failed",
                tr(f"versioned installer exited {completed.returncode}; current remains unchanged{f': {detail}' if detail else ''}",
                   f"该版本的安装程序以退出码 {completed.returncode} 结束；当前版本没有改变{f'：{detail}' if detail else ''}"),
            )
        if as_json:
            print(json.dumps({"ok": True, **status, "activated": target}, indent=2))
        else:
            print(tr(f"\nOpenProgram {target} is now the active CLI runtime.", f"\n命令行现在使用 OpenProgram {target}。"))
            print(tr("The existing worker is still running its previous version.", "正在运行的 Worker 仍是之前的版本。"))
            print(tr("Restart it when ready:", "需要时重启它："))
            print("  openprogram worker restart")
        return 0
    except UpgradeError as exc:
        if as_json:
            print(json.dumps({
                "ok": False,
                "reason": exc.reason,
                "detail": exc.detail,
            }))
        else:
            print(f"{exc.reason}: {exc.detail}")
        return 1


def persist_channel(name: str) -> None:
    """Save ``--channel`` as the new default. Validates first so a typo
    can never persist a channel that `upgrade` would then refuse."""
    resolve_channel(name)
    from openprogram.state.settings import set_setting
    set_setting(CONFIG_KEY, name)


# --------------------------------------------------------------- sentinel

# One file, overwritten at every step. The worker reads it on boot so the
# first chat turn after an upgrade can report what happened (phase 3);
# today it is the record you check when an upgrade dies mid-flight.
def _sentinel_path() -> Path:
    from openprogram.state.paths import ensure_state_dir
    return ensure_state_dir() / "upgrade-state.json"


def _write_sentinel(payload: dict) -> None:
    try:
        path = _sentinel_path()
        payload = {**payload, "updated_at": time.time()}
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:
        # Progress reporting must never fail an upgrade.
        _log.debug("upgrade progress sentinel not written", exc_info=True)


# ------------------------------------------------------------------- git


def repo_root() -> Path:
    """The git checkout containing the *installed* package.

    For the editable install that OpenProgram ships as, ``openprogram/``
    and ``.git`` are siblings. A non-checkout install cannot self-update
    through git.
    """
    import openprogram
    root = Path(openprogram.__file__).resolve().parents[1]
    if not (root / ".git").exists():
        raise UpgradeError(
            "not-a-checkout",
            tr(f"{root} is not a git checkout — `upgrade` needs a source install",
               f"{root} 不是 git 检出；`upgrade` 需要源码安装"),
        )
    return root


def _git(root: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(
        ["git", *args], cwd=str(root),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if check and res.returncode != 0:
        raise UpgradeError(
            "git-failed",
            tr(f"git {' '.join(args)} failed: {(res.stderr or res.stdout).strip()}",
               f"git {' '.join(args)} 失败：{(res.stderr or res.stdout).strip()}"),
        )
    return (res.stdout or "").strip()


def _head_sha(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD")


def _is_ancestor(root: Path, older: str, newer: str) -> bool:
    res = subprocess.run(
        ["git", "merge-base", "--is-ancestor", older, newer],
        cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return res.returncode == 0


def _changed_files(root: Path, old: str, new: str) -> list[str]:
    return [ln for ln in _git(root, "diff", "--name-only", old, new).splitlines() if ln]


# ------------------------------------------------------------- step chain


#: The steps as a person reads them, in order.
_STEP_NAMES = {
    "preflight": ("Look for new code", "查找新代码"), "checkout": ("Get the new code", "获取新代码"),
    "deps": ("Install what changed", "安装有变化的依赖"), "build": ("Build", "构建"), "probe": ("Try it in a copy", "在副本中试运行"),
    "restart": ("Restart", "重启"), "verify": ("Check the running one", "检查运行中的实例"),
}


class _Both(str):
    """What a step found: English, as the record of the upgrade keeps it, with its Chinese as ``zh``."""

    zh: str

    def __new__(cls, en: str, zh: str) -> "_Both":
        text = super().__new__(cls, en)
        text.zh = zh
        return text


def _told(text: str) -> str:
    """``text`` as the reader sees it."""
    return tr(text, getattr(text, "zh", text))


class _Steps:
    """Collects ``{name, ok, detail, duration_s}`` in order, printing live.

    On a person's terminal all the steps stand there from the start and are
    ticked in place; elsewhere each prints its line as it ends."""

    def __init__(self, quiet: bool, sentinel: Optional[dict] = None, *, planned: tuple[str, ...] = ()):
        self.rows: list[dict] = []
        self.quiet = quiet
        self.sentinel = sentinel
        self.planned = planned
        self.live: Any = None
        if planned and not quiet and terminal.can_animate(sys.stdout):
            self.live = terminal.Steps([tr(*_STEP_NAMES[name]) for name in planned])
            self.live.__enter__()
            self.live.start(tr(*_STEP_NAMES[planned[0]]))

    def close(self, ok: bool, detail: str = "") -> None:
        if self.live is not None:
            if ok and self.live.current:  # it was next, and was not needed
                self.live.state.pop(self.live.current)
                self.live.current = ""
            self.live.finish(ok, detail)
            self.live.__exit__()
            self.live = None

    def record(self, name: str, ok: bool, detail: str, started: float) -> None:
        row = {
            "name": name,
            "ok": ok,
            "detail": detail,
            "duration_s": round(time.monotonic() - started, 3),
        }
        self.rows.append(row)
        if self.live is not None:
            self.live.end(tr(*_STEP_NAMES[name]), ok, _told(detail), seconds=row["duration_s"])
            after = self.planned[self.planned.index(name) + 1:]
            if ok and after:
                self.live.start(tr(*_STEP_NAMES[after[0]]))
        elif not self.quiet:
            mark = tr("OK  ", "成功") if ok else tr("FAIL", "失败")
            print(f"  [{mark}] {tr(f'{name:<10}', terminal.fit(_STEP_NAMES[name][1], 16))} {_told(detail)}")
        if self.sentinel is not None:
            _write_sentinel({**self.sentinel, "steps": self.rows,
                             "current_step": name})


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _poll_backend_identity(
    port: int,
    timeout: float,
    expected_revision: Optional[str] = None,
) -> tuple[bool, str]:
    """Wait for a token-HMAC listener proof and optional revision match."""
    from openprogram.host.worker.ports import backend_is_ours

    deadline = time.monotonic() + timeout
    last = _Both("no response", "没有响应")
    while time.monotonic() < deadline:
        identified = backend_is_ours(
            port,
            expected_revision=expected_revision,
        )
        if identified is True and expected_revision is None:
            return True, _Both("healthy", "正常")
        if identified is True:
            return True, _Both(f"serving {expected_revision[:12]}", f"正在运行 {expected_revision[:12]}")
        last = _Both("listener ownership or revision proof not ready", "监听进程的归属或版本尚未得到确认")
        time.sleep(0.5)
    return False, _Both(f"timed out after {timeout:.0f}s — {last}", f"等待 {timeout:.0f} 秒后超时：{last.zh}")


def _cold_start_probe(root: Path, target_sha: str) -> str:
    """Boot the new code in an isolated profile on a scratch port.

    Catches import errors, config-schema breaks and port-binding failures
    before the real instance is touched. Also runs the doctor checks in a
    *subprocess* — the running CLI already imported the old modules, so
    an in-process run would grade the wrong code.
    """
    env = dict(os.environ)
    port = _free_port()
    env["OPENPROGRAM_PROFILE"] = "upgrade-probe"
    env["OPENPROGRAM_WEB_PORT"] = str(port)

    child = subprocess.Popen(
        [sys.executable, "-m", "openprogram.interfaces.cli", "worker", "run"],
        cwd=str(root), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        ok, detail = _poll_backend_identity(port, timeout=60.0)
        if not ok:
            raise UpgradeError("probe-failed", tr(f"cold start on :{port} {detail}", f"在端口 {port} 上冷启动：{_told(detail)}"))
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)

    doctor = subprocess.run(
        [sys.executable, "-X", "utf8", "-c",
         "import json;from openprogram.operations.diagnostics.checks import run_checks;"
         "print(json.dumps(run_checks()))"],
        cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    if doctor.returncode != 0:
        raise UpgradeError(
            "probe-failed",
            tr(f"doctor checks could not run: {(doctor.stderr or '').strip()[:300]}",
               f"无法运行 doctor 检查：{(doctor.stderr or '').strip()[:300]}"),
        )
    try:
        results = json.loads(doctor.stdout)
    except ValueError:
        raise UpgradeError("probe-failed", tr("doctor produced no parseable output", "doctor 的输出无法解析"))
    # The worker-port check legitimately fails inside the probe profile
    # (the probe worker is already stopped), so it is not a gate.
    blocking = [r for r in results
                if not r["ok"] and not r["label"].startswith("worker on")]
    if blocking:
        names = ", ".join(r["label"] for r in blocking)
        raise UpgradeError("probe-failed", tr(f"doctor check(s) failed: {names}", f"doctor 检查未通过：{names}"))
    return _Both(f"cold start ok on :{port}, {len(results)} doctor check(s)",
                 f"在端口 {port} 上冷启动成功，已运行 {len(results)} 项 doctor 检查")


# ------------------------------------------------------------------- run


def run_upgrade(*, channel: Optional[str] = None, dry_run: bool = False,
                as_json: bool = False, no_restart: bool = False,
                yes: bool = False) -> int:
    result: dict[str, Any] = {
        "ok": False, "steps": [],
        "from_sha": "", "to_sha": "", "reason": "",
    }
    # A dry run reports a plan; it writes nothing anywhere, sentinel included.
    planned = tuple(step for step in _STEP_NAMES if not (no_restart and step in ("restart", "verify")))
    steps = _Steps(quiet=as_json, sentinel=None if dry_run else result, planned=() if dry_run else planned)
    result["steps"] = steps.rows
    in_place, began = steps.live is not None, time.monotonic()

    def finish(ok: bool, reason: str = "", detail: str = "") -> int:
        steps.close(ok)
        result["ok"] = ok
        result["reason"] = reason
        if not dry_run:
            _write_sentinel({**result, "current_step": "done"})
        if as_json:
            print(json.dumps(result, indent=2))
        elif in_place:
            _tell_result(result, detail, terminal.clock(time.monotonic() - began))
        elif reason and not ok:
            print(tr(f"\nupgrade failed: {reason}", f"\n升级失败：{reason}"))
        return 0 if ok else 1

    try:
        name, remote, ref = resolve_channel(channel)
        root = repo_root()

        # 1. preflight — resolve target, refuse to touch a dirty tree.
        started = time.monotonic()
        if _git(root, "status", "--porcelain"):
            raise UpgradeError(
                "dirty-worktree",
                tr(f"{root} has uncommitted changes — commit or stash them first",
                   f"{root} 有未提交的改动；请先提交，或用 git stash 暂存"),
            )
        current = _head_sha(root)
        result["from_sha"] = current
        _git(root, "fetch", remote, ref)
        target = _git(root, "rev-parse", "FETCH_HEAD")
        result["to_sha"] = target
        if target == current:
            steps.record("preflight", True, _Both(f"already at {current[:12]}", f"已经是 {current[:12]}"), started)
            return finish(True, "already-up-to-date")
        if _is_ancestor(root, target, current) and not yes:
            raise UpgradeError(
                "downgrade-needs-confirmation",
                tr(f"{target[:12]} is older than HEAD {current[:12]} — pass --yes",
                   f"{target[:12]} 比 HEAD {current[:12]} 旧；确认降级请加 --yes"),
            )
        steps.record("preflight", True,
                     f"{name} → {remote}/{ref}: {current[:12]} → {target[:12]}",
                     started)

        if dry_run:
            planned = ["checkout", "deps", "build", "probe"]
            if not no_restart:
                planned += ["restart", "verify"]
            for step in planned:
                steps.record(step, True, _Both("planned (dry run)", "计划执行（试运行）"), time.monotonic())
            return finish(True, "dry-run")

        # 2. checkout — fast-forward only; never force.
        started = time.monotonic()
        res = subprocess.run(
            ["git", "merge", "--ff-only", "FETCH_HEAD"],
            cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if res.returncode != 0:
            # Detached HEAD or a diverged branch: a plain checkout of the
            # target sha is still correct and still non-destructive.
            checkout = subprocess.run(
                ["git", "checkout", target],
                cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if checkout.returncode != 0:
                raise UpgradeError(
                    "checkout-failed",
                    tr(f"cannot fast-forward and cannot check out {target[:12]}: "
                       f"{(res.stderr or '').strip()}",
                       f"无法快进，也无法检出 {target[:12]}：{(res.stderr or '').strip()}"),
                )
        steps.record("checkout", True, _Both(f"at {target[:12]}", f"位于 {target[:12]}"), started)

        # 3. deps — only when the manifests actually moved.
        started = time.monotonic()
        changed = _changed_files(root, current, target)
        done: list[str] = []
        if any(f in ("pyproject.toml", "setup.py") for f in changed):
            _run_or_fail([sys.executable, "-X", "utf8", "-m", "pip", "install", "-e", "."],
                         root, "deps-failed")
            done.append("pip install -e .")
        if "package-lock.json" in changed:
            _run_or_fail(
                [
                    "npm", "ci", "--include-workspace-root", "--ignore-scripts",
                ],
                root,
                "deps-failed",
                node_tool=True,
            )
            done.append("npm ci (frontend workspaces)")
        unchanged = _Both("unchanged", "没有变化")
        steps.record("deps", True, ", ".join(done) or unchanged, started)

        # 4. build — only the frontend workspaces that changed.
        started = time.monotonic()
        builds: list[str] = []
        if "package-lock.json" in changed or any(
            f.startswith("apps/web/") for f in changed
        ):
            _run_or_fail(
                ["npm", "run", "build", "--workspace", "apps/web"],
                root,
                "build-failed",
                node_tool=True,
            )
            builds.append("apps/web")
        if "package-lock.json" in changed or any(
            f.startswith("apps/cli/") for f in changed
        ):
            _run_or_fail(
                ["npm", "run", "build", "--workspace", "apps/cli"],
                root,
                "build-failed",
                node_tool=True,
            )
            builds.append("apps/cli")
        detail = f"npm run build ({', '.join(builds)})" if builds else unchanged
        steps.record("build", True, detail, started)

        # 5. probe — cold-start the new code in an isolated profile.
        started = time.monotonic()
        steps.record("probe", True, _cold_start_probe(root, target), started)

        if no_restart:
            return finish(True, "restart-skipped")

        # 6. restart — the existing worker restart, unchanged.
        started = time.monotonic()
        from openprogram.operations import worker as _worker
        said = io.StringIO()
        # What it prints would break the list of steps; a failure tells it.
        with contextlib.redirect_stdout(said) if in_place else contextlib.nullcontext():
            rc = _worker.restart_worker()
        if rc != 0:
            raise UpgradeError("restart-failed", tr(f"restart exited {rc}\n{said.getvalue()}",
                                                    f"重启以退出码 {rc} 结束\n{said.getvalue()}").strip())
        steps.record("restart", True, _Both("worker restarted", "Worker 已重启"), started)

        # 7. verify — the real instance must report the new sha.
        started = time.monotonic()
        from openprogram.operations.worker.lifecycle import resolve_worker_port
        port = resolve_worker_port()
        ok, detail = _poll_backend_identity(
            port,
            timeout=90.0,
            expected_revision=target,
        )
        steps.record("verify", ok, detail, started)
        if not ok:
            if not as_json and not in_place:
                print(tr("\nThe restarted instance is not serving the new code. "
                         "Roll back manually with:",
                         "\n重启后的实例没有运行新代码。请手动回滚："))
                print(f'  git -C "{root}" checkout {current}\n  openprogram restart')
            result["reason"] = "verify-failed"
            return finish(False, "verify-failed", tr(
                "The restarted instance is not serving the new code. "
                f'Roll back with: git -C "{root}" checkout {current}, then openprogram restart',
                f'重启后的实例没有运行新代码。回滚：先运行 git -C "{root}" checkout {current}，再运行 openprogram restart'))

        if not as_json and not in_place:
            print(tr(f"\nupgraded to {target[:12]} ({name}).", f"\n已升级到 {target[:12]}（{name}）。"))
        return finish(True, "")

    except UpgradeError as e:
        if not as_json and not in_place:
            print(tr(f"  [FAIL] {e.reason}: {e.detail}", f"  [失败] {e.reason}：{e.detail}"))
        return finish(False, e.reason, e.detail)
    except BaseException:
        steps.close(False, tr("stopped", "已停止"))
        raise


def _tell_result(result: dict, detail: str, took: str) -> None:
    """The closing lines under the steps that were ticked in place."""
    before, after = result["from_sha"][:12], result["to_sha"][:12]
    print()
    if result["reason"] == "already-up-to-date":
        terminal.say("done", tr(f"{before} is the latest code.", f"{before} 已是最新代码。"))
    elif result["ok"]:
        terminal.say("done", tr(f"{after} is in place, not restarted.", f"{after} 已就位，尚未重启。") if result["reason"] == "restart-skipped"
                     else tr(f"Now running {after}", f"现在运行 {after}"), detail=took,
                     hint="openprogram restart" if result["reason"] == "restart-skipped" else "")
    else:
        # The checkout is what moves the code; before it nothing changed.
        moved = any(row["name"] == "checkout" and row["ok"] for row in result["steps"])
        restarted = any(row["name"] == "restart" and row["ok"] for row in result["steps"])
        text = (tr("The new code did not come up.", "新代码没有启动。") if restarted
                else tr(f"The running OpenProgram did not change; the checkout is at {after}.",
                        f"运行中的 OpenProgram 没有改变；检出位于 {after}。") if moved else tr("Nothing changed.", "没有任何改变。"))
        terminal.say("failed", text, detail=detail)


def _run_or_fail(
    cmd: list[str], cwd: Path, reason: str, *, node_tool: bool = False
) -> None:
    if node_tool:
        from openprogram.host._platform.terminal import node_tool_cmd

        cmd = node_tool_cmd(cmd)
    res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        tail = (res.stderr or res.stdout or "").strip()[-500:]
        raise UpgradeError(reason, tr(f"{' '.join(cmd)} failed: {tail}", f"{' '.join(cmd)} 失败：{tail}"))


def run_status(*, channel: Optional[str] = None, as_json: bool = False) -> int:
    try:
        name, remote, ref = resolve_channel(channel)
        root = repo_root()
        current = _head_sha(root)
        _git(root, "fetch", remote, ref)
        target = _git(root, "rev-parse", "FETCH_HEAD")
    except UpgradeError as e:
        if as_json:
            print(json.dumps({"ok": False, "reason": e.reason, "detail": e.detail}))
        else:
            print(f"{e.reason}: {e.detail}")
        return 1

    available = target != current
    if as_json:
        print(json.dumps({
            "ok": True, "channel": name, "remote": remote, "ref": ref,
            "head_sha": current, "target_sha": target,
            "update_available": available,
        }, indent=2))
        return 0
    print(_line("channel", "更新通道", f"{name} ({remote}/{ref})"))
    print(_line("head", "当前提交", current))
    print(_line("target", "目标提交", target))
    print(_whether_newer(available))
    return 0




#: The phases of an official update as a person reads them.
_PHASES = {"checking": ("Look for an update", "查找更新"), "downloading": ("Download", "下载"),
           "staging_app": ("Put the new App together", "组装新 App"), "building": ("Build", "构建"),
           "verifying": ("Try it in a copy", "在副本中试运行"), "quiescing": ("Restart", "重启"), "switching": ("Restart", "重启")}


class _UpdateScreen:
    """An official update on a terminal: its phases as steps, ticked in place."""

    def __init__(self) -> None:
        self._steps = terminal.Steps(
            [tr(*_PHASES[phase]) for phase in ("checking", "downloading", "building", "verifying", "switching")])

    def __enter__(self) -> "_UpdateScreen":
        self._steps.__enter__()
        return self

    def __exit__(self, kind: Any, error: Any, trace: Any) -> None:
        if kind is not None:
            self.finish(False)
        self._steps.__exit__(kind, error, trace)

    def phase(self, name: str, downloaded: int = 0, total: int = 0) -> None:
        if name in _PHASES:
            size = 1024 ** 2
            self._steps.start(tr(*_PHASES[name]), tr(f"{downloaded / size:.0f} of {total / size:.0f} MB",
                                                     f"{downloaded / size:.0f} / {total / size:.0f} MB") if total else "")

    def finish(self, ok: bool) -> None:
        self._steps.finish(ok)

    def tell(self, ok: bool, text: str) -> None:
        terminal.say("done" if ok else "failed", text)


def _cmd_upgrade(args) -> int:
    from openprogram.operations.self_update.github_release.detect import (
        INSTALL_GUIDE, UPDATE_GUIDANCE, InstallMethod, UpdateRoute, detect_install_method, update_route,
    )
    from openprogram.host._platform.runtime_layout import current_runtime

    channel = getattr(args, "channel", None)
    as_json = bool(getattr(args, "json", False))
    check_only = bool(
        getattr(args, "check", False)
        or getattr(args, "upgrade_verb", None) == "status"
    )
    if current_runtime() is not None:
        from openprogram.operations.self_update.official.command import run

        dry_run = bool(getattr(args, "dry_run", False))
        watched = not (as_json or check_only or dry_run) and terminal.can_animate(sys.stdout)
        return run(
            getattr(args, "release_directory", None), as_json=as_json,
            check_only=check_only, dry_run=dry_run, screen=_UpdateScreen() if watched else None,
            prepare=bool(getattr(args, "prepare", False)),
            apply_held=bool(getattr(args, "apply_held", False)),
        )
    if getattr(args, "release_directory", None):
        print(json.dumps({"ok": False, "reason": "not-version-store", "detail": "--from needs a version-store install"})
              if as_json else tr("--from needs a version-store install", "--from 只能用于版本库安装"))
        return 1
    route = update_route()
    if route is UpdateRoute.DESKTOP_APP and not check_only:
        detail = tr(UPDATE_GUIDANCE[route], "这一份在桌面 App 中运行，由 App 更新。请打开 App 的“设置”，使用“检查更新”。")
        print(json.dumps({"ok": False, "reason": "use-desktop-update", "detail": detail}) if as_json else detail)
        return 1
    method = detect_install_method()
    if method is InstallMethod.MANAGED_RELEASE:
        if channel not in (None, "stable"):
            detail = tr(f"managed releases only support 'stable', not {channel!r}", f"正式发行版只支持 'stable'，不支持 {channel!r}")
            print(json.dumps({"ok": False, "reason": "unknown-channel", "detail": detail}) if as_json else f"unknown-channel: {detail}")
            return 1
        return run_managed_release_upgrade(
            check_only=check_only,
            as_json=as_json,
            dry_run=getattr(args, "dry_run", False),
        )
    if method is InstallMethod.UNKNOWN:
        detail = tr(UPDATE_GUIDANCE[UpdateRoute.REINSTALL],
                    f"这一份用其他方式安装（例如 pip），不能自行更新。请按此说明安装最新版本：{INSTALL_GUIDE}")
        print(json.dumps({"ok": False, "reason": "unknown-install", "detail": detail}) if as_json else f"unknown-install: {detail}")
        return 1

    if channel:
        # `--channel` both selects and persists (§4.4), so the next bare
        # `upgrade` follows the same line without repeating the flag.
        try:
            persist_channel(channel)
        except UpgradeError as e:
            print(json.dumps({"ok": False, "reason": e.reason, "detail": e.detail}) if as_json else f"{e.reason}: {e.detail}")
            return 1
    if check_only:
        return run_status(channel=channel,
                          as_json=getattr(args, "json", False))
    return run_upgrade(
        channel=channel,
        dry_run=getattr(args, "dry_run", False),
        as_json=getattr(args, "json", False),
        no_restart=getattr(args, "no_restart", False),
        yes=getattr(args, "yes", False),
    )
