"""What the host layer hands down to the platform and state layers.

``openprogram.host._platform`` and ``openprogram.state`` sit below the host
and never import it. What they need from it arrives through ports they
own, filled in here:

* ``host._platform.host_facts`` — a setting's stored value (read through
  ``state.settings``, which the platform layer sits below too), whether
  the sandbox is in force and can run here, and the folder Git Bash calls
  ``/tmp``;
* ``state.host_facts`` — machines and their folders, what the sandbox
  refuses to read, running a command in the sandbox where there is one and
  a request to the API of a server that hosts repositories;
* ``state.setting_rules`` — the checks of the settings the host owns: the
  Web bind host and Origins, the outbound URL policy and the sandbox's
  domain map.

The root package installs these before any other module runs, so no
process reads a setting or a project without them. Each provider imports
its host module when it is called, never here, so loading this stays cheap
and a test that replaces a host function is what the lower layers see.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from openprogram.host._platform import host_facts as platform_facts
from openprogram.host._platform.language import tr
from openprogram.state.facts import host as state_facts
from openprogram.state.facts import setting_rules


def _setting_value(key: str) -> Any:
    from openprogram.state import settings

    return settings.setting_value(key)


def _sandbox_in_force(policy: Any = None) -> bool:
    from openprogram.host import sandbox

    if policy is None:
        policy = sandbox.resolve_policy()
    return sandbox.confines(policy)


def _sandbox_unavailable_reason() -> str | None:
    from openprogram.host import sandbox

    return sandbox.unavailable_reason()


def _git_bash_temp_folder() -> str | None:
    from openprogram.host._platform import command_shell

    return command_shell.git_bash_temp_folder()


def _machine(machine_id: str):
    from openprogram.host import machines

    return machines.get_machine(machine_id)


def _project_machine(project):
    from openprogram.host import machines

    return machines.resolve_for_project(project)


def _environment_refusal(machine) -> str | None:
    from openprogram.host import machines

    return None if machines.usable_as_environment(machine) else machines._not_an_environment(machine)


def _remote_folder(machine, path: str) -> str | None:
    from openprogram.host.machines import remote

    return remote.resolve_folder(machine, path)


def _file_there(operation: str) -> Callable[..., Any]:
    from openprogram.host.machines import remote

    return {"inspect": remote.checkpoint_inspect, "apply": remote.checkpoint_apply}[operation]


def _command_runs(process_id: str) -> bool:
    from openprogram.host.processes.store import LIVE, ProcessStore

    with ProcessStore().held() as store:
        return (store.get(process_id) or {}).get("status") in LIVE


def _read_violation(path: str) -> str | None:
    from openprogram.host import sandbox

    return sandbox.validate_read_path(path)


def _git_host_request(*args: Any, **options: Any) -> tuple[int, dict[str, str], bytes]:
    from openprogram.host.security import git_host_http

    return git_host_http.request(*args, **options)


def _configured_http_post_json(
    url: str,
    *,
    configured_base_url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
) -> tuple[int, Any]:
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    origin = normalize_origin(configured_base_url)
    with safe_http.configured_safe_client(
        "provider.configured_api",
        configured_base_url,
        owner_exception=OwnerURLException(
            consumer="provider.configured_api",
            origin=origin,
        ),
        timeout=timeout,
        overall_timeout=max(timeout + 5.0, 35.0),
    ) as client:
        response = client.post(url, headers=headers, json=body, timeout=timeout)
        if response.status_code == 404:
            return 404, None
        response.raise_for_status()
        return response.status_code, response.json()


def _leave_folder(folder: str) -> None:
    from openprogram.host import project_commands

    project_commands.leave_folder(folder)


def _move_to_trash(moves: dict[str, str], *, owner: str, run: str, origin: dict[str, Any]) -> None:
    from openprogram.host._platform.disk_space import bytes_below
    from openprogram.host.sandbox import recoverable_delete as trash
    from openprogram.host.sandbox.trash_retention import Policy

    limit = Policy.from_settings().max_bytes
    if limit and sum(map(bytes_below, moves)) > limit / 2:
        raise OSError("the trash would soon remove them: together they take more than half of its size limit")
    scope = trash.TrashScope(owner, run, origin)
    root = trash.trash_base().joinpath(*scope.segments)
    try:
        for path, place in moves.items():
            trash.move_to_trash(path, trash_root=root, restore_to=place)
    finally:
        if root.is_dir():   # also for those that were moved before one could not be
            trash.write_origin(root, scope)


def _validate_web_bind_host(value: Any) -> str | None:
    from openprogram.host.security.backend_endpoint import OwnerAuthError, canonicalize_bind_host

    try:
        canonicalize_bind_host(str(value))
    except OwnerAuthError as exc:
        return tr(str(exc), "必须是主机名或 IP 地址，不含端口或 URL 语法")
    return None


def _validate_web_origins(value: Any) -> str | None:
    if not isinstance(value, list) or not all(isinstance(origin, str) for origin in value):
        return tr("must be a JSON list of Origin strings", "必须是由 Origin 组成的 JSON 列表")
    from openprogram.host.security.backend_endpoint import OwnerAuthError, canonicalize_origin

    for origin in value:
        try:
            canonicalize_origin(origin)
        except OwnerAuthError as exc:
            return tr(f"invalid Origin {origin!r}: {exc}",
                      f"Origin {origin!r} 无效：只能包含协议、主机和端口，并且 http 只能用于 localhost 或 IP 地址")
    return None


def _validate_outbound_url(value: Any) -> str | None:
    from openprogram.host.security import outbound_settings

    error = outbound_settings.validation_error(value)
    return error and tr(error, "出站 URL 安全配置无效")


def _normalize_outbound_url(value: Any) -> Any:
    from openprogram.host.security import outbound_settings

    return outbound_settings.normalized(value)


def _validate_network_domains(value: Any) -> str | None:
    from openprogram.host.sandbox import network_policy

    error = network_policy.validation_error(value)
    return error and tr(error, '必须是 null 或 JSON 对象，把域名（或 *.example.com）对应到 "allow" 或 "deny"，同一域名不能冲突')


def register() -> None:
    platform_facts.register(
        setting_value=_setting_value,
        sandbox_in_force=_sandbox_in_force,
        sandbox_unavailable_reason=_sandbox_unavailable_reason,
        git_bash_temp_folder=_git_bash_temp_folder,
    )
    state_facts.register(
        machine=_machine,
        project_machine=_project_machine,
        environment_refusal=_environment_refusal,
        remote_folder=_remote_folder,
        file_there=_file_there,
        read_violation=_read_violation,
        command_runs=_command_runs,
        git_host_request=_git_host_request,
        configured_http_post_json=_configured_http_post_json,
        leave_folder=_leave_folder,
        move_to_trash=_move_to_trash,
    )
    setting_rules.register("web.host", validate=_validate_web_bind_host)
    setting_rules.register("web.allowed_origins", validate=_validate_web_origins)
    setting_rules.register(
        "security.outbound_url",
        validate=_validate_outbound_url,
        normalize=_normalize_outbound_url,
    )
    setting_rules.register("sandbox.network_domains", validate=_validate_network_domains)


__all__ = ["register"]
