"""Installation health checks.

``openprogram doctor``, the server's ``/api/doctor`` route and the
self-update system probe all run these. Each check returns
``(ok, label, detail)``; :func:`run_checks` collects them, plus the Runtime
HTTP, platform and system-access rows, into JSON-serialisable dicts.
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

from openprogram.host._platform.runtime_layout import immutable_runtime
from openprogram.state import paths as state_paths
from openprogram.host._platform.filesystem import format_byte_size


def _check_python_version() -> tuple[bool, str, str]:
    ok = sys.version_info >= (3, 12)
    return ok, "python ≥ 3.12", f"running {sys.version.split()[0]}"


def _check_node() -> tuple[bool, str, str]:
    if immutable_runtime():
        return True, "node available", "not required in immutable product runtime"
    n = shutil.which("node")
    if n is None and immutable_runtime():
        return True, "node available", "not required by managed runtime"
    return (n is not None), "node available", n or "not on PATH"


def _check_npm() -> tuple[bool, str, str]:
    if immutable_runtime():
        return True, "npm available", "not required in immutable product runtime"
    n = shutil.which("npm")
    if n is None and immutable_runtime():
        return True, "npm available", "not required by managed runtime"
    return (n is not None), "npm available", n or "not on PATH"


def _check_git() -> tuple[bool, str, str]:
    n = shutil.which("git")
    return (n is not None), "git available", n or "not on PATH"


def _check_skills_loader() -> tuple[bool, str, str]:
    try:
        from openprogram.extensions.skills.loader import list_skills
        skills = list_skills()
        return True, "skills load", f"{len(skills)} skill(s) discovered"
    except Exception as e:
        return False, "skills load", f"{type(e).__name__}: {e}"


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
            return False, "plugins load", f"{len(failed)} error(s): {told(failed)}"
        warned = [state for state in states if state[2]]
        return True, "plugins load", f"{len(plugins)} plugin(s)" + (
            f"; {len(warned)} warning(s): {told(warned)}" if warned else "")
    except Exception as e:
        return False, "plugins load", f"{type(e).__name__}: {e}"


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
    try:
        from openprogram.models.auth.store import get_store
        pools = get_store().list_pools()
    except Exception as e:  # noqa: BLE001
        return False, "providers", f"{type(e).__name__}: {e}"

    if not pools:
        return False, "providers", (
            "0 configured — run `openprogram providers setup` or "
            "`openprogram providers keys <name> add`"
        )

    names_seen: list[str] = []
    for p in pools:
        # Pools with at least one credential count as "have something".
        if not p.credentials:
            continue
        label = p.provider_id
        if label not in names_seen:
            names_seen.append(label)

    if not names_seen:
        return False, "providers", "pools exist but no credentials inside"

    head = ", ".join(names_seen[:5])
    if len(names_seen) > 5:
        head += "…"
    return True, "providers", f"{len(names_seen)} authed: {head}"


def _check_mcp() -> tuple[bool, str, str]:
    try:
        from openprogram.extensions.mcp.config import load_configs
        all_servers = load_configs(include_disabled=True)
        enabled = load_configs(include_disabled=False)
        return True, "mcp servers", f"{len(enabled)}/{len(all_servers)} enabled"
    except Exception as e:
        return False, "mcp servers", f"{type(e).__name__}: {e}"


def _check_disk_space() -> tuple[bool, str, str]:
    """Whether what a reply writes still fits."""
    from openprogram.state.free_space import free_space

    left = free_space()
    if left is None:
        return True, "disk space", "could not be read"
    detail = f"{format_byte_size(float(left['free']))} free"
    if left["level"] == "ok":
        return True, "disk space", detail
    why = "no message is sent until some space is free" if left["level"] == "full" else "almost full"
    return False, "disk space", f"{detail}: {why}; `openprogram storage` shows what uses it"


def _check_disk_cache() -> tuple[bool, str, str]:
    state = state_paths.get_state_dir()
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
        return True, "disk cache", "no cache yet"
    total = sum(sizes.values())
    by_kind = ", ".join(f"{k}={format_byte_size(v)}" for k, v in sizes.items() if v > 0)
    return True, "disk cache", f"total {format_byte_size(total)} ({by_kind})"


def _check_backend_port() -> tuple[bool, str, str]:
    from openprogram.operations.worker.lifecycle import resolve_worker_port
    from openprogram.host.worker.ports import port_in_use
    port = resolve_worker_port()
    if port_in_use(port):
        return True, f"worker on :{port}", "reachable"
    return False, f"worker on :{port}", "not running — `openprogram worker run`"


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
        limited = "sandboxed (writing only)" if limits_writing_only() else "sandboxed"
        parts.append(f"{limited}; outside the sandbox {host_name} ({host.path})")
    else:
        parts.append("not sandboxed")
        try:
            from openprogram.host import sandbox
            reason = sandbox.command_sandbox_reason() if sandbox.resolve_policy() is not None else None
        except Exception:  # noqa: BLE001 - the row still reports the shell
            reason = None
        if reason:
            parts.append(f"the sandbox is on but cannot run here: {reason}")
    if profile.override_unused:
        parts.append(f"the named bash {profile.override_unused} is not a file and is not used "
                     "(OPENPROGRAM_GIT_BASH_PATH or shell.windows_bash_path)")
    parts.append(", ".join(f"{key}={value}" for key, value in profile.promises.items()))
    source = ("Write-Output '你好'; exit 3" if profile.is_powershell
              else "echo '你好'; exit 3")
    result = LocalBackend().run(source, timeout=20)
    ok = result.exit_code == 3 and result.stdout.strip() == "你好"
    if ok:
        parts.append("round trip: UTF-8 text and exit code 3 came back")
    else:
        got = (result.stdout or result.stderr or "").strip()[:120]
        parts.append(f"round trip failed: exit {result.exit_code}, output {got!r}")
    return ok, "command shell", "; ".join(parts)


def _check_background_commands() -> tuple[bool, str, str]:
    """Commands an earlier version left running without a record.

    Each is named as the list of commands names it, never by its whole line:
    arguments can hold credentials, and this report is pasted into bug
    reports and read by the self-update verifier.
    """
    from openprogram.host.processes import ProcessStore
    from openprogram.host.processes.presentation import command_display
    from openprogram.host.processes.unlisted import unlisted_commands

    left = unlisted_commands(ProcessStore())
    if not left:
        return True, "background commands", "every running one is listed"
    # With dashes, because Git Bash rewrites "/F" to a path; cmd and PowerShell take both.
    stop = (lambda item: f"taskkill -F -T -PID {item.supervisor_pid}") if os.name == "nt" else (
        lambda item: f"kill -TERM -- -{item.leader_pid}")
    # ``bash -c`` in front of it is how it was started, not what runs.
    name = (lambda item: command_display(re.sub(r"^\S*sh -l?c ", "", item.command))["name"] or "unknown command")
    return False, "background commands", (
        f"{len(left)} still running that no list shows; end one with the command after it: "
        + "; ".join(f"{name(item)} ({stop(item)})" for item in left))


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
        "all Runtime HTTP calls and registry consumers classified"
        if registry_ok
        else (
            f"{len(inventory.unregistered)} raw call(s), "
            f"{len(inventory.registry_without_consumer)} consumer gap(s), "
            f"{len(inventory.stale_exclusions)} stale exclusion(s)"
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

    if settings is None:
        owner_row = (
            False,
            "runtime-http-owner-exceptions",
            "invalid outbound URL security configuration",
        )
        proxy_row = (
            False,
            "runtime-http-policy-proxy",
            "invalid outbound URL security configuration",
        )
    else:
        exception_details = [
            f"{item.consumer}={item.origin or item.cidr}"
            for item in settings.exceptions
        ]
        owner_row = (
            True,
            "runtime-http-owner-exceptions",
            ", ".join(exception_details) if exception_details else "none",
        )
        proxy = settings.policy_proxy
        proxy_row = (
            True,
            "runtime-http-policy-proxy",
            (
                f"delegated to {proxy.url}; target-policy enforcement asserted"
                if proxy is not None
                else "disabled"
            ),
        )

    denials = recent_runtime_http_denials()
    denial_detail = (
        "; ".join(
            f"{event.consumer}:{event.reason}@{event.safe_origin}"
            for event in denials[-5:]
        )
        if denials
        else "none"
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
            ", ".join(unmanaged) if unmanaged else "none active",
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
        {"id": "platform:" + label, "ok": ok, "label": label, "detail": detail}
        for ok, label, detail in platform_rows.result()
    )
    results.extend(access_rows.result())
    for row_id, row in advised:
        ok, label, detail = row.result()
        results.append({"id": row_id, "ok": True, "label": label, "detail": detail,
                        "optional": True, "status": "granted" if ok else "failed"})
    return results
