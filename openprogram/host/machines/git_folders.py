"""Git and ``gh`` for a folder on another machine.

:mod:`openprogram.state.worktree.folder_git` runs its commands in the shell it
is given; this module finds the shell of the machine that has the folder.
"""
from __future__ import annotations

import contextlib
from typing import Iterator


@contextlib.contextmanager
def where_folder_is(machine_id: str) -> Iterator[None]:
    """Run git where the folders of ``machine_id`` are: there when the machine keeps its own files
    (an SSH host, a WSL distribution), else on this computer, whose folders it mounts."""
    if not machine_id or machine_id == "local":
        yield
        return
    from openprogram.host._platform.language import Both
    from openprogram.host.machines import get_environment
    from openprogram.host.machines.remote import RefusedFS, RemoteFS
    from openprogram.state.worktree.folder_git import on_machine

    machine = get_environment(machine_id)
    if machine is not None and not machine.remote_files:
        yield
        return
    fs = RemoteFS(machine) if machine is not None else RefusedFS(
        Both(f"machine {machine_id!r} runs no commands", f"机器 {machine_id!r} 不能运行命令"))
    with on_machine(fs.run, machine_id):
        yield


__all__ = ["where_folder_is"]
