"""Program packages: loading, entry registration and load state.

A Program package is a Python package whose ``PROGRAM_ENTRIES`` lists the
functions exposed as tools. An optional ``ENTRY_OPTIONS`` dict maps an
entry name to tool options (timeout, toolset, ..., ``run_in_worker`` for a
tool that must run in the worker process instead of a forked subprocess,
and ``resumable`` for an entry whose ``continuation.step`` results survive
a restart). ``register_entries`` registers the entries of the built-in
Programs (tools and applications), which the registry imports at their own
paths, and of the user's packages.

User packages live in ``~/.openprogram/programs/<name>/`` and import under
their own top-level name. Each is its own Git repository. ``openprogram
programs check`` validates the package, runs its tests, commits and records
the commit in ``refs/openprogram/checked``. That ref is the only thing the
loader reads: a plain ``git commit`` is not loaded, and a working copy with
uncommitted edits keeps serving the checked version, across a worker restart
too.

The loader imports from ``<state>/programs-cache/<name>/<commit>/``, extracted
by ``git archive``, so an edit in the working directory cannot reach a lazy
import. A new version replaces the old one after the calls running in the
worker have finished, up to 30 seconds; past that the next pass tries again.
When the new version fails to import, the previous one is imported back from
the cache and the status reads ``error`` with a note naming both versions.

The third-party packages the packages declare come from the Programs' shared
layer (``dependencies``), which each pass puts on ``sys.path`` before
importing; after a runtime update the pass starts installing it again.
"""
from __future__ import annotations

import functools
import hashlib
import importlib
import importlib.machinery
import importlib.util
import inspect
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from openprogram.host._platform.language import explained
from openprogram.host._platform.filesystem import (
    is_directory_link,
    make_staging_directory,
    move_folder,
    replace_file,
)
from openprogram.host._platform.process_ownership import run_with_deadline

logger = logging.getLogger(__name__)

_IGNORED_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}
_lock = threading.RLock()

CHECKED_REF = "refs/openprogram/checked"
CACHE_DIRECTORY = "programs-cache"
GIT_MISSING = "Git is not available"
GIT_MISSING_ZH = "Git 不可用"
CALL_WAIT_SECONDS = 30.0
_CACHE_KEEP = 3
_GOOD_FILE = "good"
_MIGRATED_MARKER = ".checked-refs-migrated"
_COMMIT = re.compile(r"[0-9a-f]{40,64}")


@dataclass
class PackageStatus:
    """What the Programs page shows for one user package."""

    name: str
    path: str
    state: str = "pending"          # loaded | error | pending
    error: str = ""
    entries: list[str] = field(default_factory=list)
    revision: str = ""
    note: str = ""
    #: ``error`` and ``note`` in Chinese.
    error_zh: str = ""
    note_zh: str = ""

    def says(self, *, error: tuple[str, str] | None = None, note: tuple[str, str] | None = None) -> None:
        """Set ``error`` and ``note`` from what is said in English and in Chinese; ``None`` leaves one as it is."""
        if error is not None:
            self.error, self.error_zh = error
        if note is not None:
            self.note, self.note_zh = note

    def to_dict(self) -> dict:
        return {
            "name": self.name, "path": self.path, "state": self.state,
            "error": self.error, "error_zh": self.error_zh, "entries": list(self.entries),
            "revision": self.revision, "note": self.note, "note_zh": self.note_zh,
        }


#: Nothing to say, in English and in Chinese.
_NOTHING = ("", "")
_status: dict[str, PackageStatus] = {}
_fingerprints: dict[str, tuple] = {}
# A checked commit that failed to import: not tried again while the version
# before it is serving, or every edit would dispose the working version.
_failed: dict[str, str] = {}
# Bumped when a replace is put off, so the watcher's next look sees a change.
_retries = 0
_calls: dict[str, int] = {}
_calls_changed = threading.Condition()


def _reset_calls() -> None:
    """A forked tool process starts with no calls and an unheld lock."""
    global _calls_changed
    _calls_changed = threading.Condition()
    _calls.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_calls)


def programs_root() -> Path:
    """``~/.openprogram/programs``, the user's program source directories."""
    from openprogram.runtime.agent.scopes.site import user_program_root
    return Path(user_program_root())


# ---------------------------------------------------------------------------
# Entry registration (built-in Programs and user packages)
# ---------------------------------------------------------------------------


@contextmanager
def _running_call(owner: str):
    """Count a call of ``owner`` in this process while it runs."""
    with _calls_changed:
        _calls[owner] = _calls.get(owner, 0) + 1
    try:
        yield
    finally:
        with _calls_changed:
            remaining = _calls.get(owner, 1) - 1
            if remaining > 0:
                _calls[owner] = remaining
            else:
                _calls.pop(owner, None)
                _calls_changed.notify_all()


def _wait_for_calls(owner: str, timeout: float | None = None) -> bool:
    """Whether the calls of ``owner`` finished within ``timeout`` seconds."""
    with _calls_changed:
        return _calls_changed.wait_for(lambda: not _calls.get(owner),
                                       CALL_WAIT_SECONDS if timeout is None else timeout)


def _bound_entry(entry, fn, owner: str = ""):
    """Call ``entry`` (decorators included) with ``fn`` bound as the running entry."""
    from openprogram.runtime.agent.scopes.site import bind_entry
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def bound(*args, **kwargs):
            with _running_call(owner), bind_entry(fn):
                return await entry(*args, **kwargs)
    else:
        @functools.wraps(fn)
        def bound(*args, **kwargs):
            with _running_call(owner), bind_entry(fn):
                return entry(*args, **kwargs)
    return bound


def _revision(owner: str, fn) -> str:
    """The code identity a resumable entry is admitted and resumed under.

    A user package is its loaded Git commit. A built-in Program is the
    content of its package's Python files.
    """
    status = _status.get(owner)
    if status is not None and status.revision:
        return f"{owner}@{status.revision}"
    module = sys.modules.get(fn.__module__)
    package = Path(getattr(module, "__file__", "") or ".").resolve().parent
    digest = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" not in path.parts and "tests" not in path.relative_to(package).parts:
            digest.update(str(path.relative_to(package)).encode() + b"\0" + path.read_bytes())
    return f"{owner}#{digest.hexdigest()}"


def entry_problems(module) -> list[str]:
    """Contract problems in a Program module's ``PROGRAM_ENTRIES``."""
    return [en for en, _zh in entry_findings(module)]


def entry_findings(module) -> list[tuple[str, str]]:
    """:func:`entry_problems`, each in English and in Chinese."""
    entries = getattr(module, "PROGRAM_ENTRIES", None)
    if not isinstance(entries, (list, tuple)) or not entries:
        return [("PROGRAM_ENTRIES must be a non-empty list of functions.", "PROGRAM_ENTRIES 必须是非空的函数列表。")]
    problems = []
    options = getattr(module, "ENTRY_OPTIONS", {}) or {}
    if not isinstance(options, dict):
        problems.append(("ENTRY_OPTIONS must be a dict keyed by entry name.", "ENTRY_OPTIONS 必须是以条目名称为键的字典。"))
    for entry in entries:
        fn = inspect.unwrap(entry)
        if not inspect.isfunction(fn):
            problems.append((f"{entry!r} in PROGRAM_ENTRIES is not a function.", f"PROGRAM_ENTRIES 中的 {entry!r} 不是函数。"))
            continue
        if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
            problems.append((f"{fn.__name__}: entries cannot be generators.", f"{fn.__name__}：条目不能是生成器。"))
        if not (inspect.getdoc(fn) or "").strip():
            problems.append((f"{fn.__name__}: an entry needs a docstring; it is the tool description.",
                             f"{fn.__name__}：条目需要文档字符串，它是工具的说明。"))
        entry_options = options.get(fn.__name__, {}) if isinstance(options, dict) else {}
        if entry_options.get("resumable"):
            if inspect.iscoroutinefunction(fn):
                problems.append((f"{fn.__name__}: a resumable entry must be synchronous.", f"{fn.__name__}：可恢复的条目必须是同步函数。"))
            if entry_options.get("run_in_worker"):
                problems.append((f"{fn.__name__}: a resumable entry cannot run in the worker.",
                                 f"{fn.__name__}：可恢复的条目不能在 Worker 中运行。"))
        for parameter in inspect.signature(fn).parameters.values():
            if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
                problems.append((f"{fn.__name__}: *{parameter.name} cannot be a tool parameter.",
                                 f"{fn.__name__}：*{parameter.name} 不能作为工具参数。"))
            elif parameter.annotation is inspect.Parameter.empty and parameter.name not in ("runtime",):
                problems.append((f"{fn.__name__}: parameter {parameter.name!r} needs a type annotation.",
                                 f"{fn.__name__}：参数 {parameter.name!r} 需要类型注解。"))
    return problems


def register_entries(module, *, owner: str = "") -> list[str]:
    """Register ``PROGRAM_ENTRIES`` as tools. Returns the tool names."""
    from openprogram.runtime.agent.methods import register_agent_method, wrap_agent_method
    problems = entry_findings(module)
    if problems:
        raise explained(ImportError("; ".join(en for en, _zh in problems)), "；".join(zh for _en, zh in problems))
    options_by_name = dict(getattr(module, "ENTRY_OPTIONS", {}) or {})
    from openprogram.programs._host.runtime import get
    taken = []
    for entry in module.PROGRAM_ENTRIES:
        fn = inspect.unwrap(entry)
        name = options_by_name.get(fn.__name__, {}).get("name") or fn.__name__
        existing = get(name)
        if existing is not None and getattr(existing, "_package_owner", None) != owner:
            taken.append(name)
    if taken:
        raise explained(ImportError("Tool names already in use: " + ", ".join(taken)), f"工具名称已被使用：{'、'.join(taken)}")
    registered = []
    replacements = {}
    for entry in module.PROGRAM_ENTRIES:
        if getattr(entry, "_package_entry", False):
            tool = entry._agent_tool
            if get(tool.name) is not tool:
                # Registered before and disposed since (a disabled built-in
                # application enabled again): the same tool comes back.
                from openprogram.programs._host.runtime import Tier, register, tool_tier
                register(tool, toolsets=list(getattr(entry, "toolset", ()) or ()),
                         unsafe_in=list(getattr(entry, "unsafe_in", ()) or ()),
                         expose=tool_tier(tool) is not Tier.HIDDEN)
            registered.append(tool.name)
            continue
        fn = inspect.unwrap(entry)
        options = {"tool": True, "name": fn.__name__, **options_by_name.get(fn.__name__, {})}
        # Runs in the worker process instead of a forked subprocess, for
        # tools that use worker-owned registries.
        run_in_worker = bool(options.pop("run_in_worker", False))
        bound = _bound_entry(entry, fn, owner)
        if options.get("resumable"):
            bound._package_revision = functools.partial(_revision, owner, fn)
        wrapper = wrap_agent_method(bound, options)
        tool = register_agent_method(wrapper, options)
        wrapper._package_entry = True
        wrapper._package_owner = owner
        if tool is not None:
            tool._python_callable = wrapper
            tool._package_owner = owner
            if run_in_worker:
                tool._run_in_worker = True
            wrapper._agent_tool = tool
            registered.append(tool.name)
        replacements[id(entry)] = wrapper
        defining = sys.modules.get(fn.__module__)
        if defining is not None and getattr(defining, fn.__name__, None) in (entry, fn):
            setattr(defining, fn.__name__, wrapper)
    for name, value in list(vars(module).items()):
        if id(value) in replacements:
            setattr(module, name, replacements[id(value)])
    module.PROGRAM_ENTRIES = [replacements.get(id(entry), entry) for entry in module.PROGRAM_ENTRIES]
    return registered


# ---------------------------------------------------------------------------
# User packages
# ---------------------------------------------------------------------------


class _PackageFinder:
    """Resolve top-level names of loadable user packages."""

    def __init__(self):
        self.packages: dict[str, Path] = {}

    def find_spec(self, fullname, path=None, target=None):
        if path is not None or "." in fullname:
            return None
        directory = self.packages.get(fullname)
        if directory is None:
            return None
        return importlib.util.spec_from_file_location(
            fullname, directory / "__init__.py",
            submodule_search_locations=[str(directory)],
        )


_finder = _PackageFinder()
# The package ``openprogram programs check`` is examining in this process,
# by name. It imports from its working copy: a load pass leaves it alone, so
# its checked version (which may be the broken one being repaired) is never
# imported in its place.
_under_check: dict[str, Path] = {}


def examine_working_copy(directory: Path) -> None:
    """Import ``directory``'s package from the working copy in this process."""
    with _lock:
        _under_check[directory.name] = directory
        _finder.packages[directory.name] = directory
        _install_finder()


def _install_finder() -> None:
    if _finder not in sys.meta_path:
        sys.meta_path.insert(0, _finder)


def _candidates(root: Path) -> dict[str, Path]:
    """The program directories under ``root`` that are Python packages.

    A working copy that lost its ``__init__.py`` still counts while it has a
    checked version: that is an uncommitted edit like any other.
    """
    from openprogram.state.program_directory import program_dirs
    found = {name: path for name, path in program_dirs(root).items()
             if (path / "__init__.py").is_file()}
    if root.is_dir():
        for child in root.iterdir():
            if (child.name not in found and not child.name.startswith((".", "_"))
                    and child.is_dir() and not is_directory_link(child) and _checked_commit(child)):
                found[child.name] = child
    return dict(sorted(found.items()))


def _cache_root(root: Path) -> Path:
    """``<state>/programs-cache``, beside the ``programs`` directory ``root``."""
    return root.parent / CACHE_DIRECTORY


def working_copy_path(source: Path) -> Path:
    """Where a resolved file of a loaded version lives in the working copy.

    A file that is not in the version cache comes back unchanged.
    """
    root = programs_root()
    try:
        name, _commit, *rest = source.relative_to(_cache_root(root).resolve()).parts
    except ValueError:
        return source
    return root.resolve().joinpath(name, *rest)


def name_problem(name: str, directory: Path | None = None) -> tuple[str, str] | None:
    """Why ``name`` cannot be a Program package name, in English and in Chinese, or ``None``."""
    if not name.isidentifier() or name.startswith("_"):
        return f"{name!r} is not a valid Python package name.", f"{name!r} 不是有效的 Python 包名称。"
    if name in sys.builtin_module_names or name in getattr(sys, "stdlib_module_names", ()):
        return f"{name!r} is a Python standard library module.", f"{name!r} 是 Python 标准库的模块。"
    base = directory.parent if directory is not None else programs_root()
    root = os.path.realpath(base)
    # A loaded user package comes from its checked copy in the cache.
    mine = (root + os.sep, os.path.realpath(_cache_root(base)) + os.sep)
    loaded = sys.modules.get(name)
    origin = getattr(loaded, "__file__", None) if loaded is not None else None
    if origin and not os.path.realpath(origin).startswith(mine):
        return f"{name!r} is already an imported module ({origin}).", f"{name!r} 是已经导入的模块（{origin}）。"
    try:
        spec = importlib.machinery.PathFinder.find_spec(name)
    except (ImportError, ValueError):
        spec = None
    origin = getattr(spec, "origin", None) or (list(spec.submodule_search_locations or [""])[0] if spec else "")
    if spec is not None and origin and not os.path.realpath(origin).startswith(root + os.sep):
        return f"{name!r} is already an importable module ({origin}).", f"{name!r} 是已经可以导入的模块（{origin}）。"
    return None


def fingerprint(directory: Path) -> tuple:
    """A cheap signature of a package's files and Git state."""
    rows = []
    # Plain strings, not path objects: the Programs watcher takes this of
    # every package every two seconds.
    top = os.fspath(directory)
    cut = len(top.rstrip(os.sep)) + 1
    for base, names, files in os.walk(top):
        names[:] = sorted(n for n in names if n not in _IGNORED_DIRS and not n.startswith("."))
        for file in sorted(files):
            if file.endswith((".pyc", ".pyo")):
                continue
            path = os.path.join(base, file)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            rows.append((path[cut:], stat.st_mtime_ns, stat.st_size))
            if len(rows) > 2000:
                break
    git = directory / ".git"
    for name in ("HEAD", "index"):
        try:
            rows.append((f".git/{name}", (git / name).stat().st_mtime_ns, 0))
        except OSError:
            pass
    # A commit made within the file clock's granularity leaves every mtime
    # as it was; the commit the checkout points at tells it apart.
    rows.append((".git/commit", _git_head_commit(git), 0))
    rows.append((".git/checked", _read_ref(git, CHECKED_REF), 0))
    return tuple(rows)


def _git_head_commit(git: Path) -> str:
    """The commit ``HEAD`` names, from the files alone; ``""`` without one."""
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not head.startswith("ref: "):
        return head
    return _read_ref(git, head[len("ref: "):].strip())


def _read_ref(git: Path, ref: str) -> str:
    """The commit a ref names, from the files alone; ``""`` without one."""
    try:
        return (git / ref).read_text(encoding="utf-8").strip()
    except OSError:
        pass
    try:
        for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
            if line.endswith(" " + ref):
                return line.split(" ", 1)[0]
    except OSError:
        pass
    return ""


def _checked_commit(directory: Path) -> str:
    """The commit ``openprogram programs check`` passed; ``""`` without one."""
    commit = _read_ref(directory / ".git", CHECKED_REF)
    return commit if _COMMIT.fullmatch(commit) else ""


_git_found = False


def git_available() -> bool:
    """Whether ``git`` runs. A yes is kept for the process: it was asked once
    per package on every load, a subprocess each time; a no is asked again,
    since Git may be installed while the Worker runs."""
    global _git_found
    if _git_found:
        return True
    try:
        _git_found = run_with_deadline(["git", "--version"], timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    return _git_found


def record_checked(directory: Path, commit: str) -> None:
    """Record ``commit`` as the version of the package that may load."""
    completed = run_with_deadline(["git", "-C", str(directory), "update-ref", CHECKED_REF, commit],
                                  encoding="utf-8", errors="replace", text=True, timeout=60)
    if completed.returncode != 0:
        raise RuntimeError("git update-ref failed: " + (completed.stderr or completed.stdout).strip())


def git_state(directory: Path) -> tuple[str, bool]:
    """``(HEAD commit, has uncommitted changes)``; ``("", True)`` without a commit."""
    if not (directory / ".git").exists():
        return "", True
    try:
        # The files name the commit in an ordinary checkout; Git is asked
        # only where they do not (a linked worktree, an unborn branch).
        head = _git_head_commit(directory / ".git")
        if not _COMMIT.fullmatch(head):
            head = run_with_deadline(["git", "-C", str(directory), "rev-parse", "--verify", "-q", "HEAD"],
                                     encoding="utf-8", errors="replace", text=True, timeout=10).stdout.strip()
        status = run_with_deadline(["git", "-C", str(directory), "status", "--porcelain", "--untracked-files=all"],
                                   encoding="utf-8", errors="replace", text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return "", True
    # Importing the package rewrites __pycache__ in it; a package committed
    # without a .gitignore must not turn dirty just because it was loaded.
    changes = [line for line in status.splitlines() if line.strip() and not _generated(line)]
    return head, bool(changes)


def _generated(line: str) -> bool:
    """A ``git status --porcelain`` line for a cache file."""
    path = line[3:].split(" -> ")[-1].strip('"')
    return path.endswith((".pyc", ".pyo")) or bool(_IGNORED_DIRS.intersection(path.split("/")[:-1]))


def _evict(name: str) -> None:
    for module_name in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        del sys.modules[module_name]
    importlib.invalidate_caches()


def _unregister(name: str) -> None:
    """Dispose the package's context: its tools leave the registry."""
    from openprogram.programs._host.registry import dispose_program
    dispose_program(name)


def _error_text(exc: BaseException) -> tuple[str, str]:
    """What stopped the import and where, in English and in Chinese."""
    frames = traceback.extract_tb(exc.__traceback__)
    roots = (str(programs_root()), str(_cache_root(programs_root())))
    where = next((f"{frame.filename}:{frame.lineno}" for frame in reversed(frames)
                  if frame.filename.startswith(roots)), "")
    message = f"{type(exc).__name__}: {exc}"
    message_zh = f"{type(exc).__name__}: {getattr(exc, 'zh', '') or exc}"
    return (f"{message} ({where})", f"{message_zh}（{where}）") if where else (message, message_zh)


def _materialize(directory: Path, cache: Path, commit: str) -> Path:
    """The extracted copy of ``commit``, made once with ``git archive``."""
    target = cache / commit
    if (target / "__init__.py").is_file():
        return target
    cache.mkdir(parents=True, exist_ok=True)
    scratch = make_staging_directory(cache, f".{commit[:12]}-")
    try:
        archive = run_with_deadline(["git", "-C", str(directory), "archive", "--format=tar", commit],
                                    timeout=120)
        if archive.returncode != 0:
            why = archive.stderr.decode(errors="replace").strip()
            raise explained(RuntimeError("git archive failed: " + why), f"git archive 失败：{why}")
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(scratch, filter="data")
        if not (scratch / "__init__.py").is_file():
            raise explained(RuntimeError(f"Commit {commit[:7]} has no __init__.py."), f"提交 {commit[:7]} 中没有 __init__.py。")
        try:
            move_folder(scratch, target)
        except OSError:
            # Another process extracted the same commit first.
            if not (target / "__init__.py").is_file():
                raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return target


def _last_good(cache: Path) -> str:
    """The commit that last imported cleanly, while its copy still exists."""
    try:
        commit = (cache / _GOOD_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return commit if _COMMIT.fullmatch(commit) and (cache / commit / "__init__.py").is_file() else ""


def _remember_good(cache: Path, commit: str) -> None:
    if _last_good(cache) == commit:
        return  # every process that loads Programs comes here, and nothing is new
    scratch = cache / f".{_GOOD_FILE}-{os.getpid()}-{threading.get_ident()}"
    scratch.write_text(commit, encoding="utf-8")
    replace_file(scratch, cache / _GOOD_FILE)


def _prune(cache: Path, keep: set[str]) -> None:
    """Drop old copies; a process that still imports from one is long replaced."""
    versions = [path for path in cache.iterdir() if path.is_dir() and _COMMIT.fullmatch(path.name)]
    versions.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
    for path in versions[_CACHE_KEEP:]:
        if path.name not in keep:
            shutil.rmtree(path, ignore_errors=True)


def _working_copy_note(directory: Path, checked: str, head: str, dirty: bool) -> tuple[str, str]:
    if dirty:
        return "Uncommitted changes. The last checked version is still loaded.", "有未提交的更改；加载的仍是上次通过检查的版本。"
    if head != checked:
        return (f"Commit {head[:7]} is not checked. Run `openprogram programs check {directory}` to load it.",
                f"提交 {head[:7]} 未经检查。运行 `openprogram programs check {directory}` 以加载它。")
    return _NOTHING


def _kept_version(old: str, new: str) -> tuple[str, str]:
    return f"Kept version {old[:7]}; version {new[:7]} failed.", f"保留版本 {old[:7]}；版本 {new[:7]} 加载失败。"


def _import_version(name: str, version: Path) -> list[str]:
    """Replace whatever ``name`` serves with the copy at ``version``."""
    from openprogram.programs._host.registry import program_context
    _unregister(name)
    _evict(name)
    _finder.packages[name] = version
    try:
        module = importlib.import_module(name)
        return program_context(name, name, str(version)).tools_from(module)
    except BaseException:
        _unregister(name)
        _evict(name)
        raise


def _replace(name: str, directory: Path, status: PackageStatus, new: str, note: tuple[str, str],
             loaded: bool) -> None:
    """Serve ``new``, or keep the version before it when ``new`` fails."""
    global _retries
    cache = _cache_root(directory.parent) / name
    old = status.revision if loaded else _last_good(cache)
    if old == new:
        old = ""
    reason = None  # why ``new`` fails, in English and in Chinese
    target = None
    try:
        target = _materialize(directory, cache, new)
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        reason = f"{type(exc).__name__}: {exc}", f"{type(exc).__name__}: {getattr(exc, 'zh', '') or exc}"
    if loaded and not reason and not _wait_for_calls(name):
        _fingerprints.pop(name, None)
        _retries += 1
        status.says(note=(f"Version {new[:7]} is waiting for running calls to finish.", f"版本 {new[:7]} 正在等待运行中的调用结束。"))
        logger.info("Program package %s: waiting for running calls before loading %s", name, new[:7])
        return
    tools: list[str] = []
    if target is not None:
        try:
            tools = _import_version(name, target)
        except BaseException as exc:  # a broken package must not stop the others
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            reason = _error_text(exc)
    if not reason:
        status.state, status.revision = "loaded", new
        status.says(error=_NOTHING, note=note)
        status.entries = list(tools)
        _failed.pop(name, None)
        _remember_good(cache, new)
        _prune(cache, {new, old})
        return
    logger.warning("Cannot load Program package %s at %s: %s", name, new[:7], reason[0])
    _failed[name] = new
    if old and target is None and loaded:
        # Nothing was disposed: the old version is still in place.
        status.state = "error"
        status.says(error=reason, note=_kept_version(old, new))
        return
    if old:
        try:
            tools = _import_version(name, cache / old)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            logger.warning("Cannot load Program package %s back at %s: %s", name, old[:7], _error_text(exc)[0])
        else:
            status.state, status.revision = "error", old
            status.says(error=reason, note=_kept_version(old, new))
            status.entries = list(tools)
            return
    status.state, status.revision, status.entries = "error", "", []
    status.says(error=reason, note=_NOTHING)


#: States asked for ahead by the load pass in progress, by directory.
_asked_states: dict[Path, tuple[str, bool]] = {}


def _load_one(name: str, directory: Path) -> None:
    status = _status.setdefault(name, PackageStatus(name, str(directory)))
    status.path = str(directory)
    problem = name_problem(name, directory)
    if problem:
        _unregister(name)
        status.state, status.revision, status.entries = "error", "", []
        status.says(error=problem, note=_NOTHING)
        return
    from openprogram.programs._host.registry import program_tools
    loaded = bool(program_tools(name))
    if not git_available():
        if loaded:
            status.says(note=(GIT_MISSING, GIT_MISSING_ZH))
        else:
            status.state, status.entries = "error", []
            status.says(error=(GIT_MISSING, GIT_MISSING_ZH), note=_NOTHING)
        return
    checked = _checked_commit(directory)
    if not checked:
        note = (f"Run `openprogram programs check {directory}` to make it callable.",
                f"运行 `openprogram programs check {directory}` 后即可调用。")
        if loaded:
            status.says(note=note)
        else:
            status.state = "pending"
            status.says(error=_NOTHING, note=note)
        return
    if loaded and _failed.get(name) == checked:
        return
    head, dirty = _asked_states.pop(directory, None) or git_state(directory)
    note = _working_copy_note(directory, checked, head, dirty)
    if loaded and status.revision == checked and status.state == "loaded":
        status.says(note=note)
        return
    _replace(name, directory, status, checked, note, loaded)


def _migrate_checked_refs(root: Path, found: dict[str, Path]) -> None:
    """Once per directory: a clean package with a commit counts as checked.

    The packages the loader served before it read the checked ref keep
    loading; a commit made after this needs the check like any other.
    """
    marker = root / _MIGRATED_MARKER
    if marker.exists() or not root.is_dir() or not git_available():
        return
    for directory in found.values():
        if _checked_commit(directory):
            continue
        head, dirty = git_state(directory)
        if head and not dirty:
            try:
                record_checked(directory, head)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                logger.warning("Cannot mark %s as checked: %s", directory, exc)
    marker.write_text("", encoding="utf-8")


def _point_finder(name: str, directory: Path) -> None:
    """Let packages import ``name`` by its serving or last good version."""
    from openprogram.programs._host.registry import program_tools
    cache = _cache_root(directory.parent) / name
    status = _status.get(name)
    version = status.revision if status is not None and status.revision and program_tools(name) else ""
    version = version or _last_good(cache) or _checked_commit(directory)
    if not version:
        _finder.packages.pop(name, None)
        return
    try:
        _finder.packages[name] = _materialize(directory, cache, version)
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        _finder.packages.pop(name, None)
        logger.warning("Cannot extract Program package %s at %s: %s", name, version[:7], exc)


def load_user_packages(root: Path | None = None) -> dict[str, PackageStatus]:
    """Load, reload or drop the user's packages to match the directory."""
    from openprogram.runtime.agent.scopes.site import add_program_root
    from openprogram.programs._host import dependencies
    root = root or programs_root()
    with _lock:
        add_program_root(root)
        add_program_root(_cache_root(root))
        _install_finder()
        dependencies.activate()
        dependencies.rebuild_if_outdated(_dependencies_installed)
        found = {name: path for name, path in _candidates(root).items() if name not in _under_check}
        _migrate_checked_refs(root, found)
        for name in list(_status):
            if name not in found and name not in _under_check:
                _unregister(name)
                _evict(name)
                _finder.packages.pop(name, None)
                _status.pop(name, None)
                _fingerprints.pop(name, None)
                _failed.pop(name, None)
                shutil.rmtree(_cache_root(root) / name, ignore_errors=True)
        for name, directory in found.items():
            if not name_problem(name, directory):
                _point_finder(name, directory)
        changed = []
        for name, directory in found.items():
            current = fingerprint(directory)
            if _fingerprints.get(name) == current and name in _status:
                continue
            _fingerprints[name] = current
            changed.append((name, directory))
        # Each package's state is one ``git status``, a process of its own:
        # asked side by side, five take what one takes when a Worker starts.
        if len(changed) > 1 and git_available():
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(8, len(changed)),
                                    thread_name_prefix="package-git-state") as pool:
                states = dict(zip((d for _, d in changed), pool.map(git_state, (d for _, d in changed))))
            _asked_states.update(states)
        try:
            for name, directory in changed:
                _load_one(name, directory)
        finally:
            _asked_states.clear()
        waiting = dependencies.waiting()
        if waiting:
            note = ("Python packages " + ", ".join(waiting) + " load when OpenProgram next starts.",
                    f"Python 包 {'、'.join(waiting)} 在 OpenProgram 下次启动时加载。")
            for status in _status.values():
                if status.state == "error" and not status.note:
                    status.says(note=note)
        return dict(_status)


def _dependencies_installed() -> None:
    """The shared layer was installed again: every package is looked at anew,
    those that failed without it included."""
    global _retries
    with _lock:
        _fingerprints.clear()
        _failed.clear()
        _retries += 1


def package_statuses() -> list[dict]:
    # Without ``_lock``: a load pass holds it while running calls finish.
    return [status.to_dict() for status in sorted(list(_status.values()), key=lambda s: s.name)]


def root_fingerprint() -> tuple:
    root = programs_root()
    rows = [(name, fingerprint(directory)) for name, directory in _candidates(root).items()]
    return (*rows, ("", _retries))


__all__ = [
    "CHECKED_REF", "PackageStatus", "entry_problems", "fingerprint", "git_available", "git_state",
    "load_user_packages", "name_problem", "package_statuses", "programs_root",
    "record_checked", "register_entries", "root_fingerprint", "working_copy_path",
]
