"""A project on a machine whose client (``wsl.exe`` or ``ssh``) is a stand-in over this computer's POSIX shell.

``set_up`` configures the machine ``box`` with a home folder and the project ``my app`` in it. Every command
runs with the real shell, so what is tested is the command and its answer. Nothing leaves this computer.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openprogram.host import machines
from openprogram.host.backend import ssh, wsl
from openprogram.host.machines import here, kinds, shells, status
from openprogram.state.store.project import project_store as projects

DISTRO = "Ubuntu-24.04"
KINDS = ("wsl", "ssh")


def shell_folder() -> str | None:
    """Where this computer's POSIX shell is, or None without one."""
    if os.name != "nt":
        found = shutil.which("sh")
        return str(Path(found).parent) if found else None
    from openprogram.host._platform.command_shell import host_shell
    profile = host_shell()
    if profile.kind != "git-bash":
        return None
    folder = Path(profile.path).parent
    # The programs of ``bin`` start those of ``usr/bin`` with Git's own folders first in ``PATH``.
    behind = folder.parent / "usr" / "bin"
    return str(behind if (behind / "sh.exe").exists() else folder)


def client(kind: str, home: Path, up: bool = True) -> list[str]:
    return [sys.executable, str(Path(__file__).with_name(f"fake_{kind}.py")), str(home), "1" if up else "0",
            str(shell_folder())]


def _git_with_posix_paths(home: Path) -> None:
    """Git for Windows prints ``C:/x`` where the machine's Git prints ``/c/x``."""
    git = Path(str(shutil.which("git"))).as_posix()
    script = home / "bin" / "git"
    script.parent.mkdir()
    script.write_bytes(f"""#!/bin/bash
case " $* " in
  *" rev-parse "*|*" worktree list "*) "{git}" "$@" | sed -E 's#(^|worktree )([A-Za-z]):/#\\1/\\L\\2/#'; exit ${{PIPESTATUS[0]}};;
esac
exec "{git}" "$@"
""".encode())


def set_up(kind: str, tmp_path: Path, monkeypatch) -> SimpleNamespace:
    """The machine ``box`` of this kind. ``state.up`` False makes it unreachable."""
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    os.chmod(config, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: config)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: config)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)
    monkeypatch.setattr(here, "own_names", lambda: {"studio"})
    monkeypatch.setattr(here, "_resolve", lambda name: set())
    monkeypatch.setattr(status, "_check", lambda machine: None)
    monkeypatch.setitem(kinds._kinds, "wsl", shells.WSL)
    monkeypatch.setattr(wsl, "distributions", lambda: [DISTRO])
    home, state = tmp_path / "linux-home", SimpleNamespace(up=True)
    folder = home / "my app"
    folder.mkdir(parents=True)
    monkeypatch.setattr({"wsl": wsl, "ssh": ssh}[kind], "client", lambda: client(kind, home, state.up))
    if os.name == "nt":
        _git_with_posix_paths(home)
    connection = {"wsl": {"kind": "wsl", "distro": DISTRO}, "ssh": {"kind": "ssh", "target": "me@devbox"}}[kind]
    machines.save_machine({"id": "box", "name": "The box", "connection": connection})
    project = projects.resolve_project("my app", machine_id="box")
    monkeypatch.setattr(projects, "project_for_session", lambda session_id: project)
    return SimpleNamespace(method=kind, home=home, folder=folder, tmp=tmp_path, state=state, project=project,
                           machine=lambda: machines.get_machine("box"))


def use_tool(fs, name: str, *sections: str, **arguments) -> str:
    """What a tool that changes files answers in a conversation whose files ``fs`` reaches. ``sections`` are those of a patch."""
    from openprogram.programs._host.runtime import get
    from openprogram.programs.tools.files import _remote

    if sections:
        arguments["patch"] = "\n".join(["*** Begin Patch", *sections, "*** End Patch"])
    with mock.patch.object(_remote, "remote_target", lambda: fs):
        result = asyncio.run(get(name).execute("call", arguments, None, None))
    return "".join(getattr(part, "text", "") for part in result.content)
