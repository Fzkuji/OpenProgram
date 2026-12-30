"""``openprogram programs`` and the provider-config wizard.

``openprogram programs`` is the one command group for Programs: the
built-in tools and applications, and the user's Programs in
``~/.openprogram/programs/``. Its verbs are ``list``, ``run``, ``status``,
``cancel``, ``check``, ``install``, ``uninstall``, ``enable`` and
``disable``.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from openprogram.host._platform.filesystem import remove_tree, replace_file
from openprogram.host._platform.language import read, said, tr
from openprogram.interfaces.cli.commands.capabilities._words import word
from openprogram.interfaces.cli.terminal import fit


def _get_runtime(provider=None, model=None):
    """Get a Runtime via auto-detection or explicit provider/model override."""
    from openprogram.runtime.agent.runtime.factory import create_runtime
    return create_runtime(provider=provider, model=model)


def _cmd_configure(provider: str | None):
    """Interactive provider-setup. Drives openprogram.models.providers.settings.configuration."""
    from openprogram.models.providers.settings import configuration

    catalog = configuration.list_providers()
    if not catalog:
        print(tr("No provider configuration is currently registered.", "目前没有可以配置的服务商。"))
        return

    if provider is None:
        print(tr("Available providers to configure:\n", "可以配置的服务商：\n"))
        for i, p in enumerate(catalog, 1):
            print(f"  {i}. {p['id']:15s}  {p['label']}")
            if p.get("description"):
                print(f"     {p['description']}")
        print()
        choice = input(tr(f"Pick one [1-{len(catalog)}] (default 1): ", f"请选择 [1-{len(catalog)}]（默认 1）：")).strip() or "1"
        try:
            provider = catalog[int(choice) - 1]["id"]
        except (ValueError, IndexError):
            print(tr(f"Invalid choice: {choice}", f"选择无效：{choice}"))
            return

    entry = configuration.get_provider(provider)
    if entry is None:
        print(tr(f"Unknown provider: {provider}", f"没有服务商 {provider}"))
        print(tr(f"Available: {', '.join(p['id'] for p in catalog)}", f"可用：{'、'.join(p['id'] for p in catalog)}"))
        return

    print(tr(f"\nConfiguring: {entry['label']}", f"\n正在配置：{entry['label']}"))
    if entry.get("description"):
        print(f"  {entry['description']}")
    print()

    ctx: dict = {}
    for step in entry["steps"]:
        while True:
            result = configuration.run_step(provider, step["id"], ctx)
            status = result["status"]
            if status == "ok":
                print(tr(f"  [ok] {step['label']}: {result['message']}", f"  [ok] {step['label']}：{result['message']}"))
                break
            elif status == "needs_input":
                print(f"  [?]  {result['message']}")
                options = result.get("options") or []
                default = result.get("default")
                if options:
                    for i, opt in enumerate(options, 1):
                        marker = tr(" (default)", "（默认）") if opt["value"] == default else ""
                        print(f"       {i}. {opt['value']:18s} {opt.get('desc', '')}{marker}")
                    pick = input(tr(f"       Pick [1-{len(options)}]: ", f"       请选择 [1-{len(options)}]：")).strip()
                    if not pick and default is not None:
                        value = default
                    else:
                        try:
                            value = options[int(pick) - 1]["value"]
                        except (ValueError, IndexError):
                            print(tr(f"       Invalid choice: {pick}", f"       选择无效：{pick}"))
                            continue
                else:
                    value = input("       > ").strip()
                    if not value and default is not None:
                        value = default
                ctx[result["input_key"]] = value
                continue
            else:  # error
                print(tr(f"  [x]  {step['label']}: {result['message']}", f"  [x]  {step['label']}：{result['message']}"))
                fix = result.get("fix")
                if fix:
                    print(tr(f"       Fix with: {fix}", f"       修复方法：{fix}"))
                    retry = input(tr("       Retry this step after running the fix? [Y/n]: ",
                                     "       修复后重试这一步？[Y/n]：")).strip().lower()
                    if retry in ("", "y", "yes"):
                        continue
                print(tr("Aborted.", "已中止。"))
                return

    print(tr("\nAll steps complete. You can now run agentic commands without specifying --provider.",
             "\n所有步骤已完成。现在运行 Agent 命令无需指定 --provider。"))


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

def _source_dir(tool) -> str:
    import inspect as _inspect
    fn = getattr(tool, "_python_callable", None) or getattr(tool, "_fn", None) or tool
    try:
        source = _inspect.getsourcefile(_inspect.unwrap(fn))
    except (TypeError, OSError):
        source = None
    return os.path.dirname(source) if source else ""


def program_rows() -> list[dict]:
    """Every Program this installation knows, one row each.

    Built-in tools, built-in applications, the user's packages and
    applications, and installed harnesses. Each row has ``name``, ``kind``
    (``tool``, ``application``, ``package``, ``harness``), ``owner``,
    ``state``, ``directory``, ``enabled``, ``entries``, ``tiers`` (entry →
    exposure tier) and ``note``. Applications other than the built-in ones
    load in the worker; here their state is read from the catalog and their
    source, and their entries show the tier they load with (``deferred``).
    """
    import openprogram.programs

    openprogram.programs.ensure_programs_loaded()
    from openprogram.state.program_directory import program_dirs, programs_root
    from openprogram.programs._host.ui import catalog
    from openprogram.programs._host.packages import package_statuses
    from openprogram.programs._host.registry import (
        _contexts, _iter_external_harness_dirs, builtin_application_names, program_tools,
    )
    from openprogram.programs._host.runtime import Tier, all_tools, get, tool_tier

    def tier(entry: str) -> str:
        tool = get(entry)
        # Not loaded in this process: an installed application's entries,
        # which load deferred in the worker.
        return (tool_tier(tool) if tool is not None else Tier.DEFERRED).value

    def row(name, kind, owner, state, directory="", enabled=True, entries=(), note=""):
        return {"name": name, "kind": kind, "owner": owner, "state": state,
                "directory": str(directory), "enabled": enabled,
                "entries": sorted(entries), "tiers": {e: tier(e) for e in sorted(entries)},
                "note": note}

    rows: list[dict] = []
    owned = {tool for ctx in list(_contexts.values()) for tool in ctx.contributions.get("tools", ())}
    for tool in sorted(all_tools(), key=lambda t: t.name):
        if tool.name.startswith("_") or tool.name in owned:
            continue
        rows.append(row(tool.name, "tool", "tool", "loaded", _source_dir(tool), entries=[tool.name]))
    for owner, ctx in sorted(_contexts.items()):
        if owner.startswith("tool:"):
            rows.append(row(owner[5:], "tool", owner, "loaded", ctx.root, entries=program_tools(owner)))

    from openprogram.programs._host.registry import _builtin_applications_root, builtin_application_enabled
    builtin = builtin_application_names()
    for name in builtin:
        owner = f"application:{name}"
        loaded = owner in _contexts
        enabled = builtin_application_enabled(name)
        state = "disabled" if not enabled else ("loaded" if loaded else "error")
        entries = program_tools(owner)
        # Same wording as the Applications page's built-in group.
        note = tr("built in", "内置") if entries or not loaded else tr("built in; registers no tools", "内置；没有注册工具")
        rows.append(row(name, "application", owner, state,
                        os.path.join(_builtin_applications_root(), name), enabled,
                        entries=entries, note=note))

    for status in package_statuses():
        rows.append(row(status["name"], "package", status["name"], status["state"], status["path"],
                        entries=status["entries"], note=read(status, "error") or read(status, "note")))

    recorded = set()
    for definition in catalog.installed():
        if definition.get("builtin"):
            continue
        app_id = definition["id"]
        source = definition.get("source") or definition.get("path", "")
        recorded.add(os.path.realpath(source))
        enabled = bool(definition.get("enabled", True))
        state = "error" if definition.get("error") else ("enabled" if enabled else "disabled")
        operations = [op for op, spec in (definition.get("operations") or {}).items() if spec.get("agent")]
        from openprogram.programs._host.ui.loader import entry_name
        rows.append(row(app_id, "application", f"application:{app_id}", state, source, enabled,
                        [entry_name(app_id, op) for op in operations], definition.get("error", "")))
    for name, directory in program_dirs().items():
        if not (directory / "application.json").is_file() or os.path.realpath(directory) in recorded:
            continue
        try:
            definition = catalog.manifest(directory)
        except (OSError, ValueError) as exc:
            rows.append(row(name, "application", "", "error", directory, False, note=f"application.json: {exc}"))
            continue
        if catalog.needs_trust(definition):
            rows.append(row(definition["id"], "application", f"application:{definition['id']}", "needs trust",
                            directory, False, note=tr(f"Review it, then run `openprogram programs install {directory} --trust`.",
                                                      f"检查内容后运行 `openprogram programs install {directory} --trust`。")))
        else:
            rows.append(row(definition["id"], "application", f"application:{definition['id']}", "not recorded",
                            directory, True, note=tr(f"The worker records it the next time it scans {programs_root()}.",
                                                     f"Worker 下次扫描 {programs_root()} 时会登记它。")))

    for name, root in _iter_external_harness_dirs():
        from openprogram.programs._host.registry import _find_python_package
        package = _find_python_package(root)
        package_name = os.path.basename(package) if package else name
        owner = f"external:{package_name}"
        state = "loaded" if program_tools(owner) else ("error" if package is None else "installed")
        rows.append(row(name, "harness", owner, state, root, True, program_tools(owner),
                        "" if package else tr("No package with agentics/__init__.py.", "没有包含 agentics/__init__.py 的包。")))
    return rows


_STATES = {
    "loaded": ("loaded", "已加载"), "enabled": ("enabled", "已启用"), "disabled": ("disabled", "已禁用"),
    "installed": ("installed", "已安装"), "error": ("error", "出错"), "pending": ("pending", "等待加载"),
    "needs trust": ("needs trust", "需要信任"), "not recorded": ("not recorded", "未登记"),
}
_KINDS = {
    "tool": ("Tools", "工具"), "application": ("Applications", "应用"), "package": ("Packages", "包"),
    "harness": ("Harnesses", "Harness"),
}


def _cmd_list(*, as_json: bool = False) -> int:
    """Print every Program with its kind, owner, load state and directory."""
    from openprogram.programs._host.registry import load_errors
    from openprogram.state.program_directory import programs_root

    rows = program_rows()
    if as_json:
        print(json.dumps({"root": str(programs_root()), "programs": rows, "load_errors": load_errors()},
                         ensure_ascii=False, sort_keys=True))
        return 0
    for kind in sorted({r["kind"] for r in rows}, key=list(_KINDS).index):
        group = [r for r in rows if r["kind"] == kind]
        title = word(_KINDS, kind)
        print(tr(f"{title} ({len(group)}):", f"{title}（{len(group)}）："))
        for r in group:
            detail = r["directory"] if kind != "tool" else r["tiers"].get(r["name"], "")
            print(f"  {r['name']:<32} {fit(word(_STATES, r['state']), 13)} {r['owner']:<34} {detail}")
            if kind != "tool" and r["entries"] and r["entries"] != [r["name"]]:
                shown = ", ".join(f"{e} ({r['tiers'][e]})" for e in r["entries"])
                print(f"  {'':<32} {tr('entries: ', '条目：')}{shown}")
            elif kind != "tool" and r["entries"]:
                print(f"  {'':<32} {tr('tier: ', '暴露层级：')}{r['tiers'][r['name']]}")
            if r["note"]:
                print(f"  {'':<32} {r['note']}")
        print()
    print(tr(f"Your Programs directory: {programs_root()}", f"你的 Program 目录：{programs_root()}"))
    return 0


# ---------------------------------------------------------------------------
# run / status / cancel
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _one_line_refusal():
    """End the command with the worker's reason when it refuses a request, or with
    the way to start it when there is no worker."""
    from openprogram.host.security.backend_endpoint import OwnerAuthError
    from openprogram.programs._authoring.application_client import RequestRefused
    try:
        yield
    except RequestRefused as exc:
        raise SystemExit(tr(f"error: {exc}", f"错误：{exc}")) from None
    except OwnerAuthError as exc:
        raise SystemExit(tr("error: ", "错误：") + _no_worker(exc)) from None


def _no_worker(exc: Exception) -> str:
    return tr(f"no OpenProgram worker answers ({exc}). Start it with `openprogram worker start`.",
              f"OpenProgram Worker 没有响应（{exc}）。启动：`openprogram worker start`。")


def _cmd_run_operation(app_id: str, operation: str, input_json: str, *, project: str = "",
                       request_key: str | None = None) -> None:
    from openprogram.programs._authoring import application_client as applications
    try:
        value = json.loads(input_json)
    except ValueError as exc:
        raise SystemExit(tr(f"--input is not JSON: {exc}", f"--input 不是 JSON：{exc}")) from None
    with _one_line_refusal():
        result = applications.run(app_id, operation, value, project_id=project, request_key=request_key)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def _cmd_run_status(run_id: str, *, cancel: bool = False) -> None:
    from openprogram.programs._authoring import application_client as applications
    with _one_line_refusal():
        result = applications.cancel(run_id) if cancel else applications.status(run_id)
    print(json.dumps(result, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------

def _cmd_check(directory: str, *, message: str = "", as_json: bool = False) -> int:
    from openprogram.programs._host.check import CheckFailed, check_program

    try:
        report = check_program(directory, message=message)
    except CheckFailed as exc:
        report = exc.report
    except (OSError, RuntimeError, ValueError) as exc:
        report = {"ok": False, "problems": [f"{type(exc).__name__}: {exc}"], "problems_zh": [f"{type(exc).__name__}: {said(exc)}"]}
    if as_json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 0 if report.get("ok") else 1
    if not report.get("ok"):
        for problem in read(report, "problems") or []:
            print(tr(f"error: {problem}", f"错误：{problem}"), file=sys.stderr)
        if report.get("traceback"):
            print(report["traceback"].rstrip(), file=sys.stderr)
        tests = report.get("tests") or {}
        if tests.get("ran") and not tests.get("passed"):
            print(read(tests, "output").rstrip(), file=sys.stderr)
            print(tr("Tests failed; nothing was committed.", "测试失败，没有提交任何内容。"), file=sys.stderr)
        return 1
    application = report.get("application")
    if application:
        trust = tr(" It needs trust: install it with --trust after reviewing it.",
                   "它需要信任：检查内容后用 --trust 安装。") if application["needs_trust"] else ""
        operations = ", ".join(application["agent_operations"]) or tr("none", "无")
        print(tr(f"Application {application['id']} {application['version']} is valid; "
                 f"Agent-visible operations: {operations}.{trust}",
                 f"应用 {application['id']} {application['version']} 有效；Agent 可见的操作：{operations}。{trust}"))
    if "package" in report.get("kinds", []):
        tests = report.get("tests") or {}
        if tests.get("ran"):
            print(tr("Tests passed in the OS sandbox.", "测试已在系统沙箱中通过。") if tests.get("sandboxed")
                  else tr("Tests passed without a sandbox.", "测试已通过，没有使用沙箱。"))
        else:
            print(tr("No tests in tests/.", "tests/ 中没有测试。"))
        entries = ", ".join(report.get("entries") or [])
        action = tr("Committed", "已提交") if report.get("committed") else tr("Already committed", "此前已提交")
        print(tr(f"{action} {report['program']} at {report['revision'][:12]}; entries: {entries}",
                 f"{action} {report['program']}，版本 {report['revision'][:12]}；条目：{entries}"))
    return 0


# ---------------------------------------------------------------------------
# install / uninstall / enable / disable
# ---------------------------------------------------------------------------

def _looks_like_git_ref(name: str) -> bool:
    """A git source: a URL (https/ssh/git/file) or GitHub ``owner/repo``."""
    if name.startswith(("http://", "https://", "git@", "ssh://", "file://")):
        return True
    return (name.count("/") == 1 and " " not in name and not name.startswith((".", "/", "~"))
            and not os.path.exists(os.path.expanduser(name)))


def _normalize_git_ref(ref: str) -> str:
    """Expand ``owner/repo`` shorthand to a GitHub HTTPS URL."""
    if ref.startswith(("http://", "https://", "git@", "ssh://", "file://")) or os.path.isdir(ref):
        return ref
    return f"https://github.com/{ref}"


def _install_dependencies(dest: str, label: str) -> None:
    """Install the packages a harness declares into the Programs' shared layer.

    Resolved with every other Program's and the runtime's versions fixed
    (``programs/_host/dependencies.py``); the clone itself is not installed,
    the registry imports it from where it is.
    """
    from pathlib import Path
    from openprogram.programs._host import dependencies

    try:
        requirements = dependencies.declared(Path(dest))
        dependencies.require_installable(requirements)
        if not requirements:
            return
        by_owner = {**dependencies.program_declarations(exclude=Path(dest).name), Path(dest).name: requirements}
        dependencies.publish(dependencies.build(by_owner))
    except dependencies.DependencyError as exc:
        print(tr(f"[!] {label}: cloned, but its Python packages were not installed: {exc}",
                 f"[!] {label}：已克隆，但没有安装它的 Python 包：{said(exc)}"))


def _record_application(directory: str, *, replace: bool = False, trust: bool = False) -> dict:
    """Record an application directory in the catalog through the worker."""
    from openprogram.programs._authoring import application_client as applications
    try:
        return applications.request("/api/applications/install", method="POST", body={
            "path": os.path.abspath(os.path.expanduser(directory)), "replace": replace, "trust": trust,
        })
    except applications.RequestRefused as exc:
        # The worker names its request field; the command has an option for it.
        raise applications.RequestRefused(str(exc).replace("trust=true", "--trust")) from None


def _clone_name(url: str, clone: str) -> str:
    """The directory name a fresh clone gets in the Programs directory."""
    import re
    from openprogram.state.program_directory import program_kinds
    from pathlib import Path
    # A local repository is a path of this system, with its own separators.
    name = Path(url).name if os.path.isdir(url) else url.rstrip("/").split("/")[-1].split(":")[-1]
    name = name[:-4] if name.endswith(".git") else name
    if "package" in program_kinds(Path(clone)):
        # A package imports under its directory name.
        name = re.sub(r"\W", "_", name).lower()
        if name[:1].isdigit():
            name = "_" + name
    return name


def _install_git(ref: str, *, upgrade: bool = False, replace: bool = False, trust: bool = False) -> None:
    """Clone a git source into ``~/.openprogram/programs/<name>``.

    The clone is inspected before it takes its name: a Python package
    (``__init__.py``) loads as a user package once it is clean, an
    application (``application.json``) is recorded in the catalog, and a
    harness (``<package>/agentics/__init__.py``) is recorded as an
    owner-approved source and gets its declared dependencies installed.
    """
    import subprocess
    import uuid
    from openprogram.state.program_directory import program_kinds, programs_root
    from openprogram.programs._host.sources import record_program_source
    from openprogram.programs._host.registry import _find_python_package
    from openprogram.host.security.backend_endpoint import OwnerAuthError
    from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS, keep_long_paths

    git = ["git", *LONG_PATH_OPTIONS]
    root = programs_root()
    root.mkdir(parents=True, exist_ok=True)
    url = _normalize_git_ref(ref)
    staging = root / f".install-{uuid.uuid4().hex}"
    print(tr(f"[install] {url}", f"[安装] {url}"))
    if subprocess.call([*git, "clone", "--depth", "1", url, str(staging)]) != 0:
        remove_tree(staging, ignore_errors=True)
        print(tr(f"[x] git clone of {url} failed.", f"[x] 无法用 git clone 克隆 {url}。"))
        sys.exit(1)
    name = _clone_name(url, str(staging))
    dest = root / name
    if dest.is_symlink():
        # A development link: verify and record it, never touch its target.
        remove_tree(staging, ignore_errors=True)
        if not _find_python_package(str(dest)):
            print(tr(f"[x] {name}: the link at {dest} has no package with agentics/__init__.py; not recorded.",
                     f"[x] {name}：链接 {dest} 中没有包含 agentics/__init__.py 的包；未登记。"))
            sys.exit(1)
        record_program_source(str(dest), source=url, kind="git-symlink", base=str(root))
        print(tr(f"[ok] {name}: recorded the development link at {dest}; its target is unchanged.",
                 f"[ok] {name}：已登记开发链接 {dest}；链接的目标没有改动。"))
        return
    if dest.exists():
        remove_tree(staging, ignore_errors=True)
        if not (dest / ".git").exists():
            print(tr(f"[x] {name}: {dest} exists but is not a git clone; refusing to touch it.",
                     f"[x] {name}：{dest} 已存在，但不是 git 克隆；不会改动它。"))
            sys.exit(1)
        if not upgrade:
            print(tr(f"[ok] {name}: already in {dest} (re-run with --upgrade to pull the latest).",
                     f"[ok] {name}：已在 {dest} 中（加 --upgrade 重新运行可拉取最新版本）。"))
        elif subprocess.call([*git, "-C", str(dest), "pull", "--ff-only"]) != 0:
            print(tr(f"[x] {name}: git pull failed.", f"[x] {name}：git pull 失败。"))
            sys.exit(1)
    else:
        replace_file(staging, dest)
        print(tr(f"[ok] cloned into {dest}", f"[ok] 已克隆到 {dest}"))

    def answer(*args: str) -> tuple[int, str]:
        done = subprocess.run([*git, "-C", str(dest), *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        return done.returncode, done.stdout

    keep_long_paths(str(dest), answer)
    kinds = program_kinds(dest)
    harness = _find_python_package(str(dest))
    if harness and "package" not in kinds:
        _install_dependencies(str(dest), name)
        record_program_source(str(dest), source=url, kind="git", base=str(root))
        print(tr(f"[ok] {name}: harness package {os.path.basename(harness)} recorded; it loads on the next scan.",
                 f"[ok] {name}：已登记 Harness 包 {os.path.basename(harness)}；下次扫描时加载。"))
    if "package" in kinds:
        from openprogram.programs._host.packages import name_problem
        problem = name_problem(name, dest)
        print(tr(f"[!] {name}: {problem[0]}", f"[!] {name}：{problem[1]}") if problem else
              tr(f"[ok] {name}: package; it loads once `openprogram programs check` has passed.",
                 f"[ok] {name}：包；通过 `openprogram programs check` 后加载。"))
    if "application" in kinds:
        try:
            result = _record_application(str(dest), replace=replace or upgrade, trust=trust)
        except (OSError, ValueError) as exc:
            print(tr(f"[!] {name}: application not recorded: {exc}", f"[!] {name}：应用未登记：{exc}"))
        except OwnerAuthError as exc:
            # The checkout stays; the same command records it.
            print(tr(f"[!] {name}: application not recorded: {_no_worker(exc)} Then repeat this command.",
                     f"[!] {name}：应用未登记：{_no_worker(exc)}然后重新运行此命令。"))
            sys.exit(1)
        else:
            print(tr(f"[ok] application {result['id']} recorded from {dest}", f"[ok] 已从 {dest} 登记应用 {result['id']}"))
    if not kinds and not harness:
        print(tr(f"[!] {name}: neither a package (__init__.py), an application (application.json) "
                 f"nor a harness (<package>/agentics/__init__.py); nothing will load from {dest}.",
                 f"[!] {name}：既不是包（__init__.py）、应用（application.json），"
                 f"也不是 Harness（<包>/agentics/__init__.py）；不会从 {dest} 加载任何内容。"))


def _cmd_install(source: str, *, upgrade: bool = False, replace: bool = False, trust: bool = False) -> None:
    """Install a Program from a local directory or a git source."""
    from pathlib import Path
    from openprogram.state.program_directory import program_kinds, programs_root

    local = Path(os.path.expanduser(source))
    if local.is_dir():
        kinds = program_kinds(local)
        if "application" in kinds:
            with _one_line_refusal():
                result = _record_application(str(local), replace=replace, trust=trust)
            print(tr(f"[ok] application {result['id']} recorded; it loads from {local.resolve()}",
                     f"[ok] 已登记应用 {result['id']}；从 {local.resolve()} 加载"))
            return
        if "package" in kinds:
            if local.resolve().parent == programs_root().resolve():
                print(tr(f"[ok] {local.name} is already in {programs_root()}; "
                         f"`openprogram programs check {local}` makes it callable.",
                         f"[ok] {local.name} 已在 {programs_root()} 中；运行 `openprogram programs check {local}` 后即可调用。"))
                return
            if not (local / ".git").exists():
                print(tr(f"[x] {local} is not a Git repository. Commit it first, or move it into "
                         f"{programs_root()} and run `openprogram programs check`.",
                         f"[x] {local} 不是 Git 仓库。请先提交它，或把它移到 {programs_root()} "
                         "再运行 `openprogram programs check`。"))
                sys.exit(1)
            _install_git(str(local.resolve()), upgrade=upgrade, replace=replace, trust=trust)
            return
        print(tr(f"[x] {local} holds neither __init__.py nor application.json.",
                 f"[x] {local} 中既没有 __init__.py，也没有 application.json。"))
        sys.exit(1)
    if _looks_like_git_ref(source):
        _install_git(source, upgrade=upgrade, replace=replace, trust=trust)
        return
    print(tr(f"Unknown Program source: {source!r}. Give a directory, a git URL or GitHub owner/repo.",
             f"无法识别的 Program 来源：{source!r}。请提供目录、git URL 或 GitHub owner/repo。"))
    sys.exit(1)


def _set_aside(path: str) -> str:
    """Move a directory out of the scanned Programs directory, keeping it."""
    import time
    from openprogram.state.program_directory import removed_root
    target = removed_root() / f"{os.path.basename(path)}-{time.strftime('%Y%m%d-%H%M%S')}"
    target.parent.mkdir(parents=True, exist_ok=True)
    replace_file(path, target)
    return str(target)


def _cmd_uninstall(name: str) -> None:
    """Uninstall an application id or a directory in the Programs directory.

    An application is unregistered and keeps its data. A directory in
    ``~/.openprogram/programs/`` is moved to ``.removed/`` beside it, never
    deleted.
    """
    from urllib.parse import quote
    from openprogram.state.program_directory import programs_root
    from openprogram.programs._authoring import application_client as applications
    from openprogram.programs._host.ui import catalog
    from openprogram.programs._host.sources import (
        owner_controlled_program_sources, remove_program_source,
    )

    row = catalog.record(name)
    if row is not None:
        with _one_line_refusal():
            applications.request("/api/applications/" + quote(name, safe=""), method="DELETE")
        print(tr(f"[ok] application {name} unregistered; its data is kept.", f"[ok] 已注销应用 {name}；它的数据会保留。"))
        return
    directory = programs_root() / name
    if name and "/" not in name and not name.startswith(".") and (directory.is_dir() or directory.is_symlink()):
        for record in catalog.records():
            source = record.get("source") or record["application"].get("source", "")
            if not record.get("uninstalled") and os.path.realpath(source) == os.path.realpath(directory):
                app_id = record["application"]["id"]
                with _one_line_refusal():
                    applications.request("/api/applications/" + quote(app_id, safe=""), method="DELETE")
                print(tr(f"[ok] application {app_id} unregistered; its data is kept.", f"[ok] 已注销应用 {app_id}；它的数据会保留。"))
        remove_program_source(str(directory))
        moved = _set_aside(str(directory))
        print(tr(f"[ok] {name} moved to {moved}", f"[ok] {name} 已移到 {moved}"))
        return
    for record in owner_controlled_program_sources():
        if os.path.basename(record["path"]) == name:
            print(tr(f"[x] {name} is a harness recorded at {record['path']}; it is outside "
                     f"{programs_root()}, so remove that checkout yourself.",
                     f"[x] {name} 是登记在 {record['path']} 的 Harness，不在 {programs_root()} 中，请自行删除该检出。"))
            sys.exit(1)
    print(tr(f"Unknown Program: {name!r}. `openprogram programs list` shows what is installed.",
             f"没有 Program {name!r}。查看已安装的内容：`openprogram programs list`。"))
    sys.exit(1)


def _cmd_enable(app_id: str, enabled: bool) -> None:
    """Enable or disable an application, built in or installed: its context
    (UI, resource provider, entries, services) loads or is disposed."""
    from urllib.parse import quote
    from openprogram.programs._authoring import application_client as applications
    from openprogram.programs._host.ui import catalog
    from openprogram.programs._host.registry import TOOL_PROGRAMS, builtin_application_names
    if catalog.record(app_id) is None and app_id not in builtin_application_names():
        from openprogram.programs._host.runtime import get
        if app_id in TOOL_PROGRAMS or get(app_id) is not None:
            raise SystemExit(tr(f"{app_id} is a tool; tools are always given to the Agent and "
                                "cannot be enabled or disabled.",
                                f"{app_id} 是工具；工具始终提供给 Agent，不能启用或禁用。"))
        raise SystemExit(tr(f"No application {app_id!r}. Only applications can be enabled "
                            "and disabled; a package loads whenever its checkout is clean.",
                            f"没有应用 {app_id!r}。只有应用可以启用和禁用；包的检出没有未提交的改动时就会加载。"))
    with _one_line_refusal():
        result = applications.request("/api/applications/" + quote(app_id, safe=""), method="PATCH",
                                      body={"enabled": enabled})
    print(tr(f"[ok] {app_id} {'enabled' if result.get('enabled') else 'disabled'}.",
             f"[ok] {app_id} {'已启用' if result.get('enabled') else '已禁用'}。"))


def _cmd_export(name: str, output: str, *, format: str | None = None, python: str = "auto",
                as_json: bool = False) -> int:
    """Write ``name`` as a standalone application (programs/_host/ui/export.py)."""
    from openprogram.programs._host.ui.export import export
    try:
        result = export(name, Path(output), format=format or ("app" if sys.platform == "darwin" else "dir"),
                        python=python)
    except (FileNotFoundError, FileExistsError, ValueError) as exc:
        print(tr(f"Error: {exc}", f"错误：{exc}"), file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    how = (tr("with its own Python", "自带 Python") if result["python"] == "bundle"
           else tr(f"using {sys.executable}", f"使用 {sys.executable}"))
    print(tr(f"Exported {result['application']} to {result['path']} ({result['size'] / 1e6:.0f} MB, {how})",
             f"已将 {result['application']} 导出到 {result['path']}（{result['size'] / 1e6:.0f} MB，{how}）"))
    return 0


def _cmd_run(name, arg_list, provider=None, model=None):
    """Run an existing function."""
    import inspect
    try:
        from openprogram.programs import resolve_function_module
        mod = resolve_function_module(name)
        loaded_func = getattr(mod, name)
    except (ImportError, AttributeError):
        print(tr(f"Error: no Program entry named {name!r}. `openprogram programs list` shows them.",
                 f"错误：没有名为 {name!r} 的 Program 条目。查看全部条目：`openprogram programs list`。"))
        sys.exit(1)

    unwrapped_func = loaded_func._fn if hasattr(loaded_func, "_fn") else loaded_func
    source = ""
    try:
        source = inspect.getsource(unwrapped_func)
    except (OSError, TypeError):
        pass

    if "runtime.exec" in source or "runtime" in str(getattr(loaded_func, "__globals__", {})):
        runtime = _get_runtime(provider, model)
        if hasattr(loaded_func, "_fn") and loaded_func._fn:
            loaded_func._fn.__globals__["runtime"] = runtime
        elif hasattr(loaded_func, "__globals__"):
            loaded_func.__globals__["runtime"] = runtime

    kwargs = {}
    for a in arg_list:
        if "=" in a:
            k, v = a.split("=", 1)
            kwargs[k] = v
        else:
            print(tr(f"Error: argument must be key=value, got '{a}'", f"错误：参数必须写成 名称=值，当前为“{a}”"))
            sys.exit(1)

    from openprogram.runtime.agent.tool_defaults import host_tool_default
    from openprogram.state.standalone import host_run

    with host_tool_default("full"), host_run():
        if provider or model:
            # Agent methods reach the model through the ambient runtime, so the
            # chosen provider must be in scope for the whole call.
            from openprogram.runtime.agent.scopes.runtime import execution_scope
            with execution_scope(runtime=_get_runtime(provider, model)):
                result = loaded_func(**kwargs)
        else:
            result = loaded_func(**kwargs)
    print(result)
