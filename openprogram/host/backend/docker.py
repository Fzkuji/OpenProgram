"""Docker backend.

Two modes:

* **Conversation container** (``container=`` set): a Docker machine gives
  each conversation one long-lived container, its instance, started on
  first use and reused by every later command, so installed packages and
  background processes survive between calls. The conversation's folders
  are bind-mounted at their host paths, which keeps file tools and shell
  commands looking at the same files under the same names. When the
  folder set changes (a working folder was added), the container is
  recreated with the new mounts. Its labels name the machine, the
  conversation and this installation's state directory, so
  :func:`remove_containers` finds it after the machine or the
  conversation is gone, and never touches the containers of another
  installation (the stable and the dev instance share one Docker).
* **One-shot** (no ``container``): ``docker run --rm`` per call, for
  callers outside a conversation (CLI checks, tests).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import threading
from typing import Callable

from openprogram.host._platform.process_ownership import no_window_creation_flags
from openprogram.host.backend.base import Backend, RunResult, decode_maybe, running_on, spawned_on


_log = logging.getLogger(__name__)
_NOT_FOUND = ("docker CLI not on PATH — install Docker or pick another "
              "environment.")
MACHINE_LABEL = "openprogram.machine"
CONVERSATION_LABEL = "openprogram.conversation"
HOME_LABEL = "openprogram.home"
_ready: dict[str, str] = {}
_ready_lock = threading.Lock()
_container_locks: dict[str, threading.Lock] = {}
_WIN_DRIVE = re.compile(r"^([A-Za-z]):[\\/](.*)$")


def _lock_for(container: str) -> threading.Lock:
    with _ready_lock:
        lock = _container_locks.get(container)
        if lock is None:
            lock = _container_locks[container] = threading.Lock()
        return lock


def _container_path(host_path: str) -> str:
    """Map a Windows drive path like ``C:\\foo`` to a Linux container path ``/mnt/c/foo``."""
    match = _WIN_DRIVE.match(host_path)
    if not match:
        return host_path
    drive = match.group(1).lower()
    rest = match.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"


def _mount_hash(image: str, mounts: tuple[str, ...]) -> str:
    raw = json.dumps([image, sorted(mounts)]).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def home_label() -> str:
    """This installation, as its containers are labelled: a digest of its state directory."""
    from openprogram.state.paths import get_state_dir
    return hashlib.sha256(str(get_state_dir().resolve()).encode()).hexdigest()[:16]


def _gone(proc, container: str) -> bool:
    """``docker exec`` was refused because the container was removed or stopped since it was last seen.

    Only the daemon's own refusal counts, not a command that failed with those words in its output.
    """
    err = (proc.stderr or "").strip()
    if proc.returncode == 0 or not err.startswith("Error response from daemon:"):
        return False
    return f"No such container: {container}" in err or "is not running" in err.lower()


def _switched_off(machine_id: str) -> str | None:
    """Why no container may start for ``machine_id`` now, or None.

    Asked after the command is counted on the machine: the configuration is
    written before a removal waits for counted commands, so either the removal
    waits for this command or this sees the machine off, and a container is
    never created again for a machine that is off or gone.
    """
    if not machine_id:
        return None
    return _container_refusal(machine_id)


def _no_refusal(machine_id: str) -> str | None:
    return None


#: Why a machine's container may not start now (it was removed or switched
#: off). The backends know nothing of configured machines: ``host.machines``,
#: the only place a backend is bound to a machine, installs it when it loads.
_container_refusal: Callable[[str], str | None] = _no_refusal


def refuse_containers_with(refusal: Callable[[str], str | None]) -> None:
    """Have ``refusal(machine_id)`` say why a machine's container may not start."""
    global _container_refusal
    _container_refusal = refusal


class DockerBackend(Backend):
    backend_id = "docker"

    def __init__(self, image: str = "ubuntu:24.04", *,
                 container: str | None = None,
                 mounts: tuple[str, ...] = (),
                 labels: dict[str, str] | None = None) -> None:
        self.image = image
        self.container = container
        self.mounts = tuple(m for m in mounts if m)
        self.labels = dict(labels or {})

    @property
    def trash_dir(self) -> str | None:
        """The folder of this computer the conversation container keeps its
        trash in, mounted at its own path; a one-shot container has none."""
        if not self.container:
            return None
        from openprogram.host.sandbox.recoverable_delete import container_trash_dir
        return str(container_trash_dir(self.container))

    @property
    def mount_key(self) -> str:
        """What the container is created from: a change recreates it."""
        return _mount_hash(self.image, (*self.mounts, self.trash_dir or ""))

    # ---- session container ------------------------------------------------

    def _ensure_container(self) -> str | None:
        """Start (or adopt) the conversation's container. Returns an error text."""
        assert self.container
        trash = self.trash_dir
        want = self.mount_key
        with _lock_for(self.container):
            with _ready_lock:
                if _ready.get(self.container) == want:
                    return None
            flags = no_window_creation_flags()
            try:
                probe = subprocess.run(
                    ["docker", "inspect", "-f",
                     '{{.State.Running}} {{index .Config.Labels "openprogram.mounts"}}',
                     self.container],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=30, creationflags=flags,
                )
            except FileNotFoundError:
                return _NOT_FOUND
            except subprocess.TimeoutExpired:
                return "docker did not answer within 30s"
            running, _, label = probe.stdout.strip().partition(" ")
            if probe.returncode == 0 and label != want:
                subprocess.run(["docker", "rm", "-f", self.container],
                               capture_output=True, timeout=60, creationflags=flags)
                probe = subprocess.CompletedProcess(probe.args, 1, "", "")
            if probe.returncode == 0 and running != "true":
                started = subprocess.run(
                    ["docker", "start", self.container],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=60, creationflags=flags,
                )
                if started.returncode != 0:
                    return f"docker start failed: {started.stderr.strip()}"
            elif probe.returncode != 0:
                argv = ["docker", "run", "-d", "--init", "--name", self.container,
                        "--label", f"openprogram.mounts={want}", "--label", f"{HOME_LABEL}={home_label()}"]
                for key, value in self.labels.items():
                    argv += ["--label", f"{key}={value}"]
                for path in self.mounts:
                    argv += ["-v", f"{path}:{_container_path(path)}"]
                if trash:
                    # Made here first, so Docker does not create it as root.
                    os.makedirs(trash, exist_ok=True)
                    argv += ["-v", f"{trash}:{_container_path(trash)}"]
                if self.mounts:
                    argv += ["-w", _container_path(self.mounts[0])]
                argv += [self.image, "tail", "-f", "/dev/null"]
                try:
                    created = subprocess.run(
                        argv, capture_output=True, text=True,
                        encoding="utf-8", errors="replace",
                        timeout=600, creationflags=flags,
                    )
                except subprocess.TimeoutExpired:
                    return "docker run timed out (image pull may still be running)"
                if created.returncode != 0:
                    return f"docker run failed: {created.stderr.strip()}"
            with _ready_lock:
                _ready[self.container] = want
            return None

    def _argv(self, command: str, cwd: str | None = None) -> list[str]:
        if self.container:
            # While agent work is bound, deletions in the container go to its
            # trash (``host.sandbox.remote_delete``).
            from openprogram.host.sandbox import remote_delete
            command = remote_delete.wrap(command, shlex.quote(self.trash_dir or ""),
                                         origin={"machine": self.machine_id, "container": self.container,
                                                 "mounts": list(self.mounts)})
            argv = ["docker", "exec", "-i"]
            if cwd:
                argv += ["-w", cwd]
            return argv + [self.container, "sh", "-c", command]
        argv = ["docker", "run", "--rm", "-i"]
        if cwd:
            argv += ["-w", cwd]
        argv += [self.image, "sh", "-c", command]
        return argv

    def run(self, command: str, timeout: float,
            cwd: str | None = None) -> RunResult:
        with running_on(self.machine_id):
            return self._run(command, timeout, cwd)

    def _exec(self, command: str, timeout: float, cwd: str | None):
        return subprocess.run(
            self._argv(command, _container_path(cwd) if cwd else cwd),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=no_window_creation_flags(),
        )

    def _run(self, command: str, timeout: float, cwd: str | None) -> RunResult:
        if self.container:
            error = _switched_off(self.machine_id) or self._ensure_container()
            if error:
                return RunResult(exit_code=127 if error == _NOT_FOUND else 1,
                                 stdout="", stderr=error)
        try:
            proc = self._exec(command, timeout, cwd)
            if self.container and _gone(proc, self.container):
                # Removed or stopped since it was last seen (by cleanup, by hand, by a Docker restart):
                # forget it and start it again once, unless a removal of its machine took it.
                with _ready_lock:
                    _ready.pop(self.container, None)
                error = _switched_off(self.machine_id) or self._ensure_container()
                if error:
                    return RunResult(exit_code=127 if error == _NOT_FOUND else 1, stdout="", stderr=error)
                proc = self._exec(command, timeout, cwd)
            return RunResult(proc.returncode, proc.stdout, proc.stderr)
        except subprocess.TimeoutExpired as e:
            return RunResult(
                exit_code=-1,
                stdout=decode_maybe(e.stdout),
                stderr=decode_maybe(e.stderr),
                timed_out=True,
            )
        except FileNotFoundError:
            return RunResult(exit_code=127, stdout="", stderr=_NOT_FOUND)

    def spawn_spec(self, command: str, cwd: str | None = None) -> dict:
        if self.container:
            # No exec result comes back to recover from, so the cache is not trusted: the container may
            # have been stopped or removed since it was last seen.
            with _ready_lock:
                _ready.pop(self.container, None)
            # Counted while the container is made, so a removal of the machine waits for it.
            with running_on(self.machine_id):
                error = _switched_off(self.machine_id) or self._ensure_container()
            if error:
                raise RuntimeError(error)
        return {"args": self._argv(command, cwd)}

    def spawn(self, command: str,
              cwd: str | None = None) -> subprocess.Popen:
        # A one-shot container is torn down with its client (--rm); a
        # session container keeps running and only this exec ends.
        return spawned_on(self.machine_id, subprocess.Popen(
            **self.spawn_spec(command, cwd=_container_path(cwd) if cwd else cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=no_window_creation_flags(),
        ))


def remove_containers(*, machine: str | None = None,
                      conversation: str | None = None) -> None:
    """Remove this installation's containers labelled with ``machine`` and/or ``conversation``.

    Found by label, not by the machines configured now, so the containers
    of a machine that was deleted or switched off go too. Another
    installation's containers carry another home label and stay. Best
    effort: no Docker on this computer means there is nothing to remove.
    """
    filters = []
    if machine:
        filters += ["--filter", f"label={MACHINE_LABEL}={machine}"]
    if conversation:
        filters += ["--filter", f"label={CONVERSATION_LABEL}={conversation}"]
    if not filters:
        return
    filters += ["--filter", f"label={HOME_LABEL}={home_label()}"]
    flags = no_window_creation_flags()
    try:
        listed = subprocess.run(
            ["docker", "ps", "-aq", *filters],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=flags,
        )
    except Exception:
        return
    ids = listed.stdout.split() if listed.returncode == 0 else []
    if not ids:
        return
    try:
        subprocess.run(
            ["docker", "rm", "-f", *ids],
            capture_output=True, timeout=120, creationflags=flags,
        )
    except Exception:
        _log.debug("removing containers %s failed", ids, exc_info=True)
    with _ready_lock:
        # After the removal, so an inspect that raced it is forgotten too; a command that still finds its
        # container gone starts it again (``run``).
        _ready.clear()
