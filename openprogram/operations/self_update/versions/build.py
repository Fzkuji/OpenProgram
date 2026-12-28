"""Build a sealed version from one commit.

Nothing here touches what is running: the work happens in
``versions/.staging-<update>`` and, when the dependency set changed,
``bases/.staging-<id>``. A failure removes both and leaves the task's worktree.
The one thing added to a base in use is the Tailscale sidecar, when it has none.

A base is reused whenever the dependency set is the same, and the frontend
bundle is cloned from the parent unless a change can alter it, so most builds
cost a Python copy and a compile. Sealing then gives back the disk space of
every file an earlier version already has (``sharing``).
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib

from openprogram.operations.self_update.delivery.activation import COMPONENTS, component_of

from openprogram.host._platform import runtime_layout as paths
from openprogram.host.security import http_proxy
from . import removal, store
from openprogram.host._platform.runtime_layout import Layout
from openprogram.host._platform import filesystem
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.state.files.text_encoding import decoded

_log = logging.getLogger(__name__)

GIB = 1024 ** 3
NEW_BASE_BYTES = 2 * GIB
VERSION_BYTES = 200 * 1024 ** 2
MARGIN_BYTES = 2 * GIB
TRIAL_COPY_CAP_BYTES = 4 * GIB
BASE_TIMEOUT = 3600
FRONTEND_TIMEOUT = 1800
STEP_TIMEOUT = 600
FRONTEND_COMPONENTS = frozenset({"web", "docs", "tui"})
DESTRUCTIVE_TRAILER = "Destructive-Migration"
# The generated reference pages read these; any other Python change leaves the
# bundle as it was. See scripts/docs_site/generate_reference.py.
REFERENCE_SOURCES = (
    "openprogram/interfaces/cli/",
    "openprogram/state/settings",
)
# Provider manifests under adapters/*/provider.json are read by
# generate_reference.py, which only renders id, endpoints.{ep}.{api,base_url},
# thinking.{default_effort,effort_map} keys, and cache keys (not model_overrides
# or Python adapter code).
_PROVIDER_MANIFEST_RE = re.compile(r"^openprogram/models/providers/adapters/[^/]+/provider\.json$")
# Build scripts see these and nothing else from the caller, so a candidate's
# build cannot read the owner's API keys.
_PASSED_THROUGH = (
    "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
    *http_proxy.PROXY_ENV_KEYS,
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "UV_NATIVE_TLS",
    "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "OPENSSL_DIR", "OPENSSL_STATIC", "MACOSX_DEPLOYMENT_TARGET",
)


class BuildError(RuntimeError):
    """The build stopped; the message says why, and nothing was left behind."""


class NotEnoughSpace(BuildError):
    """This machine is short of disk, which says nothing about the commit."""

    def __init__(self, message: str, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh


@dataclass(frozen=True)
class BuildRequest:
    update_id: str
    commit: str
    worktree: Path | None = None  # None builds in a temporary detached worktree.
    repository: Path | None = None  # Where to find the commit; defaults to the store's repo.
    parent: str | None = None  # The running version, when there is one.
    built_by: str = ""
    # A frontend bundle built elsewhere (an update's code layer), used instead of
    # building or cloning it.
    frontend_dir: Path | None = None
    # What the official update this version is made from says about itself:
    # ``{"commit", "sequence", "code_layer"}``, recorded in version.json.
    official: dict | None = None
    migration_boundary: str | None = None  # Public commit ID from the signed code layer.
    # Local checkout deploys opt into bundler/export caching; release builds leave False.
    incremental_assets: bool = False


@dataclass(frozen=True)
class BuildResult:
    version: str
    base: str
    new_base: bool
    frontend_rebuilt: bool
    components: tuple[str, ...]
    path: Path


def _base_environment(layout: Layout) -> dict[str, str]:
    home = layout.toolchain / "build-home"
    home.mkdir(parents=True, exist_ok=True)
    environment = http_proxy.subprocess_proxy_env(
        {name: os.environ[name] for name in _PASSED_THROUGH if name in os.environ}
    )
    # The build's own profile, all of it: Windows tools keep caches under
    # LOCALAPPDATA and APPDATA. Without these folders and SYSTEMDRIVE PowerShell
    # writes its module cache to Microsoft\Windows\PowerShell under the working
    # directory, the worktree, which the next build then refuses as uncommitted changes.
    # Only Windows reads the two; elsewhere they are inert.
    local_app_data, app_data = home / "AppData" / "Local", home / "AppData" / "Roaming"
    local_app_data.mkdir(parents=True, exist_ok=True)
    app_data.mkdir(parents=True, exist_ok=True)
    environment.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(local_app_data),
        "APPDATA": str(app_data),
        "UV_CACHE_DIR": str(layout.toolchain / "cache" / "uv"),
        "npm_config_cache": str(layout.toolchain / "cache" / "npm"),
        "npm_config_update_notifier": "false",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    })
    # A dependency with no wheel for this machine is compiled; rustup keeps its
    # toolchains under the real home, which the build's own HOME hides.
    rustup = Path.home() / ".rustup"
    if "RUSTUP_HOME" not in environment and rustup.is_dir():
        environment["RUSTUP_HOME"] = str(rustup)
    return environment


def _note_use(*folders: Path) -> None:
    """Say that a build uses these now: retention removes what no build has used for a while."""
    for folder in folders:
        if folder.is_dir():
            os.utime(folder)


def _run(
    command: list[str], *, environment: dict[str, str], cwd: Path | None = None,
    timeout: float = STEP_TIMEOUT, what: str,
) -> None:
    try:
        result = run_with_deadline(
            command, cwd=str(cwd) if cwd else None, env=environment,
            stdin=subprocess.DEVNULL, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise BuildError(f"{what} took longer than {int(timeout)} s") from exc
    except OSError as exc:
        raise BuildError(f"{what} could not start: {exc}") from exc
    if result.returncode != 0:
        # PowerShell writes in the system code page, and node, npm and uv in UTF-8.
        detail = decoded(result.stderr or result.stdout).strip()[-2000:]
        raise BuildError(f"{what} failed: {detail}")


def _git(arguments: list[str], cwd: Path, *, binary: bool = False, timeout: float = STEP_TIMEOUT) -> str | bytes:
    environment = {
        key: os.environ[key]
        for key in (
            "PATH",
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "COMSPEC",
            "PATHEXT",
            "TEMP",
            "TMP",
            "TMPDIR",
            "HOME",
            "USERPROFILE",
            "GIT_EXEC_PATH",
            "GIT_TEMPLATE_DIR",
        )
        if key in os.environ
    }
    environment.setdefault("PATH", os.defpath)
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    try:
        result = run_with_deadline(
            [
                "git",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.longpaths=true",
                *arguments,
            ],
            cwd=str(cwd), env=environment, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BuildError(f"git {arguments[0]} failed: {exc}") from exc
    if result.returncode != 0:
        raise BuildError(f"git {arguments[0]} failed: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout if binary else result.stdout.decode("utf-8", "replace")


def _clone_tree(source: Path, target: Path) -> None:
    """Copy a tree, as a copy-on-write clone where the filesystem has them."""
    target.parent.mkdir(parents=True, exist_ok=True)
    command = None
    if sys.platform == "darwin":
        command = ["cp", "-c", "-R", "-p", str(source), str(target)]
    elif sys.platform.startswith("linux"):
        command = ["cp", "--reflink=auto", "-R", "-p", str(source), str(target)]
    if command is not None and subprocess.run(command, capture_output=True, timeout=600).returncode == 0:
        return
    removal.remove_tree(target)
    filesystem.copy_tree(source, target)


def _trial_copy_bytes(state_dir: Path) -> int:
    """About what the trial's data copy will take, capped as the copy itself is."""
    total = 0
    for pattern in ("*.db", "*.sqlite3"):
        for path in state_dir.rglob(pattern):
            if "runtime" in path.relative_to(state_dir).parts:
                continue
            try:
                total += path.stat().st_size
            except OSError:
                continue
    from ..trial.data_copy import recent_conversations

    for chat in recent_conversations(state_dir):
        total += sum(path.stat().st_size for path in chat.rglob("*") if path.is_file() and not path.is_symlink())
    return min(total, TRIAL_COPY_CAP_BYTES)


def required_space(layout: Layout, *, new_base: bool, tried_here: bool = True) -> int:
    trial = _trial_copy_bytes(layout.root.parent) if tried_here else 0
    return (NEW_BASE_BYTES if new_base else 0) + VERSION_BYTES + trial + MARGIN_BYTES


def check_space(layout: Layout, *, new_base: bool, tried_here: bool = True) -> None:
    required = required_space(layout, new_base=new_base, tried_here=tried_here)
    available = shutil.disk_usage(layout.root).free
    if available < required:
        raise NotEnoughSpace(
            f"not enough disk space: the update needs {required / GIB:.1f} GB and "
            f"{available / GIB:.1f} GB is free, {paths.disk_shortfall(required, available)} short",
            f"磁盘空间不足：更新需要 {required / GIB:.1f} GB，可用 {available / GIB:.1f} GB，"
            f"还差 {paths.disk_shortfall(required, available)}",
        )


def _git_commit(worktree: Path, ref: str) -> str | None:
    """Resolve *ref* to a commit object in *worktree*, or ``None`` if absent."""
    completed = run_with_deadline(
        ["git", "-C", str(worktree), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        encoding="utf-8", errors="replace", text=True, timeout=120,
    )
    if completed.returncode != 0:
        return None
    resolved = completed.stdout.strip()
    return resolved or None


_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")


def _resolve_parent_commit(worktree: Path, parent_commit: str | None) -> str | None:
    """Resolve *parent_commit* in *worktree*, bridging official seed refs when present."""
    if not parent_commit:
        return None
    if _COMMIT_SHA.fullmatch(parent_commit):
        bridged = _git_commit(worktree, f"refs/openprogram/official/{parent_commit}")
        if bridged is not None:
            return bridged
    return _git_commit(worktree, parent_commit)


def changed_paths(worktree: Path, parent_commit: str | None, commit: str) -> list[str] | None:
    """Paths between the parent and the commit; ``None`` when there is no parent."""
    resolved_parent = _resolve_parent_commit(worktree, parent_commit)
    if resolved_parent is None:
        return None
    output = str(_git(["diff", "--name-only", "--no-renames", "-z", f"{resolved_parent}..{commit}"], worktree))
    return [path for path in output.split("\0") if path]


def components_of(paths_changed: list[str] | None) -> tuple[str, ...]:
    if paths_changed is None:
        return COMPONENTS
    found: set[str] = set()
    for path in paths_changed:
        component = component_of(path)
        if component == "full":
            return COMPONENTS
        if component is not None:
            found.add(component)
    return tuple(name for name in COMPONENTS if name in found)


def _is_provider_manifest(path: str) -> bool:
    return bool(_PROVIDER_MANIFEST_RE.fullmatch(path))


def _provider_manifest_reference_view(raw: bytes | None) -> dict | None:
    """Extract only the provider.json fields rendered by generate_reference.py."""
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {"__unparseable__": hashlib.sha256(raw).hexdigest()}
    if not isinstance(data, dict):
        return {"__invalid__": True}
    endpoints_raw = data.get("endpoints")
    endpoints: dict[str, dict[str, object]] = {}
    if isinstance(endpoints_raw, dict):
        for ep_name, ep in sorted(endpoints_raw.items()):
            if isinstance(ep, dict):
                endpoints[str(ep_name)] = {
                    "api": ep.get("api"),
                    "base_url": ep.get("base_url"),
                }
    thinking_raw = data.get("thinking")
    thinking: dict[str, object] | None = None
    if isinstance(thinking_raw, dict):
        effort_map = thinking_raw.get("effort_map")
        thinking = {
            "default_effort": thinking_raw.get("default_effort"),
            "effort_keys": list(effort_map.keys()) if isinstance(effort_map, dict) else [],
        }
    cache_raw = data.get("cache")
    cache_keys = sorted(str(k) for k in cache_raw.keys()) if isinstance(cache_raw, dict) and cache_raw else []
    return {
        "id": data.get("id"),
        "endpoints": endpoints,
        "thinking": thinking,
        "cache_keys": cache_keys,
    }


def _read_optional_commit_bytes(repository: Path, commit: str, relative: str) -> bytes | None:
    probe = run_with_deadline(
        ["git", "-c", f"core.hooksPath={os.devnull}", "cat-file", "-e", f"{commit}:{relative}"],
        cwd=str(repository), timeout=60,
    )
    if probe.returncode != 0:
        return None
    return _read_commit_bytes(repository, commit, relative)


def _provider_manifest_affects_docs(
    repository: Path | None, parent_commit: str | None, commit: str | None, path: str,
) -> bool:
    """Whether *path* changed any field that generate_reference.py renders."""
    if repository is None or not parent_commit or not commit:
        return True
    try:
        before = _provider_manifest_reference_view(_read_optional_commit_bytes(repository, parent_commit, path))
        after = _provider_manifest_reference_view(_read_optional_commit_bytes(repository, commit, path))
    except BuildError:
        return True
    return before != after


def frontend_change_scope(
    paths_changed: list[str] | None,
    *,
    repository: Path | None = None,
    parent_commit: str | None = None,
    commit: str | None = None,
) -> str | None:
    """Return ``"full"``, ``"docs"``, or ``None`` for the frontend rebuild scope."""
    if paths_changed is None:
        return "full"
    needs_docs = False
    for path in paths_changed:
        component = component_of(path)
        if component == "full" or component in ("web", "tui"):
            return "full"
        if component == "docs":
            needs_docs = True
        elif component == "python":
            if path.startswith(REFERENCE_SOURCES):
                needs_docs = True
            elif _is_provider_manifest(path) and _provider_manifest_affects_docs(
                repository, parent_commit, commit, path,
            ):
                needs_docs = True
    return "docs" if needs_docs else None


def frontend_changes(paths_changed: list[str] | None) -> bool:
    """Whether this change can alter the Web, docs and terminal bundle."""
    return frontend_change_scope(paths_changed) is not None


def _read_bytes(worktree: Path, relative: str) -> bytes:
    try:
        return (worktree / relative).read_bytes()
    except OSError as exc:
        raise BuildError(f"the commit has no {relative}: {exc}") from exc


def _read_commit_bytes(repository: Path, commit: str, relative: str) -> bytes:
    """Read *relative* directly from *commit* without checking out a worktree."""
    try:
        return bytes(_git(["show", f"{commit}:{relative}"], repository, binary=True))
    except BuildError as exc:
        raise BuildError(f"the commit has no {relative}: {exc}") from exc


def _source_bytes(source: Path, commit: str, relative: str, *, checked_out: bool) -> bytes:
    return _read_bytes(source, relative) if checked_out else _read_commit_bytes(source, commit, relative)


def _base_id(source: Path, commit: str, *, checked_out: bool = True) -> str:
    tailnet = run_with_deadline(
        ["git", "rev-parse", "--verify", "--quiet", f"{commit}:{paths.TAILNET_SOURCE}"],
        cwd=str(source), encoding="utf-8", errors="replace", text=True, timeout=60,
    )
    return paths.make_base_id(
        uv_lock=_source_bytes(source, commit, "uv.lock", checked_out=checked_out),
        pyproject=_source_bytes(source, commit, "pyproject.toml", checked_out=checked_out),
        product_runtime=_source_bytes(source, commit, "scripts/release/product-runtime.json", checked_out=checked_out),
        tailnet=tailnet.stdout.strip() if tailnet.returncode == 0 else "",
    )


def _check_python_minor(layout: Layout, base_id: str) -> None:
    """The launcher embeds one Python minor; a candidate may not change it, unless a staged shell brings it."""
    if not paths.shell_hosts(layout, None, base_id, compat=False):
        raise BuildError(
            f"this change moves Python to {paths.base_minor(base_id)}, and the installed launcher "
            "is built for another; it needs a new signed release"
        )


def _build_base(
    layout: Layout, worktree: Path, staging: Path, clone_from: Path | None, environment: dict[str, str],
) -> None:
    if os.name == "nt":
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                   str(worktree / "scripts/release/build-base.ps1"), "-Dest", str(staging)]
        if clone_from is not None:
            command += ["-CloneFrom", str(clone_from)]
    else:
        command = ["bash", str(worktree / "scripts/release/build-base.sh"), "--dest", str(staging)]
        if clone_from is not None:
            command += ["--clone-from", str(clone_from)]
    _note_use(layout.toolchain / "cache" / "uv")
    _run(command, environment=environment, cwd=worktree, timeout=BASE_TIMEOUT, what="building the base")
    if not paths.base_python(staging).exists():
        raise BuildError("the base build produced no Python")


def _ready_libraries(python: Path, environment: dict[str, str]) -> None:
    try:
        _run([str(python), "-I", "-B", "-m", "openprogram.operations.worker.library_readiness"],
             environment=environment, what="preparing the libraries")
    except BuildError as exc:
        # The Worker does what is missing.
        _log.warning("%s", exc)


def _native_member(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
    """The ``data`` filter, with names a path of the extended-length form takes: that one knows no ``/``."""
    checked = tarfile.data_filter(member, destination)
    return checked.replace(name=checked.name.replace("/", os.sep), deep=False)


def _extract_archive(worktree: Path, commit: str, pathspecs: list[str], destination: Path) -> None:
    environment = {
        key: os.environ[key]
        for key in (
            "PATH",
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "COMSPEC",
            "PATHEXT",
            "TEMP",
            "TMP",
            "TMPDIR",
            "HOME",
            "USERPROFILE",
            "GIT_EXEC_PATH",
            "GIT_TEMPLATE_DIR",
        )
        if key in os.environ
    }
    environment.setdefault("PATH", os.defpath)
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    with tempfile.TemporaryFile() as buffer:
        try:
            run_with_deadline(
                [
                    "git",
                    "-c",
                    f"core.hooksPath={os.devnull}",
                    "-c",
                    "core.longpaths=true",
                    "archive",
                    "--format=tar",
                    commit,
                    "--",
                    *pathspecs,
                ],
                cwd=str(worktree), stdout=buffer, timeout=STEP_TIMEOUT, check=True,
                env=environment,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise BuildError(f"git archive failed: {exc}") from exc
        buffer.seek(0)
        dest_fs = filesystem.deep_directory(destination)
        dest_fs.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=buffer, mode="r:") as archive:
            archive.extractall(dest_fs, filter=_native_member)


def _write_dist_info(site: Path, source: Path, commit: str, *, checked_out: bool = True) -> str:
    """The distribution metadata ``importlib.metadata`` finds; returns the version."""
    project = tomllib.loads(_source_bytes(source, commit, "pyproject.toml", checked_out=checked_out).decode("utf-8"))["project"]
    package_version = str(project["version"])
    info = site / f"openprogram-{package_version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: openprogram\nVersion: {package_version}\n", encoding="utf-8",
    )
    (info / "INSTALLER").write_text("openprogram-version-build\n", encoding="utf-8")
    (info / "top_level.txt").write_text("openprogram\n", encoding="utf-8")
    (info / "RECORD").write_text("", encoding="utf-8")
    scripts = project.get("scripts") or {}
    if scripts:
        entries = "".join(f"{name} = {target}\n" for name, target in scripts.items())
        (info / "entry_points.txt").write_text(f"[console_scripts]\n{entries}", encoding="utf-8")
    (site / "openprogram" / "_build_revision.txt").write_text(commit + "\n", encoding="ascii")
    return package_version


def toolchain_id(package_lock: bytes) -> str:
    """The id of a ``node_modules``, which every release's own version number leaves unchanged."""
    try:
        lock = json.loads(package_lock)
        lock.pop("version", None)
        for name, package in lock.get("packages", {}).items():
            if not name.startswith("node_modules/") and "/node_modules/" not in name:
                package.pop("version", None)  # The root and the workspace packages are ours.
    except (ValueError, AttributeError):
        return hashlib.sha256(package_lock).hexdigest()[:16]
    return hashlib.sha256(json.dumps(lock, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _drop_junctions(root: Path) -> None:
    """Remove the workspace links npm made on Windows.

    There they are junctions holding the absolute path of the build's own
    worktree, which is gone afterwards; nothing reads through them.
    """
    if os.name != "nt":
        return
    for current, directories, _names in os.walk(root):
        for name in list(directories):
            entry = os.path.join(current, name)
            if os.path.isjunction(entry):
                os.rmdir(entry)
                directories.remove(name)


def _ensure_toolchain(layout: Layout, worktree: Path, environment: dict[str, str]) -> Path:
    """``node_modules`` for this lock file, fetched the first time it is needed."""
    toolchain = layout.toolchain / toolchain_id(_read_bytes(worktree, "package-lock.json"))
    _note_use(toolchain, layout.toolchain / "cache" / "npm")
    if not (toolchain / "node_modules").is_dir():
        _fetch_toolchain(toolchain, worktree, environment)
    return toolchain


def _fetch_toolchain(toolchain: Path, worktree: Path, environment: dict[str, str]) -> None:
    staging = toolchain.with_name(f".staging-{toolchain.name}")
    removal.remove_tree(staging)
    staging.mkdir(parents=True)
    npm = shutil.which("npm", path=environment["PATH"])
    if npm is None:
        raise BuildError("npm is missing from the base")
    _run([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], environment=environment,
         cwd=worktree, timeout=FRONTEND_TIMEOUT, what="fetching the Web dependencies (this needs network)")
    for current, directories, _names in os.walk(worktree):
        if ".git" in directories:
            directories.remove(".git")
        if "node_modules" in directories:
            directories.remove("node_modules")
            source = Path(current) / "node_modules"
            target = staging / source.relative_to(worktree)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
    if not (staging / "node_modules").is_dir():
        removal.remove_tree(staging)
        raise BuildError("npm ci produced no node_modules")
    _drop_junctions(staging)
    filesystem.move_folder(staging, toolchain)


def _stage_frontend(
    layout: Layout,
    worktree: Path,
    target: Path,
    venv_python: Path,
    environment: dict[str, str],
    *,
    incremental: bool = False,
) -> None:
    toolchain = _ensure_toolchain(layout, worktree, environment)
    # One bad docs page shows as an error page; it must not stop an update.
    variables = {
        **environment,
        "OPENPROGRAM_DOCS_PYTHON": str(venv_python),
        "OPENPROGRAM_DOCS_FORMAT": "quarantine",
    }
    if incremental or os.environ.get("OPENPROGRAM_INCREMENTAL_ASSETS") == "1":
        variables["OPENPROGRAM_INCREMENTAL_ASSETS"] = "1"
    if os.name == "nt":
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                   str(worktree / "scripts/release/stage-release-assets.ps1"), "-NodeModules", str(toolchain)]
    else:
        command = ["bash", str(worktree / "scripts/release/stage-release-assets.sh"), "--node-modules", str(toolchain)]
    _run(command, environment=variables, cwd=worktree, timeout=FRONTEND_TIMEOUT, what="building the Web and docs bundle")
    staged = paths.frontend_bundle(worktree)
    if not (staged / "index.html").is_file():
        raise BuildError("the frontend build produced no index.html")
    removal.remove_tree(target)
    _clone_tree(staged, target)


def _can_stage_docs_only(worktree: Path, parent_bundle: Path | None) -> bool:
    return (
        parent_bundle is not None
        and (parent_bundle / "index.html").is_file()
        and (parent_bundle / "tui" / "index.cjs").is_file()
        and (worktree / "scripts/docs_site/build.py").is_file()
        and (worktree / "scripts/release/prune-bundled-docs.py").is_file()
        and (worktree / "apps/web/app/favicon.ico").is_file()
    )


def _stage_docs_only(
    worktree: Path,
    target: Path,
    parent_bundle: Path,
    venv_python: Path,
    environment: dict[str, str],
) -> None:
    """Reuse parent Web + TUI assets and rebuild only the bundled docs site."""
    variables = {
        **environment,
        "OPENPROGRAM_DOCS_FORMAT": "quarantine",
    }
    _run([str(venv_python), "-m", "scripts.docs_site.build"], environment=variables, cwd=worktree,
         timeout=FRONTEND_TIMEOUT, what="building the docs bundle")
    docs_source = worktree / "docs" / "_site"
    if not (docs_source / "index.html").is_file():
        raise BuildError("the docs build produced no index.html")
    removal.remove_tree(target)
    _clone_tree(parent_bundle, target)
    docs_target = target / "docs"
    removal.remove_tree(docs_target)
    _clone_tree(docs_source, docs_target)
    _run([str(venv_python), str(worktree / "scripts/release/prune-bundled-docs.py"), str(docs_target)],
         environment=variables, cwd=worktree, timeout=STEP_TIMEOUT, what="pruning bundled docs")


def _copy_desktop(worktree: Path, commit: str, staging: Path) -> None:
    listed = str(_git(["ls-tree", "--name-only", commit, "apps/desktop/"], worktree)).splitlines()
    wanted = [
        name for name in listed
        if Path(name).name.startswith("main") or Path(name).name == "package.json"
    ]
    if not any(Path(name).name.startswith("main") for name in wanted):
        raise BuildError("the commit has no apps/desktop/main*")
    scratch = filesystem.make_staging_directory(staging)
    try:
        _extract_archive(worktree, commit, wanted, scratch)
        filesystem.replace_file(scratch / "apps" / "desktop", staging / "desktop")
    finally:
        removal.remove_tree(scratch)


TAILNET = "openprogram-tailnet"


def _looks_in_base(site: Path) -> bool:
    """Whether this commit's code finds the sidecar in the base. Older code looks only in the version."""
    lookup = site / "openprogram" / "host" / "security" / "remote_access.py"
    try:
        return "running_base(" in lookup.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def _find_tailnet(
    worktree: Path, name: str, base: Path, parent: tuple[Path, ...], changed: list[str] | None,
    environment: dict[str, str],
) -> tuple[Path | None, bool]:
    """A sidecar for this commit, and whether it comes from this commit's ``apps/tailnet``."""
    if (base / "bin" / name).is_file():
        return base / "bin" / name, True
    kept = next((folder / "bin" / name for folder in parent if (folder / "bin" / name).is_file()), None)
    unchanged = changed is not None and not any(path.startswith("apps/tailnet/") for path in changed)
    if kept is not None and unchanged:
        return kept, True
    script = worktree / "scripts" / "release" / "build-tailnet.py"
    if script.is_file() and shutil.which("go", path=environment.get("PATH")):
        _run([sys.executable, "-I", str(script)], environment=environment, cwd=worktree,
             timeout=FRONTEND_TIMEOUT, what="building the Tailscale sidecar")
        found = list((worktree / "apps" / "tailnet" / "dist").glob(f"*/{name}"))
        if not found:
            raise BuildError("the Tailscale sidecar build produced no binary")
        return max(found, key=lambda path: path.stat().st_mtime), True
    return kept, False


def _place_tailnet(source: Path, target: Path) -> None:
    """Put the sidecar at ``target`` in one step: a base is in use, and its copy is there for good."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.name}.{os.getpid()}")
    try:
        if not filesystem.clone_file(source, partial):
            shutil.copy2(source, partial)
        partial.chmod(0o755)
        with open(partial, "rb+") as stream:
            os.fsync(stream.fileno())
        filesystem.replace_file(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _stage_tailnet(
    worktree: Path, staging: Path, base: Path, parent: tuple[Path, ...], changed: list[str] | None,
    environment: dict[str, str], *, shared: bool,
) -> None:
    """See that the version has the embedded Tailscale sidecar: in its base, else in its own ``bin/``.

    A base's id covers ``apps/tailnet``, so one copy in the base serves every
    version on it. An update's runtime layer brings it along; any other base
    gets it here once, from the ``parent`` (its version, then its base) while
    ``apps/tailnet`` is unchanged, else built with Go.

    The version has a copy of its own where the base cannot serve it: not
    ``shared`` (see :func:`_build`), or a changed sidecar on a machine without
    Go, which falls back to the parent's older one. With none at hand it runs
    without Open from anywhere.
    """
    name = TAILNET + (".exe" if os.name == "nt" else "")
    found, current = _find_tailnet(worktree, name, base, parent, changed, environment)
    if found is None:
        return
    if shared and current:
        try:
            if found != base / "bin" / name:
                _place_tailnet(found, base / "bin" / name)
            return
        except OSError:
            pass  # A base that cannot be written to: the version has its own after all.
    _place_tailnet(found, staging / "bin" / name)


def _read_shell_compat(layout: Layout, source: Path, commit: str, *, checked_out: bool = True) -> object:
    """This commit's shell contract; refuse it if the installed shell cannot host it."""
    if checked_out:
        try:
            raw = (source / "apps/desktop/shell/compat.json").read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BuildError(f"apps/desktop/shell/compat.json is unreadable: {exc}") from exc
    else:
        probe = run_with_deadline(
            ["git", "-c", f"core.hooksPath={os.devnull}", "cat-file", "-e", f"{commit}:apps/desktop/shell/compat.json"],
            cwd=str(source), timeout=60,
        )
        if probe.returncode != 0:
            return None
        raw = _read_commit_bytes(source, commit, "apps/desktop/shell/compat.json")
    try:
        declared = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise BuildError(f"apps/desktop/shell/compat.json is unreadable: {exc}") from exc
    value = declared.get("shell_compat")
    # The installed shell, or one staged for the next restart, must host it.
    if not paths.shell_hosts(layout, value):
        raise BuildError("this change needs a new signed shell release")
    return value


def _repoint_venv(venv: Path, staged_base: Path, final_base: Path) -> None:
    """A venv names its base by absolute path; move it from staging to the real one."""
    config = venv / "pyvenv.cfg"
    config.write_text(config.read_text(encoding="utf-8").replace(str(staged_base), str(final_base)), encoding="utf-8")
    binary = venv / ("Scripts" if os.name == "nt" else "bin")
    for entry in binary.iterdir():
        if entry.is_symlink() and str(staged_base) in os.readlink(entry):
            target = os.readlink(entry).replace(str(staged_base), str(final_base))
            entry.unlink()
            entry.symlink_to(target)


def _settle_venv(venv: Path, staging: Path, final: Path) -> None:
    """Name the venv's final place. The shell activation scripts are never used."""
    config = venv / "pyvenv.cfg"
    config.write_text(config.read_text(encoding="utf-8").replace(str(staging), str(final)), encoding="utf-8")
    binary = venv / ("Scripts" if os.name == "nt" else "bin")
    for entry in binary.iterdir():
        if entry.name.lower().startswith("activate"):
            filesystem.remove_file(entry)


def published_migration(worktree: Path, commit: str) -> str | None:
    """Latest public declaration, including skipped previews. Never publish the trailer value."""
    fmt = f"%H %(trailers:key={DESTRUCTIVE_TRAILER},valueonly,unfold,separator=%x20)"
    history = str(_git(["log", "--first-parent", f"--format={fmt}", commit], worktree))
    for row in history.splitlines():
        revision, _, declaration = row.partition(" ")
        if declaration.strip():
            return revision
    return None


def _manifest_notes(worktree: Path, parent_commit: str | None, commit: str) -> dict:
    summary = str(_git(["log", "-1", "--format=%s", commit], worktree)).strip()
    resolved_parent = _resolve_parent_commit(worktree, parent_commit)
    revisions = f"{resolved_parent}..{commit}" if resolved_parent else f"{commit}^!" if _has_parent(worktree, commit) else commit
    trailers = str(_git(
        ["log", f"--format=%(trailers:key={DESTRUCTIVE_TRAILER},valueonly)", revisions], worktree,
    )).split()
    return {"summary": summary, "destructive_migration": " ".join(trailers) or None}


def _has_parent(worktree: Path, commit: str) -> bool:
    return " " in str(_git(["rev-list", "--parents", "-n", "1", commit], worktree)).strip()


def _check_worktree(worktree: Path, commit: str) -> None:
    head = str(_git(["rev-parse", "HEAD"], worktree)).strip()
    if head != commit:
        raise BuildError(f"the worktree is at {head[:12]}, not at {commit[:12]}")
    if str(_git(["status", "--porcelain"], worktree)).strip():
        raise BuildError("the worktree has uncommitted changes")


def _can_build_without_worktree(layout: Layout, request: BuildRequest, repository: Path) -> bool:
    """Whether ``request`` only needs Git object access (no checked-out worktree)."""
    if not request.parent:
        return False
    try:
        parent = store.read_manifest(layout, request.parent)
        base_id = _base_id(repository, request.commit, checked_out=False)
    except (BuildError, store.SealError):
        return False
    if not layout.base(base_id).is_dir():
        return False
    diff_parent = _resolve_parent_commit(repository, str(parent["commit"]))
    changed = changed_paths(repository, diff_parent, request.commit)
    if changed is None:
        return False
    if request.frontend_dir is None:
        previous_bundle = paths.frontend_bundle(paths.site_packages(layout.version(str(parent["id"])), str(parent["base"])))
        scope = frontend_change_scope(
            changed, repository=repository, parent_commit=diff_parent, commit=request.commit,
        )
        if scope is not None or not previous_bundle.is_dir():
            return False
    tailnet_name = TAILNET + (".exe" if os.name == "nt" else "")
    if any(path.startswith("apps/tailnet/") for path in changed) and not (layout.base(base_id) / "bin" / tailnet_name).is_file():
        return False
    return True


@contextmanager
def _source_for(layout: Layout, request: BuildRequest) -> Iterator[tuple[Path, bool]]:
    """Yield ``(source_dir, checked_out)``; skips temp worktree creation for object-only builds."""
    if request.worktree is not None:
        yield request.worktree, True
        return
    repository = request.repository or layout.repo
    if _can_build_without_worktree(layout, request, repository):
        yield repository, False
        return
    path = layout.work / f".build-{paths.require_id(request.update_id, 'update id')}"
    removal.remove_tree(path)
    layout.work.mkdir(parents=True, exist_ok=True)
    _git(["worktree", "add", "--detach", "--force", str(path), request.commit], repository)
    try:
        yield path, True
    finally:
        run_with_deadline(
            ["git", "worktree", "remove", "--force", str(path)],
            cwd=str(repository), timeout=120,
        )
        removal.remove_tree(path)


def _reuse_parent_bytecode(
    site: Path, parent_site: Path, changed: list[str] | None, *, cache_tag: str | None,
) -> set[str]:
    """Clone unchanged ``unchecked-hash`` ``.pyc`` files from the parent version.

    Returns the set of ``openprogram/``-relative ``.py`` paths whose bytecode was
    cloned cleanly. Returns an empty set when the filesystem lacks copy-on-write
    clones so callers fall back to a normal full compile.
    """
    if changed is None or not cache_tag:
        return set()
    parent_pkg = parent_site / "openprogram"
    target_pkg = site / "openprogram"
    if not parent_pkg.is_dir() or not target_pkg.is_dir():
        return set()
    changed_py = {
        path.removeprefix("openprogram/")
        for path in changed
        if path.startswith("openprogram/") and path.endswith(".py")
    }
    suffix = f".{cache_tag}.pyc"
    reused: set[str] = set()
    for current, _dirs, names in os.walk(parent_pkg):
        if os.path.basename(current) != "__pycache__":
            continue
        pkg_rel = Path(current).parent.relative_to(parent_pkg)
        dst_cache = target_pkg / pkg_rel / "__pycache__"
        for name in names:
            if not name.endswith(suffix):
                continue
            stem = name[: -len(suffix)]
            rel_py = (pkg_rel / f"{stem}.py").as_posix()
            if rel_py in changed_py:
                continue
            if not (target_pkg / rel_py).is_file():
                continue
            dst_cache.mkdir(parents=True, exist_ok=True)
            if not filesystem.clone_file(Path(current) / name, dst_cache / name):
                # Filesystem does not support independent clones: fall back to full compileall.
                return set()
            reused.add(rel_py)
    return reused


def _compile_package(
    venv_python: Path,
    site: Path,
    *,
    parent_site: Path | None,
    base_id: str,
    changed: list[str] | None,
    new_base: bool,
    environment: dict[str, str],
) -> None:
    """Compile ``openprogram`` to ``unchecked-hash`` bytecode, reusing unchanged parent ``.pyc`` clones."""
    compiled = filesystem.deep_directory(site)
    same_minor = paths.base_minor(base_id) == f"{sys.version_info.major}.{sys.version_info.minor}"
    reused: set[str] = set()
    if not new_base and parent_site is not None and same_minor:
        reused = _reuse_parent_bytecode(site, parent_site, changed, cache_tag=sys.implementation.cache_tag)
    if reused:
        target_pkg = site / "openprogram"
        all_py: list[str] = []
        for current, directories, names in os.walk(target_pkg):
            if os.path.basename(current) == "__pycache__":
                directories[:] = []
                continue
            rel_dir = Path(current).relative_to(target_pkg)
            for name in names:
                if name.endswith(".py"):
                    all_py.append((rel_dir / name).as_posix())
        pending = sorted(rel for rel in all_py if rel not in reused)
        if not pending:
            return
        if len(pending) <= 200:
            _run(
                [
                    str(venv_python), "-I", "-m", "compileall", "-q", "-f",
                    "--invalidation-mode", "unchecked-hash", "-s", str(compiled),
                    *(str(compiled / "openprogram" / rel) for rel in pending),
                ],
                environment=environment, what="compiling the package",
            )
            return
    _run([str(venv_python), "-I", "-m", "compileall", "-q", "--invalidation-mode", "unchecked-hash",
          "-s", str(compiled), str(compiled / "openprogram")],
         environment=environment, what="compiling the package")


def build_version(layout: Layout, request: BuildRequest) -> BuildResult:
    """Build and seal ``request.commit``. Raises :class:`BuildError`."""
    with store.build_lock(layout):
        return _build_locked(layout, request)


def _build_locked(layout: Layout, request: BuildRequest) -> BuildResult:
    staging = layout.staging(request.update_id)
    removal.remove_tree(staging)
    layout.versions.mkdir(parents=True, exist_ok=True)
    layout.bases.mkdir(parents=True, exist_ok=True)
    with _source_for(layout, request) as (worktree, checked_out):
        if checked_out:
            _check_worktree(worktree, request.commit)
        base_id = _base_id(worktree, request.commit, checked_out=checked_out)
        _check_python_minor(layout, base_id)
        staged_base = layout.base_staging(base_id)
        removal.remove_tree(staged_base)
        try:
            return _build(layout, request, worktree, staging, base_id, staged_base, checked_out=checked_out)
        except BuildError:
            raise
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, store.SealError,
                tarfile.TarError, tomllib.TOMLDecodeError) as exc:
            raise BuildError(f"the build failed: {exc}") from exc
        finally:
            removal.remove_tree(staging)
            removal.remove_tree(staged_base)


def _build(
    layout: Layout, request: BuildRequest, worktree: Path, staging: Path, base_id: str, staged_base: Path,
    *, checked_out: bool = True,
) -> BuildResult:
    parent = store.read_manifest(layout, request.parent) if request.parent else None
    parent_commit = str(parent["commit"]) if parent else None
    diff_parent = _resolve_parent_commit(worktree, parent_commit)
    final_base = layout.base(base_id)
    new_base = not final_base.is_dir()
    # Without a parent it is packed for other machines and never tried here. That build
    # runs on a Python without installed packages, which cannot read conversations.
    check_space(layout, new_base=new_base, tried_here=parent is not None)
    changed = changed_paths(worktree, diff_parent, request.commit)
    components = components_of(changed)
    environment = _base_environment(layout)

    # Tools come from the base; until one exists, from whatever built the caller.
    current_base = layout.base(str(parent["base"])) if parent else None
    tool_base = final_base if not new_base else current_base
    search = [str(tool_base / "bin")] if tool_base is not None and tool_base.is_dir() else []
    environment["PATH"] = os.pathsep.join([*search, os.environ.get("PATH", os.defpath)])
    environment["OPENPROGRAM_BUILD_PYTHON"] = sys.executable
    if new_base:
        _build_base(layout, worktree, staged_base, current_base if search else None, environment)
    using_base = staged_base if new_base else final_base

    venv = staging / "venv"
    staging.mkdir(parents=True)
    _run([str(paths.base_python(using_base)), "-m", "venv", "--without-pip", "--system-site-packages", str(venv)],
         environment=environment, what="creating the virtual environment")
    site = paths.site_packages(staging, base_id)
    site.mkdir(parents=True, exist_ok=True)
    _extract_archive(worktree, request.commit, ["openprogram", "pyproject.toml"], site)
    package_version = _write_dist_info(site, worktree, request.commit, checked_out=checked_out)
    venv_python = paths.venv_python(venv)
    environment["PATH"] = os.pathsep.join(
        [str(venv_python.parent), str(using_base / "bin"), os.environ.get("PATH", os.defpath)]
    )

    bundle = paths.frontend_bundle(site)
    parent_site = None
    previous_bundle = None
    if parent is not None:
        parent_site = paths.site_packages(layout.version(str(parent["id"])), str(parent["base"]))
        previous_bundle = paths.frontend_bundle(parent_site)
    scope = frontend_change_scope(
        changed, repository=worktree, parent_commit=diff_parent, commit=request.commit,
    )
    bundle_missing = previous_bundle is None or not previous_bundle.is_dir()
    rebuild = scope is not None or bundle_missing
    if request.frontend_dir is not None:
        _clone_tree(request.frontend_dir, bundle)
        rebuild = False
    elif rebuild:
        if scope == "docs" and not bundle_missing and _can_stage_docs_only(worktree, previous_bundle):
            _stage_docs_only(worktree, bundle, previous_bundle, venv_python, environment)  # type: ignore[arg-type]
        else:
            _stage_frontend(
                layout, worktree, bundle, venv_python, environment,
                incremental=request.incremental_assets,
            )
    else:
        _clone_tree(previous_bundle, bundle)  # type: ignore[arg-type]

    parent_desktop = layout.version(str(parent["id"])) / "desktop" if parent is not None else None
    if (
        parent_desktop is not None
        and changed is not None
        and not any(path.startswith("apps/desktop/") for path in changed)
        and parent_desktop.is_dir()
    ):
        _clone_tree(parent_desktop, staging / "desktop")
    else:
        _copy_desktop(worktree, request.commit, staging)
    shell_compat = _read_shell_compat(layout, worktree, request.commit, checked_out=checked_out)

    if new_base:
        verifier = staged_base / "bin" / "verify-product-runtime.py"
        _run([str(venv_python), "-I", "-B", str(verifier), str(staged_base), "--probe-only",
              "--openprogram-version", package_version, "--tui", str(bundle / "tui" / "index.cjs")],
             environment=environment, cwd=staging, timeout=BASE_TIMEOUT, what="verifying the base")
        if os.name == "nt":
            store.flush_files(staged_base)  # A base that is here is taken as whole from now on.
        filesystem.move_folder(staged_base, final_base)
        _repoint_venv(venv, staged_base, final_base)

    # A build without a parent is packed for other machines. One that has a base of
    # this id keeps that base, sidecar or not, so the version brings its own.
    _stage_tailnet(
        worktree, staging, final_base,
        (layout.version(str(parent["id"])), layout.base(str(parent["base"]))) if parent is not None else (),
        changed, environment, shared=parent is not None and _looks_in_base(site),
    )

    built_at = datetime.now(timezone.utc)
    version_id = paths.make_version_id(request.commit, built_at)
    final = layout.version(version_id)
    _settle_venv(venv, staging, final)
    # Bytecode records its source as ``openprogram/…``, so a module that did not
    # change compiles to the same file in every version. Importing puts the real
    # path in, which is what tracebacks show. A bytecode file is written under a
    # longer temporary name, which can pass Windows' MAX_PATH where the file does not.
    _compile_package(
        venv_python,
        site,
        parent_site=parent_site,
        base_id=base_id,
        changed=changed,
        new_base=new_base,
        environment=environment,
    )

    # Imported Git commits omit public trailers. Owner commits replayed on an
    # untried release inherit its boundary. Only a seed has the original Git history.
    notes = _manifest_notes(worktree, diff_parent, request.commit)
    if request.official:
        boundary = request.migration_boundary
    elif parent:
        boundary = parent.get("migration_boundary")
    else:
        boundary = published_migration(worktree, request.commit)
        if boundary:
            # A declaration at the seed tip is this same public boundary, not
            # a second, unconditional local migration on every adoption.
            notes["destructive_migration"] = None
    sealed = store.seal(layout, staging, {
        "id": version_id,
        "commit": request.commit,
        "base": base_id,
        "shell_compat": shell_compat,
        "built_by": request.built_by or f"openprogram {package_version}",
        "release": package_version,
        "built_at": built_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "components": list(components),
        "parent": request.parent,
        "number": int((parent or {}).get("number") or 0) + 1,
        **notes,
        **({"migration_boundary": boundary} if boundary else {}),
        **({"official": request.official} if request.official else {}),
    })
    differences = store.changed_files(sealed, base_id)
    if differences:
        raise BuildError(f"the sealed version does not match its seal: {differences[0]}")
    if parent is not None:
        # This computer will run it, so its base is made ready now, not by the
        # Worker after the switch. A build without a parent is packed for others.
        _ready_libraries(paths.venv_python(sealed / "venv"), environment)
    return BuildResult(version_id, base_id, new_base, rebuild, components, sealed)
