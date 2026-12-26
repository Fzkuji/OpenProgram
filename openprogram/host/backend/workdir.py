"""Resolve a one-shot shell location without changing worktree or process state."""
from __future__ import annotations

import ntpath
import os
import posixpath
import shlex
import stat


def prepare_command(
    command: str,
    workdir: str | None,
    *,
    backend_id: str,
    worktree: str | None,
) -> tuple[str, str | None, str | None]:
    """Return command, backend cwd, and reported starting directory.

    Omission preserves the backend's existing default, and so does an empty
    text: some models fill in every parameter they are offered. Explicit local paths
    are checked against the original workspace, never authorized by themselves.
    Remote paths are interpreted by the remote shell, not the host filesystem.
    """
    from openprogram.host import sandbox
    from openprogram.host._platform.filesystem import container_path, drive_path

    if workdir is None or workdir == "":
        if backend_id == "mesh" and worktree:
            # A peer starts a command in its own project folder and takes no absolute one.
            return _in_remote_folder(command, worktree), None, worktree
        reported = worktree or (os.getcwd() if backend_id == "local" else None)
        return command, worktree, reported
    if not isinstance(workdir, str) or not workdir.strip() or "\x00" in workdir:
        raise ValueError("workdir must be a non-empty path without NUL characters")

    if backend_id == "local":
        workdir = drive_path(workdir)
    drive, _ = ntpath.splitdrive(workdir)
    if backend_id == "local":
        # Reject drive-relative/root-relative Windows paths: their base depends
        # on ambient per-drive state rather than the bound workspace.
        if os.name == "nt" and (drive or workdir.startswith(("/", "\\"))):
            if not drive or not ntpath.isabs(workdir):
                raise ValueError("workdir must be workspace-relative or a full absolute path")
        base = os.path.realpath(worktree or os.getcwd())
        target = os.path.realpath(os.path.join(base, workdir))
        # Check before stat, and keep policy anchored to the original workspace.
        # In particular, passing workdir as cwd to validate_write_path would
        # grant the requested directory just because the model named it.
        violation = sandbox.validate_read_path(target)
        if violation:
            raise sandbox.SandboxPathDenied(violation)
        violation = sandbox.validate_write_path(target, cwd=base)
        if violation:
            raise sandbox.SandboxPathDenied(violation)
        if not stat.S_ISDIR(os.stat(target).st_mode):
            raise NotADirectoryError(f"workdir is not a directory: {target}")
        policy = sandbox.resolve_policy()
        if policy is not None:
            # The sandbox grants its starting cwd. Launch under the ORIGINAL
            # root and change directory INSIDE it, so even a symlink swap after
            # validation cannot turn the requested workdir into a new grant.
            reason = sandbox.command_sandbox_reason()
            if reason is None and not sandbox.confines(policy):
                return command, target, target  # Approved to run outside the sandbox.
            if reason is not None:
                if sandbox.runs_without_a_sandbox(policy):
                    # The command runs in the host shell with or without a
                    # workdir (host.backend.local), so there is no grant to
                    # guard; its result says that no sandbox held it.
                    return command, target, target
                raise sandbox.SandboxPathDenied(f"an explicit workdir needs the sandbox, which is unavailable here: {reason}")
            if sandbox.limits_writing_only():
                from openprogram.host._platform.command_shell import powershell_quoted
                return f"Set-Location -LiteralPath {powershell_quoted(target)} -ErrorAction Stop\n{command}", base, target
            shell_target = target
            if os.name == "nt":
                from openprogram.host._platform.environment import windows_path_to_wsl
                shell_target = windows_path_to_wsl(target)
            return f"cd {shlex.quote(shell_target)} || exit\n{command}", base, target
        return command, target, target

    if backend_id not in {"ssh", "wsl", "docker", "mesh"}:
        raise ValueError(f"backend {backend_id!r} does not support explicit workdir")
    # A host policy cannot authorize paths in another filesystem. Do not use
    # host realpath/stat, or silently disable sandboxing for a remote override.
    if sandbox.resolve_policy() is not None:
        raise sandbox.SandboxPathDenied("an explicit workdir on an SSH, WSL or Docker backend cannot be checked against the sandbox")
    if drive or "\\" in workdir:
        raise ValueError("SSH/WSL/Docker workdir must use a POSIX path")
    if posixpath.isabs(workdir):
        target = workdir
    elif backend_id == "docker" and worktree and ntpath.splitdrive(worktree)[0]:
        # A folder of this Windows computer, at the path the container has it mounted at.
        target = posixpath.join(container_path(worktree), workdir)
    elif worktree and posixpath.isabs(worktree) and "\\" not in worktree:
        # Preserve symlink/.. semantics for the remote filesystem.
        target = posixpath.join(worktree, workdir)
    else:
        raise ValueError("relative remote workdir requires an absolute POSIX worktree binding")
    # Run from the backend default and explicitly cd inside its filesystem.
    # This avoids Docker -w creating a missing directory.
    return _in_remote_folder(command, target), None, target


def _in_remote_folder(command: str, folder: str) -> str:
    # A failed cd stops ALL user commands, even a list such as 'first; second'.
    # Quote only the path; the original command remains a shell command, not a
    # path or host probe.
    return f"cd {shlex.quote(folder)} || exit\n{command}"
