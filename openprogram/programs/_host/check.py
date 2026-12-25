"""``openprogram programs check``: validate, test and commit a Program.

A Python package is imported in a separate process, its
``PROGRAM_ENTRIES`` are checked against the entry contract, and its
``tests/`` run under pytest, inside the OS sandbox when one is available
(no network, no writes to the package). The Python packages the package
declares in ``pyproject.toml`` are installed first, with every other
Program's, into the Programs' shared layer (``dependencies``); the import
and the tests see that layer, and it becomes the one the worker serves only
when the check passes. When everything passes, the change
is committed to the package's own Git repository and the commit is recorded
in ``refs/openprogram/checked``. That ref is what makes it callable; a plain
``git commit`` is not loaded.

An application directory (``application.json``) is validated as the loader
would mount it: the manifest, the package tree and, for a Python backend,
an import of every declared operation in the application's environment.
A directory may be both; each part is checked.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

import openprogram

from openprogram.host._platform.language import explained
from openprogram.host._platform.process_ownership import run_with_deadline

_TEST_TIMEOUT = 600
# UTF-8 files and output, as in the worker that later runs the Program.
_PYTHON = (sys.executable, "-I", "-B", "-X", "utf8")
_SOURCE_ROOT = str(Path(openprogram.__file__).resolve().parent.parent)

_PROBE = r'''
import json, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
if sys.argv[4:5] and sys.argv[4]:
    sys.path.append(sys.argv[4])
from openprogram.runtime.agent.scopes.site import add_program_root
add_program_root(sys.argv[1])
report = {"entries": [], "problems": [], "problems_zh": []}
try:
    import importlib, os
    from pathlib import Path
    from openprogram.programs._host.packages import examine_working_copy
    examine_working_copy(Path(sys.argv[1]) / sys.argv[3])
    module = importlib.import_module(sys.argv[3])
    from openprogram.programs._host.packages import entry_findings
    found = entry_findings(module)
    report["problems"], report["problems_zh"] = [en for en, _ in found], [zh for _, zh in found]
    import inspect
    report["entries"] = [inspect.unwrap(entry).__name__ for entry in getattr(module, "PROGRAM_ENTRIES", []) or []
                         if callable(entry)]
except BaseException as exc:
    import traceback
    why = "".join(traceback.format_exception_only(type(exc), exc)).strip()
    report["problems"].append("Import failed: " + why)
    report["problems_zh"].append("导入失败：" + why)
    report["traceback"] = traceback.format_exc()[-4000:]
print("\n@@CHECK@@" + json.dumps(report))
'''

_RUNNER = r'''
import importlib, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
if sys.argv[5:6] and sys.argv[5]:
    sys.path.append(sys.argv[5])
from openprogram.runtime.agent.scopes.site import add_program_root
add_program_root(sys.argv[1])
# Register the entries as tools, as the worker does, so tests can call them
# through the tool registry.
from pathlib import Path
from openprogram.programs._host.packages import examine_working_copy, register_entries
_name = os.path.basename(sys.argv[3].rstrip(os.sep))
examine_working_copy(Path(sys.argv[3]))
register_entries(importlib.import_module(_name), owner=_name)
import pytest
raise SystemExit(pytest.main(["-q", "--tb=short", "-p", "no:cacheprovider",
                              "--rootdir", sys.argv[3], sys.argv[4]]))
'''


class CheckFailed(Exception):
    """A Program that did not pass; ``report`` has its ``problems``, and the same in Chinese as ``problems_zh``."""

    def __init__(self, message: str, report: dict, *, zh: str = ""):
        super().__init__(message)
        self.report = report
        self.zh = zh


def _failed(report: dict, *found: tuple[str, str]) -> CheckFailed:
    """The refusal for what is wrong, each in English and in Chinese."""
    report["problems"], report["problems_zh"] = [en for en, _ in found], [zh for _, zh in found]
    return CheckFailed("; ".join(report["problems"]), report, zh="；".join(report["problems_zh"]))


def _probe(directory: Path, packages: Path | None = None) -> dict:
    with tempfile.TemporaryDirectory(prefix="openprogram-program-probe-") as raw:
        script = Path(raw) / "probe.py"
        script.write_text(_PROBE, encoding="utf-8")
        completed = run_with_deadline(
            [*_PYTHON, str(script), str(directory.parent), _SOURCE_ROOT, directory.name,
             str(packages or "")],
            encoding="utf-8", errors="replace", timeout=300, cwd=raw,
        )
    marker = completed.stdout.rfind("@@CHECK@@")
    if marker < 0:
        why = (completed.stderr or completed.stdout)[-4000:]
        return {"entries": [], "problems": ["Import process failed:\n" + why], "problems_zh": ["导入进程失败：\n" + why]}
    return json.loads(completed.stdout[marker + len("@@CHECK@@"):])


def _test_files(directory: Path) -> list[Path]:
    tests = directory / "tests"
    if not tests.is_dir():
        return []
    return sorted(path for path in tests.rglob("test_*.py") if "__pycache__" not in path.parts)


def _run_tests(directory: Path, packages: Path | None = None) -> dict:
    from openprogram.host import sandbox
    from openprogram.state.sandbox import settings as sandbox_settings

    # A process a test left running can hold a file in the folder on Windows.
    with tempfile.TemporaryDirectory(prefix="openprogram-program-check-", ignore_cleanup_errors=True) as raw:
        instance = Path(raw)
        runner = instance / "run_tests.py"
        runner.write_text(_RUNNER, encoding="utf-8")
        (instance / "home").mkdir()
        (instance / "tmp").mkdir()
        argv = [
            *_PYTHON, str(runner),
            str(directory.parent), _SOURCE_ROOT, str(directory), str(directory / "tests"), str(packages or ""),
        ]
        shell = False
        env = dict(os.environ)
        sandboxed = sys.platform in {"darwin", "linux"} and not sandbox.unavailable_reason()
        if sandboxed:
            policy = sandbox.SandboxPolicy(
                deny_write=(*sandbox_settings.DEFAULT_DENY_WRITE, str(directory), str(directory / "**")),
                network=False,
            )
            argv, shell = sandbox.wrap_command(
                shlex.join(argv), str(instance), policy, private_tmp=True, allow_subprocesses=True,
                read_only_roots=(_SOURCE_ROOT, str(directory.parent), sys.prefix, sys.base_prefix,
                                 *([str(packages)] if packages else [])),
            )
            env = sandbox.child_env(policy)
        env.update({"HOME": str(instance / "home"), "TMPDIR": str(instance / "tmp"),
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
        if os.name == "nt":
            # The names under which Windows programs look up the same folders.
            env.update({"USERPROFILE": str(instance / "home"),
                        "APPDATA": str(instance / "home" / "AppData" / "Roaming"),
                        "LOCALAPPDATA": str(instance / "home" / "AppData" / "Local"),
                        "TEMP": str(instance / "tmp"), "TMP": str(instance / "tmp")})
        try:
            completed = run_with_deadline(argv, shell=shell, cwd=instance, env=env,
                                          encoding="utf-8", errors="replace", timeout=_TEST_TIMEOUT)
        except subprocess.TimeoutExpired:
            return {"ran": True, "passed": False, "sandboxed": sandboxed,
                    "output": f"Tests exceeded {_TEST_TIMEOUT} seconds.",
                    "output_zh": f"测试的时间超过 {_TEST_TIMEOUT} 秒。"}
    output = (completed.stdout + completed.stderr)[-8000:]
    return {"ran": True, "passed": completed.returncode == 0, "sandboxed": sandboxed, "output": output}


def _git(directory: Path, *args: str) -> subprocess.CompletedProcess:
    return run_with_deadline(["git", "-C", str(directory), *args],
                             encoding="utf-8", errors="replace", text=True, timeout=60)


def _commit(directory: Path, message: str) -> tuple[str, bool]:
    if not (directory / ".git").exists():
        _git(directory, "init", "-q")
    ignore = directory / ".gitignore"
    if not ignore.exists():
        ignore.write_text("__pycache__/\n.pytest_cache/\n*.pyc\n", encoding="utf-8")
    _git(directory, "add", "-A")
    staged = _git(directory, "diff", "--cached", "--quiet").returncode != 0
    has_head = _git(directory, "rev-parse", "--verify", "-q", "HEAD").returncode == 0
    committed = False
    if staged or not has_head:
        identity = []
        if not _git(directory, "config", "user.email").stdout.strip():
            identity = ["-c", "user.name=OpenProgram", "-c", "user.email=programs@openprogram.local"]
        result = run_with_deadline(["git", "-C", str(directory), *identity, "commit", "-q",
                                    "--allow-empty", "-m", message],
                                   encoding="utf-8", errors="replace", text=True, timeout=60)
        if result.returncode != 0:
            raise explained(RuntimeError("git commit failed: " + (result.stderr or result.stdout).strip()),
                            f"git commit 失败：{(result.stderr or result.stdout).strip()}")
        committed = True
    head = _git(directory, "rev-parse", "HEAD").stdout.strip()
    return head, committed


def _check_application(path: Path) -> dict:
    """Validate an application directory as the loader would mount it."""
    from openprogram.programs._host.ui import catalog

    definition = catalog.manifest(path)
    catalog.check_tree(path)
    if definition.get("backend"):
        catalog.check_backend(path, definition)
    operations = [name for name, spec in definition.get("operations", {}).items() if spec.get("agent")]
    return {"id": definition["id"], "title": definition["title"], "version": definition["version"],
            "digest": catalog.package_digest(path), "needs_trust": catalog.needs_trust(definition),
            "agent_operations": operations}


def check_program(directory: str | os.PathLike, *, message: str = "", commit: bool = True) -> dict:
    """Validate a Program directory; test and (on success) commit its package.

    The report names the ``kinds`` found (``package``, ``application``).
    A package is probed, tested, committed and recorded as checked; an
    application is validated. Raises :class:`CheckFailed` with the report on any problem.
    """
    from openprogram.state.program_directory import program_kinds
    from openprogram.programs._host.packages import GIT_MISSING, GIT_MISSING_ZH, git_available, name_problem, record_checked

    path = Path(directory).expanduser().resolve()
    kinds = program_kinds(path)
    report: dict = {"ok": False, "program": path.name, "path": str(path), "kinds": kinds}
    if not kinds:
        raise _failed(report, (f"{path} is neither a Python package (__init__.py) nor an application (application.json).",
                               f"{path} 既不是 Python 包（__init__.py），也不是应用（application.json）。"))
    if "application" in kinds:
        try:
            report["application"] = _check_application(path)
        except (OSError, ValueError) as exc:
            raise _failed(report, (f"application.json: {exc}", f"application.json：{getattr(exc, 'zh', '') or exc}")) from None
    if "package" not in kinds:
        report["ok"] = True
        return report
    problem = name_problem(path.name, path)
    if problem:
        raise _failed(report, problem)
    from openprogram.programs._host import dependencies
    try:
        requirements = dependencies.declared(path)
        dependencies.require_installable(requirements, "pyproject.toml")
        by_owner = dependencies.program_declarations(exclude=path.name)
        if requirements:
            by_owner[path.name] = requirements
        packages = dependencies.build(by_owner)
    except dependencies.DependencyError as exc:
        raise _failed(report, (str(exc), exc.zh or str(exc))) from None
    if requirements:
        report["python_packages"] = requirements
    probe = _probe(path, packages)
    report["entries"] = probe.get("entries", [])
    report["problems"] = probe.get("problems", [])
    if report["problems"]:
        if probe.get("traceback"):
            report["traceback"] = probe["traceback"]
        raise _failed(report, *zip(report["problems"], probe["problems_zh"]))
    if _test_files(path):
        report["tests"] = _run_tests(path, packages)
        if not report["tests"]["passed"]:
            raise CheckFailed("Tests failed.", report, zh="测试失败。")
    else:
        report["tests"] = {"ran": False, "passed": True, "output": "No tests in tests/."}
    if commit:
        if not git_available():
            raise _failed(report, (GIT_MISSING, GIT_MISSING_ZH))
        report["revision"], report["committed"] = _commit(path, message or "Update program")
        try:
            record_checked(path, report["revision"])
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            raise _failed(report, (f"Cannot record the checked commit: {exc}", f"无法记录通过检查的提交：{exc}")) from None
        dependencies.publish(packages)
    report["ok"] = True
    return report


__all__ = ["CheckFailed", "check_program"]
