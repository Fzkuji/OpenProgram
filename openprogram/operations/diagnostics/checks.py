"""Installation health checks.

``openprogram doctor``, the server's ``/api/doctor`` route and the
self-update system probe all run these. Each check returns
``(ok, label, detail)``; :func:`run_checks` collects them, plus the Runtime
HTTP, platform and system-access rows, into JSON-serialisable dicts. Labels and
details are in the language of whoever asked; a row is told by its ``id``.
"""
from __future__ import annotations

import importlib
import os
import re
import shutil
import stat
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from contextvars import copy_context
from pathlib import Path
from typing import Callable

from openprogram.host._platform.language import tr
from openprogram.host._platform.runtime_layout import immutable_runtime
from openprogram.state import paths as state_paths
from openprogram.host._platform.filesystem import format_byte_size


def _check_python_version() -> tuple[bool, str, str]:
    ok = sys.version_info >= (3, 12)
    return ok, "python ≥ 3.12", tr(f"running {sys.version.split()[0]}", f"正在运行 {sys.version.split()[0]}")


def _on_path(program: str) -> tuple[bool, str, str]:
    found = shutil.which(program)
    return found is not None, tr(f"{program} available", f"{program} 可用"), found or tr("not on PATH", "不在 PATH 中")


def _check_node() -> tuple[bool, str, str]:
    if immutable_runtime():
        return True, tr("node available", "node 可用"), tr("not required in immutable product runtime", "不可变的产品运行时不需要它")
    return _on_path("node")


def _check_npm() -> tuple[bool, str, str]:
    if immutable_runtime():
        return True, tr("npm available", "npm 可用"), tr("not required in immutable product runtime", "不可变的产品运行时不需要它")
    return _on_path("npm")


def _check_git() -> tuple[bool, str, str]:
    return _on_path("git")


def _check_skills_loader() -> tuple[bool, str, str]:
    label = tr("skills load", "加载技能")
    try:
        from openprogram.extensions.skills.loader import list_skills
        skills = list_skills()
        return True, label, tr(f"{len(skills)} skill(s) discovered", f"找到 {len(skills)} 个技能")
    except Exception as e:
        return False, label, f"{type(e).__name__}: {e}"


def _worker_plugins() -> list[dict]:
    """The plugins as the running worker holds them; none when no worker runs or this process is it."""
    from openprogram.host.worker.process import current_worker_pid

    if current_worker_pid() in (None, os.getpid()):
        return []
    from openprogram.host.security.backend_endpoint import resolve_backend_endpoint
    from openprogram.host.security.safe_http import configured_safe_client
    from openprogram.host.security.url_policy import OwnerURLException

    try:
        endpoint = resolve_backend_endpoint()
        with configured_safe_client(
            "runtime.local_probe", endpoint.origin,
            owner_exception=OwnerURLException(consumer="runtime.local_probe", origin=endpoint.origin),
        ) as client:
            response = client.get(
                f"{endpoint.origin}/api/plugins", timeout=10.0,
                headers={"Authorization": endpoint.authorization_header, "Origin": endpoint.origin})
        response.raise_for_status()
        return [row for row in response.json()["plugins"] if isinstance(row, dict)]
    except Exception:  # noqa: BLE001 - the worker's own row reports a worker that does not answer
        return []


def _check_plugin_loader() -> tuple[bool, str, str]:
    """A plugin that does not load fails the check. One that runs with a
    notice, such as a hook this computer cannot run, is a warning only."""
    label = tr("plugins load", "加载插件")

    def told(found: list[tuple[str, bool, str]]) -> str:
        return "; ".join(f"{name}: {error.splitlines()[0]}" for name, _loaded, error in found)

    try:
        from openprogram.extensions.plugins.loader import list_plugins
        plugins = list_plugins()
        # This process only reads the files; the worker is what runs the plugins.
        running = {(row.get("name"), row.get("root")): row for row in _worker_plugins()}
        states = []
        for p in plugins:
            row = running.get((p.name, p.manifest.root), {})
            states.append((p.name, bool(row.get("loaded", p.loaded)), str(row.get("error") or p.error or "").strip()))
        failed = [state for state in states if state[2] and not state[1]]
        if failed:
            return False, label, tr(f"{len(failed)} error(s): {told(failed)}", f"{len(failed)} 个错误：{told(failed)}")
        warned = [state for state in states if state[2]]
        return True, label, tr(f"{len(plugins)} plugin(s)", f"{len(plugins)} 个插件") + (
            tr(f"; {len(warned)} warning(s): {told(warned)}", f"；{len(warned)} 个警告：{told(warned)}") if warned else "")
    except Exception as e:
        return False, label, f"{type(e).__name__}: {e}"


def _check_providers() -> tuple[bool, str, str]:
    """Real provider status — what credentials does ``CredentialProvider`` actually
    have on disk?

    Earlier versions of this check called ``check_providers()`` from the
    provider registry, which inspects env vars + binary presence (not
    the auth store), and then summed a field that doesn't exist on the
    returned dict (``v.get("ok")`` vs the real key ``"available"``).
    Both bugs combined into a permanent "0/5 authed: anthropic, gemini,
    gemini-cli, openai, openai-codex" no matter what the user had
    actually logged into. Query the auth store directly instead.
    """
    label = tr("providers", "服务商")
    try:
        from openprogram.models.auth.store import get_store
        pools = get_store().list_pools()
    except Exception as e:  # noqa: BLE001
        return False, label, f"{type(e).__name__}: {e}"

    if not pools:
        return False, label, tr(
            "0 configured — run `openprogram providers setup` or "
            "`openprogram providers keys <name> add`",
            "没有配置服务商；请运行 `openprogram providers setup` 或 `openprogram providers keys <name> add`",
        )

    names_seen: list[str] = []
    for p in pools:
        # Pools with at least one credential count as "have something".
        if not p.credentials:
            continue
        if p.provider_id not in names_seen:
            names_seen.append(p.provider_id)

    if not names_seen:
        return False, label, tr("pools exist but no credentials inside", "有服务商的凭据池，但其中没有凭据")

    head = ", ".join(names_seen[:5])
    if len(names_seen) > 5:
        head += "…"
    return True, label, tr(f"{len(names_seen)} authed: {head}", f"{len(names_seen)} 个已登录：{head}")


def _check_mcp() -> tuple[bool, str, str]:
    label = tr("mcp servers", "MCP 服务器")
    try:
        from openprogram.extensions.mcp.config import load_configs
        all_servers = load_configs(include_disabled=True)
        enabled = load_configs(include_disabled=False)
        return True, label, tr(f"{len(enabled)}/{len(all_servers)} enabled", f"已启用 {len(enabled)}/{len(all_servers)}")
    except Exception as e:
        return False, label, f"{type(e).__name__}: {e}"


def _check_disk_space() -> tuple[bool, str, str]:
    """Whether what a reply writes still fits."""
    from openprogram.state.free_space import free_space

    label, left = tr("disk space", "磁盘空间"), free_space()
    if left is None:
        return True, label, tr("could not be read", "无法读取")
    size = format_byte_size(float(left["free"]))
    detail = tr(f"{size} free", f"可用 {size}")
    if left["level"] == "ok":
        return True, label, detail
    why = (tr("no message is sent until some space is free", "释放一些空间之前不会发送消息") if left["level"] == "full"
           else tr("almost full", "空间即将用完"))
    return False, label, tr(f"{detail}: {why}; `openprogram storage` shows what uses it",
                            f"{detail}：{why}；`openprogram storage` 可以查看占用空间的内容")


def _check_disk_cache() -> tuple[bool, str, str]:
    label, state = tr("disk cache", "磁盘缓存"), state_paths.get_state_dir()
    sizes: dict[str, int] = {}
    for sub in ("skills", "plugins", "cache"):
        p = state / sub
        if not p.exists():
            continue
        total = 0
        for folder, _folders, names in os.walk(p):
            for name in names:
                try:
                    found = os.stat(os.path.join(folder, name))
                except OSError:
                    continue
                if stat.S_ISREG(found.st_mode):
                    total += found.st_size
        sizes[sub] = total
    if not sizes:
        return True, label, tr("no cache yet", "还没有缓存")
    total = sum(sizes.values())
    by_kind = ", ".join(f"{k}={format_byte_size(v)}" for k, v in sizes.items() if v > 0)
    return True, label, tr(f"total {format_byte_size(total)} ({by_kind})", f"共 {format_byte_size(total)}（{by_kind}）")


def _check_backend_port() -> tuple[bool, str, str]:
    from openprogram.operations.worker.lifecycle import resolve_worker_port
    from openprogram.host.worker.ports import port_in_use
    port = resolve_worker_port()
    label = tr(f"worker on :{port}", f"端口 {port} 上的 Worker")
    if port_in_use(port):
        return True, label, tr("reachable", "可以连接")
    return False, label, tr("not running — `openprogram worker run`", "未运行；请运行 `openprogram worker run`")


def _check_command_shell() -> tuple[bool, str, str]:
    """The shell commands run in, the promises it keeps, and one real command.

    The command goes through the command tool's own backend, sandbox
    included, and must bring back UTF-8 text and its exit code 3.
    """
    from openprogram.host._platform.command_shell import resolve_shell
    from openprogram.host.backend.local import LocalBackend

    profile = resolve_shell()
    name = f"{profile.name} {profile.edition}" if profile.edition else profile.name
    parts = [f"{name} ({profile.path})"]
    if profile.sandboxed and profile.host is not None:
        host = profile.host
        host_name = f"{host.name} {host.edition}" if host.edition else host.name
        from openprogram.host.sandbox import limits_writing_only
        limited = tr("sandboxed (writing only)", "在沙箱中运行（只限制写入）") if limits_writing_only() else tr("sandboxed", "在沙箱中运行")
        parts.append(tr(f"{limited}; outside the sandbox {host_name} ({host.path})",
                        f"{limited}；沙箱外使用 {host_name}（{host.path}）"))
    else:
        parts.append(tr("not sandboxed", "不在沙箱中运行"))
        try:
            from openprogram.host import sandbox
            reason = sandbox.command_sandbox_reason() if sandbox.resolve_policy() is not None else None
        except Exception:  # noqa: BLE001 - the row still reports the shell
            reason = None
        if reason:
            parts.append(tr(f"the sandbox is on but cannot run here: {reason}", f"沙箱已开启，但无法在这里运行：{reason}"))
    if profile.override_unused:
        parts.append(tr(f"the named bash {profile.override_unused} is not a file and is not used "
                        "(OPENPROGRAM_GIT_BASH_PATH or shell.windows_bash_path)",
                        f"指定的 bash {profile.override_unused} 不是文件，没有使用"
                        "（OPENPROGRAM_GIT_BASH_PATH 或 shell.windows_bash_path）"))
    parts.append(", ".join(f"{key}={value}" for key, value in profile.promises.items()))
    source = ("Write-Output '你好'; exit 3" if profile.is_powershell
              else "echo '你好'; exit 3")
    result = LocalBackend().run(source, timeout=20)
    ok = result.exit_code == 3 and result.stdout.strip() == "你好"
    if ok:
        parts.append(tr("round trip: UTF-8 text and exit code 3 came back", "试运行：正确返回了 UTF-8 文字和退出码 3"))
    else:
        got = (result.stdout or result.stderr or "").strip()[:120]
        parts.append(tr(f"round trip failed: exit {result.exit_code}, output {got!r}",
                        f"试运行失败：退出码 {result.exit_code}，输出 {got!r}"))
    return ok, tr("command shell", "命令使用的 Shell"), tr("; ", "；").join(parts)


def _check_background_commands() -> tuple[bool, str, str]:
    """Commands an earlier version left running without a record.

    Each is named as the list of commands names it, never by its whole line:
    arguments can hold credentials, and this report is pasted into bug
    reports and read by the self-update verifier.
    """
    from openprogram.host.processes import ProcessStore
    from openprogram.host.processes.presentation import command_display
    from openprogram.host.processes.unlisted import unlisted_commands

    label, left = tr("background commands", "后台命令"), unlisted_commands(ProcessStore())
    if not left:
        return True, label, tr("every running one is listed", "所有正在运行的后台命令都在列表中")
    # With dashes, because Git Bash rewrites "/F" to a path; cmd and PowerShell take both.
    stop = (lambda item: f"taskkill -F -T -PID {item.supervisor_pid}") if os.name == "nt" else (
        lambda item: f"kill -TERM -- -{item.leader_pid}")
    # ``bash -c`` in front of it is how it was started, not what runs.
    name = (lambda item: command_display(re.sub(r"^\S*sh -l?c ", "", item.command))["name"] or tr("unknown command", "未知命令"))
    return False, label, tr(
        f"{len(left)} still running that no list shows; end one with the command after it: ",
        f"有 {len(left)} 个仍在运行，但不在任何列表中；用后面的命令可以结束它：",
    ) + "; ".join(f"{name(item)} ({stop(item)})" for item in left)


def runtime_http_checks(
    *,
    config: dict | None = None,
    inventory=None,
) -> list[tuple[bool, str, str]]:
    """Return stable, sanitized Runtime HTTP policy diagnostics."""

    from openprogram.state.user import config as user_config
    from openprogram.host.security.outbound_settings import parse_outbound_url_settings
    from openprogram.host.security.runtime_http_audit import (
        recent_runtime_http_denials,
        stored_scan_runtime_http,
    )

    if config is None:
        config = user_config.read_config()
    if inventory is None:
        import openprogram

        # The Server and CLI applications are inside the package, so one root
        # covers the core and both interfaces.
        inventory = stored_scan_runtime_http(Path(openprogram.__file__).resolve().parent,
                                             state_paths.get_state_dir() / "cache" / "runtime-http")

    registry_gaps = (
        len(inventory.unregistered)
        + len(inventory.registry_without_consumer)
        + len(inventory.stale_exclusions)
    )
    registry_ok = registry_gaps == 0
    registry_detail = (
        tr("all Runtime HTTP calls and registry consumers classified", "所有 Runtime HTTP 调用和注册表中的使用方都已归类")
        if registry_ok
        else tr(
            f"{len(inventory.unregistered)} raw call(s), "
            f"{len(inventory.registry_without_consumer)} consumer gap(s), "
            f"{len(inventory.stale_exclusions)} stale exclusion(s)",
            f"{len(inventory.unregistered)} 个未注册的调用，{len(inventory.registry_without_consumer)} 个没有使用方的注册项，"
            f"{len(inventory.stale_exclusions)} 个过期的排除项",
        )
    )

    raw_security = config.get("security", {}) if isinstance(config, dict) else {}
    raw_outbound = (
        raw_security.get("outbound_url", {})
        if isinstance(raw_security, dict)
        else {}
    )
    try:
        settings = parse_outbound_url_settings(raw_outbound)
    except ValueError:
        settings = None

    none = tr("none", "无")
    if settings is None:
        invalid = tr("invalid outbound URL security configuration", "出站 URL 安全配置无效")
        owner_row = (False, "runtime-http-owner-exceptions", invalid)
        proxy_row = (False, "runtime-http-policy-proxy", invalid)
    else:
        exception_details = [
            f"{item.consumer}={item.origin or item.cidr}"
            for item in settings.exceptions
        ]
        owner_row = (
            True,
            "runtime-http-owner-exceptions",
            ", ".join(exception_details) or none,
        )
        proxy = settings.policy_proxy
        proxy_row = (
            True,
            "runtime-http-policy-proxy",
            (
                tr(f"delegated to {proxy.url}; target-policy enforcement asserted",
                   f"交由 {proxy.url} 处理；配置声明由它执行目标地址策略")
                if proxy is not None
                else tr("disabled", "未启用")
            ),
        )

    denials = recent_runtime_http_denials()
    denial_detail = (
        "; ".join(
            f"{event.consumer}:{event.reason}@{event.safe_origin}"
            for event in denials[-5:]
        )
        if denials
        else none
    )
    unmanaged = inventory.active_unmanaged_transports
    return [
        (registry_ok, "runtime-http-registry", registry_detail),
        owner_row,
        proxy_row,
        (True, "runtime-http-recent-denials", denial_detail),
        (
            not unmanaged,
            "runtime-http-unmanaged-transport",
            ", ".join(unmanaged) or tr("none active", "没有正在使用的"),
        ),
    ]


CHECKS: tuple[Callable[[], tuple[bool, str, str]], ...] = (
    _check_python_version,
    _check_node,
    _check_npm,
    _check_git,
    _check_skills_loader,
    # ``_check_skills_watcher`` removed: the watcher only runs inside
    # the webui server process, so a CLI ``openprogram doctor`` always
    # saw it as "not started" and reported FAIL — actionable for
    # nobody. The watcher's health is now visible inside the webui
    # itself; the CLI doctor doesn't pretend to see into a different
    # process.
    _check_plugin_loader,
    _check_providers,
    _check_mcp,
    _check_disk_space,
    _check_disk_cache,
    _check_backend_port,
)


#: The names of the platform rows in Chinese; their ids are made of the English ones.
_PLATFORM_ZH = {"linux sandbox": "Linux 沙箱", "systemd user service": "systemd 用户服务", "windows long paths": "Windows 长路径"}

#: Of ``CHECKS``, those that wait for the disk or the network: they run beside the others.
_WAITING = (_check_disk_cache, _check_backend_port)

#: What the checks beside the others use, imported before they start: two threads that
#: import packages which import each other can find one half loaded.
_IMPORTED_FIRST = (
    "openprogram.host._platform.command_shell",
    "openprogram.host._platform.environment",
    "openprogram.host.backend.local",
    "openprogram.host.processes",
    "openprogram.host.processes.presentation",
    "openprogram.host.processes.unlisted",
    "openprogram.host.sandbox",
    "openprogram.host.security.outbound_settings",
    "openprogram.host.security.runtime_http_audit",
    "openprogram.host.system_access",
    "openprogram.host.worker.ports",
    "openprogram.operations.worker.lifecycle",
    "openprogram.state.user.config",
)


def _checked(check: Callable[[], tuple[bool, str, str]], label: str) -> tuple[bool, str, str]:
    try:
        return check()
    except Exception as e:  # never let a buggy check kill /doctor
        return False, label, f"{type(e).__name__}: {e}"


def run_checks() -> list[dict]:
    """Run every check and return JSON-serialisable result list.

    No check needs another's answer. Those that start a process or read many files run
    beside each other, and the time taken is about that of the slowest."""
    for name in _IMPORTED_FIRST:
        with suppress(Exception):  # the check that uses it says so in its own row
            importlib.import_module(name)
    from openprogram.host._platform import environment
    from openprogram.host.system_access import doctor_rows

    checks: list[Callable[[], tuple[bool, str, str]]] = list(CHECKS)
    # Last, after every row that existed before it, so existing ids keep
    # their order. Not in CHECKS: the self-update probe requires every CHECKS id from the
    # worker it verifies, and a worker from before this row has none. Advice,
    # like the system access rows: a failed round trip shows as INFO with its
    # reason and gates neither an upgrade nor a self-update.
    advice = (("command_shell", _check_command_shell), ("background_commands", _check_background_commands))

    with ThreadPoolExecutor(max_workers=5 + len(_WAITING), thread_name_prefix="doctor") as pool:
        def beside(function: Callable, *args) -> Future:
            return pool.submit(copy_context().run, function, *args)

        platform_rows = beside(environment.platform_environment_advisories, state_paths.get_state_dir())
        runtime_rows = beside(runtime_http_checks)
        access_rows = beside(doctor_rows)
        advised = [(row_id, beside(_checked, check, row_id.replace("_", " "))) for row_id, check in advice]
        waiting = {fn: beside(_checked, fn, fn.__name__) for fn in checks if fn in _WAITING}
        # The rest compute and import: one after another, here.
        checked = [waiting[fn] if fn in waiting else _checked(fn, fn.__name__) for fn in checks]

    results: list[dict] = []
    for fn, row in zip(checks, checked, strict=True):
        ok, label, detail = row.result() if isinstance(row, Future) else row
        results.append({"id": fn.__name__, "ok": ok, "label": label, "detail": detail})
    try:
        http_rows = runtime_rows.result()
    except Exception as e:  # never let a buggy check kill /doctor
        http_rows = [(False, "runtime-http-registry", f"{type(e).__name__}: {e}")]
    results.extend(
        {"id": "runtime_http:" + label, "ok": ok, "label": label, "detail": detail}
        for ok, label, detail in http_rows
    )
    results.extend(
        {"id": "platform:" + label, "ok": ok, "label": tr(label, _PLATFORM_ZH.get(label, label)), "detail": detail}
        for ok, label, detail in platform_rows.result()
    )
    results.extend(access_rows.result())
    for row_id, row in advised:
        ok, label, detail = row.result()
        results.append({"id": row_id, "ok": True, "label": label, "detail": detail,
                        "optional": True, "status": "granted" if ok else "failed"})
    return results
