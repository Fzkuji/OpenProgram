"""System service integration for the persistent worker.

macOS uses launchd (per-user LaunchAgents). Linux uses systemd
``--user`` units. Windows uses a least-privilege per-user scheduled task.

Public API:

    install()     — write the service file and load it
    uninstall()   — unload + remove the service file
    status()      — service-manager view (loaded? scheduled to run?)
    is_supported() — current platform has an implementation
    is_installed() — the service file is there: the worker starts at login
"""
from __future__ import annotations

import importlib

from openprogram.host._platform.language import tr


def _backend():
    from openprogram.host._platform.environment import worker_service_backend

    name = worker_service_backend()
    if name is None:
        return None
    return importlib.import_module(f".{name}", __name__)


def is_supported() -> bool:
    return _backend() is not None


def is_installed() -> bool:
    """Whether the worker starts at login, told from the service's own file."""
    backend = _backend()
    return backend is not None and backend.is_installed()


def install() -> int:
    backend = _backend()
    if backend is not None:
        # The service manager starts with a filtered environment. Capture keys
        # from the installing process before handing the profile to the worker.
        from openprogram.models.auth.store import get_store
        get_store()
        return backend.install()
    print(tr("openprogram worker install: no service adapter for this platform.",
             "openprogram worker install：不支持在此平台上安装为服务。"))
    print(tr("Use `openprogram worker start` to run the worker manually.", "请用 `openprogram worker start` 手动运行 Worker。"))
    return 1


def uninstall() -> int:
    backend = _backend()
    if backend is not None:
        return backend.uninstall()
    print(tr("openprogram worker uninstall: no service adapter for this platform.",
             "openprogram worker uninstall：不支持在此平台上安装为服务。"))
    return 1


def status() -> int:
    backend = _backend()
    if backend is not None:
        return backend.status()
    print(tr("openprogram worker service: no service adapter for this platform.",
             "openprogram Worker 服务：不支持在此平台上安装为服务。"))
    return 1


def _run_if_installed(action: str, *arguments) -> int | None:
    """Run a service-manager action when this backend owns the worker.

    ``None`` means no installed service claimed the command, so lifecycle can
    use its ordinary detached-process implementation.  A non-zero result is a
    real manager failure and must never silently fall back to a detached worker.
    """

    backend = _backend()
    method = getattr(backend, action, None) if backend is not None else None
    if method is None:
        return None
    return method(*arguments)


def start_if_installed() -> int | None:
    return _run_if_installed("start_if_installed")


def stop_if_installed() -> int | None:
    return _run_if_installed("stop_if_installed")


def restart_if_installed() -> int | None:
    return _run_if_installed("restart_if_installed")


def start_successor(predecessor: int) -> int | None:
    """Start the next worker beside ``predecessor`` (``operations/worker/handover.py``).

    Non-zero where the service manager runs the worker and cannot run two:
    the caller then stops the one and starts the other.
    """
    return _run_if_installed("start_successor", predecessor)


def runs_two_workers() -> bool:
    """Whether a worker and its successor can run at the same time here."""
    backend = _backend()
    return backend is None or not backend.is_installed() or hasattr(backend, "successor_running")


def cancel_successor(successor_job: str) -> int | None:
    """Unload the job of a successor that will not take over."""
    return _run_if_installed("cancel_successor", successor_job)


def stop_predecessor(successor_job: str) -> int | None:
    return _run_if_installed("stop_predecessor", successor_job)


def successor_running() -> bool:
    """Whether the job :func:`start_successor` loaded has a process."""
    return bool(_run_if_installed("successor_running"))
