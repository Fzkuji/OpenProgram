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
  installation (two profiles share one Docker).
* **One-shot** (no ``container``): ``docker run --rm`` per call, for
  callers outside a conversation (CLI checks, tests).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shlex
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from openprogram.host._platform.filesystem import container_path as _container_path
from openprogram.host._platform.process_ownership import no_window_creation_flags
from openprogram.host.backend.base import (
    Backend, RunResult, decode_maybe, long_command, run_client, running_on, spawned_on, write_script,
)


_log = logging.getLogger(__name__)
_NOT_FOUND = ("docker CLI not on PATH — install Docker or pick another "
              "environment.")
MACHINE_LABEL = "openprogram.machine"
CONVERSATION_LABEL = "openprogram.conversation"
HOME_LABEL = "openprogram.home"
_ready: dict[str, str] = {}
_last_used: dict[str, float] = {}
_ready_lock = threading.Lock()
_container_locks: dict[str, threading.Lock] = {}


def _lock_for(container: str) -> threading.Lock:
    with _ready_lock:
        lock = _container_locks.get(container)
        if lock is None:
            lock = _container_locks[container] = threading.Lock()
        return lock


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
                 labels: dict[str, str] | None = None,
                 network: bool = True,
                 hardened: bool = False,
                 memory_mb: int | None = None,
                 cpus: float | None = None,
                 read_only: bool = False,
                 tmpfs_mb: int | None = None,
                 allowed_domains: dict[str, str] | None = None,
                 publish_ports: tuple[tuple[int, int | None], ...] = (),
                 egress_proxy_url: str | None = None,
                 allowed_ports: tuple[int, ...] = (80, 443),
                 workspace_id: str | None = None,
                 org_id: str | None = None,
                 project_id: str | None = None,
                 inject_vault_secrets: bool = True) -> None:
        from openprogram.host.sandbox.network_policy import parse_domains

        self.image = image
        self.container = container
        self.mounts = tuple(m for m in mounts if m)
        self.labels = dict(labels or {})
        self.network = bool(network)
        self.hardened = bool(hardened)
        self.memory_mb = int(memory_mb) if memory_mb is not None else None
        self.cpus = float(cpus) if cpus is not None else None
        self.read_only = bool(read_only)
        self.tmpfs_mb = int(tmpfs_mb) if tmpfs_mb is not None else None
        self.allowed_domains = parse_domains(allowed_domains)
        normalized_ports: list[tuple[int, int | None]] = []
        for cport_raw, hport_raw in (publish_ports or ()):
            cport = int(cport_raw)
            if cport <= 0 or cport > 65535:
                raise ValueError("container_port must be 1..65535")
            hport: int | None = None
            if hport_raw is not None:
                hport = int(hport_raw)
                if hport <= 0 or hport > 65535:
                    raise ValueError("host_port must be 1..65535")
            normalized_ports.append((cport, hport))
        self.publish_ports = tuple(normalized_ports)
        self.egress_proxy_url = str(egress_proxy_url).strip() if egress_proxy_url else None
        self.allowed_ports = tuple(int(p) for p in (allowed_ports or (80, 443)) if 1 <= int(p) <= 65535)
        self.workspace_id = str(workspace_id).strip() if workspace_id else None
        self.org_id = str(org_id).strip() if org_id else None
        self.project_id = str(project_id).strip() if project_id else None
        self.inject_vault_secrets = bool(inject_vault_secrets)
        self._managed_proxy: Any = None

    def _ensure_managed_egress_proxy(self) -> None:
        if not self.network or self.allowed_domains is None or self.egress_proxy_url:
            return
        from openprogram.host.sandbox.network_runner import ManagedEgressProxy

        if self._managed_proxy is None:
            self._managed_proxy = ManagedEgressProxy(
                self.allowed_domains,
                bind_host="0.0.0.0" if sys.platform.startswith("linux") else "127.0.0.1",  # noqa: S104 - Linux container bridge needs host bind
                advertise_host="host.docker.internal",
                allowed_ports=self.allowed_ports,
            )
        self.egress_proxy_url = self._managed_proxy.start()

    def _exec_egress_env(self) -> dict[str, str]:
        if not self.network or not self.egress_proxy_url:
            return {}
        return {
            "HTTP_PROXY": self.egress_proxy_url,
            "HTTPS_PROXY": self.egress_proxy_url,
            "ALL_PROXY": self.egress_proxy_url,
            "NO_PROXY": "localhost,127.0.0.1",
            "http_proxy": self.egress_proxy_url,
            "https_proxy": self.egress_proxy_url,
            "all_proxy": self.egress_proxy_url,
            "no_proxy": "localhost,127.0.0.1",
        }

    def close(self) -> None:
        proxy = self._managed_proxy
        self._managed_proxy = None
        if proxy is not None:
            proxy.stop()

    def _resolve_injected_env(self) -> dict[str, str]:
        if not self.inject_vault_secrets or not (self.org_id or self.workspace_id or self.project_id):
            return {}
        from openprogram.state.secrets.vault import get_secret_vault

        return get_secret_vault().resolve_env(
            org_id=self.org_id,
            workspace_id=self.workspace_id,
            project_id=self.project_id,
        )

    def _port_flags(self) -> list[str]:
        flags: list[str] = []
        for cport, hport in self.publish_ports:
            spec = f"127.0.0.1:{hport}:{cport}" if hport is not None else f"127.0.0.1::{cport}"
            flags += ["--publish", spec]
        return flags

    def _egress_flags(self) -> list[str]:
        if not self.network:
            return []
        flags: list[str] = []
        if self.egress_proxy_url:
            flags += [
                "-e", f"HTTP_PROXY={self.egress_proxy_url}",
                "-e", f"HTTPS_PROXY={self.egress_proxy_url}",
                "-e", f"ALL_PROXY={self.egress_proxy_url}",
                "-e", "NO_PROXY=localhost,127.0.0.1",
                "-e", f"http_proxy={self.egress_proxy_url}",
                "-e", f"https_proxy={self.egress_proxy_url}",
                "-e", f"all_proxy={self.egress_proxy_url}",
                "-e", "no_proxy=localhost,127.0.0.1",
            ]
        if (
            (self.egress_proxy_url and "host.docker.internal" in self.egress_proxy_url.lower())
            or self.allowed_domains is not None
        ):
            flags += ["--add-host", "host.docker.internal:host-gateway"]
        return flags

    def _hardening_flags(self) -> list[str]:
        flags = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--pids-limit", "512"]
        if not self.network:
            flags += ["--network", "none"]
        return flags

    def _resource_flags(self) -> list[str]:
        flags: list[str] = []
        mem = self.memory_mb
        if mem is None:
            raw_mem = os.environ.get("OPENPROGRAM_DOCKER_MEMORY_MB", "").strip()
            if raw_mem:
                try:
                    mem = int(raw_mem)
                except ValueError:
                    mem = None
        if mem is not None and mem > 0:
            flags += ["--memory", f"{int(mem)}m"]
        cpus = self.cpus
        if cpus is None:
            raw_cpus = os.environ.get("OPENPROGRAM_DOCKER_CPUS", "").strip()
            if raw_cpus:
                try:
                    cpus = float(raw_cpus)
                except ValueError:
                    cpus = None
        if cpus is not None and math.isfinite(float(cpus)) and cpus > 0:
            flags += ["--cpus", f"{float(cpus):g}"]
        ro = self.read_only or (os.environ.get("OPENPROGRAM_DOCKER_READ_ONLY", "").strip().lower() in {"1", "true", "yes"})
        if ro:
            flags.append("--read-only")
        tmpfs = self.tmpfs_mb
        if tmpfs is None:
            raw_tmpfs = os.environ.get("OPENPROGRAM_DOCKER_TMPFS_MB", "").strip()
            if raw_tmpfs:
                try:
                    tmpfs = int(raw_tmpfs)
                except ValueError:
                    tmpfs = None
        if tmpfs is not None and tmpfs > 0:
            flags += ["--tmpfs", f"/tmp:rw,noexec,nosuid,size={int(tmpfs)}m"]
        return flags

    @property
    def trash_dir(self) -> str | None:
        """The folder of this computer the conversation container keeps its
        trash in, mounted at :func:`_container_path` of it; a one-shot
        container has none."""
        if not self.container:
            return None
        from openprogram.host.sandbox.recoverable_delete import container_trash_dir
        return str(container_trash_dir(self.container))

    @property
    def mount_key(self) -> str:
        """What the container is created from: a change recreates it."""
        extra: list[str] = [
            f"hardened={int(self.hardened)}",
            f"network={int(self.network)}",
        ]
        if self.memory_mb is not None:
            extra.append(f"mem={self.memory_mb}")
        if self.cpus is not None:
            extra.append(f"cpus={self.cpus:g}")
        if self.read_only:
            extra.append("ro=1")
        if self.tmpfs_mb is not None:
            extra.append(f"tmpfs={self.tmpfs_mb}")
        if self.publish_ports:
            flags_ports = self.publish_ports
            extra.append(f"ports={flags_ports}")
        if self.allowed_domains is not None:
            extra.append(f"domains={self.allowed_domains}")
        if self.egress_proxy_url:
            extra.append(f"proxy={self.egress_proxy_url}")
        return _mount_hash(
            self.image,
            (*self.mounts, self.trash_dir or "", *extra),
        )

    def host_folder(self, folder: str | None) -> str | None:
        """The mounted folder of this computer that holds ``folder``, else the first one: a command
        started anywhere in the container can write into it. A one-shot container mounts none."""
        if not self.container or not self.mounts:
            return None
        inside = _container_path(folder) if folder else ""
        for path in self.mounts:
            mounted = _container_path(path).rstrip("/")
            if inside == mounted or inside.startswith(f"{mounted}/"):
                here = os.path.normpath(os.path.join(path, *inside[len(mounted):].split("/")))
                return here if os.path.isdir(here) else path
        return self.mounts[0]

    # ---- session container ------------------------------------------------

    def _ensure_container(self) -> str | None:
        """Start (or adopt) the conversation's container. Returns an error text."""
        assert self.container
        self._ensure_managed_egress_proxy()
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
                        *self._hardening_flags(),
                        *self._resource_flags(),
                        *self._port_flags(),
                        *self._egress_flags(),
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
                _last_used[self.container] = time.time()
            return None

    def _argv(
        self,
        command: str,
        cwd: str | None = None,
        *,
        env_keys: tuple[str, ...] = (),
    ) -> list[str]:
        env_flags: list[str] = []
        for k in env_keys:
            env_flags += ["-e", k]
        if self.container:
            # While agent work is bound, deletions in the container go to its
            # trash (``host.sandbox.remote_delete``).
            from openprogram.host.sandbox import remote_delete
            command = remote_delete.wrap(command, shlex.quote(_container_path(self.trash_dir or "")),
                                         origin={"machine": self.machine_id, "container": self.container,
                                                 "mounts": list(self.mounts)})
            argv = ["docker", "exec", "-i", *env_flags]
            if cwd:
                argv += ["-w", cwd]
            return argv + [self.container, "sh", "-c", command]
        self._ensure_managed_egress_proxy()
        argv = ["docker", "run", "--rm", "-i"]
        if self.hardened or not self.network:
            argv += self._hardening_flags()
        argv += self._resource_flags()
        argv += self._port_flags()
        argv += self._egress_flags()
        argv += env_flags
        if cwd:
            argv += ["-w", cwd]
        argv += [self.image, "sh", "-c", command]
        return argv

    def run(self, command: str, timeout: float,
            cwd: str | None = None) -> RunResult:
        injected = self._resolve_injected_env()
        with running_on(self.machine_id):
            if self.container:
                with _ready_lock:
                    _last_used[self.container] = time.time()
            res = self._run(command, timeout, cwd, injected=injected)
        redact_secrets: dict[str, str] = dict(injected)
        if self._managed_proxy is not None:
            redact_secrets["OP_PROXY_TOKEN"] = self._managed_proxy.token
            if self.egress_proxy_url:
                redact_secrets["OP_PROXY_URL"] = self.egress_proxy_url
        if not redact_secrets:
            return res
        from openprogram.state.secrets.removal import active_secret_redaction_scope, remove_secrets

        with active_secret_redaction_scope(redact_secrets):
            return RunResult(
                exit_code=res.exit_code,
                stdout=remove_secrets(res.stdout),
                stderr=remove_secrets(res.stderr),
                timed_out=res.timed_out,
            )

    def _exec(
        self,
        command: str,
        timeout: float,
        cwd: str | None,
        *,
        injected: dict[str, str] | None = None,
    ):
        env_map = dict(self._exec_egress_env() if self.container else {})
        if injected:
            env_map.update(injected)
        sub_env = {**os.environ, **env_map} if env_map else None
        return run_client(
            *long_command(self._argv(command, _container_path(cwd) if cwd else cwd,
                                     env_keys=tuple(sorted(env_map)))),
            timeout=timeout, creationflags=no_window_creation_flags(),
            env=sub_env,
        )

    def _run(
        self,
        command: str,
        timeout: float,
        cwd: str | None,
        *,
        injected: dict[str, str] | None = None,
    ) -> RunResult:
        if self.container:
            error = _switched_off(self.machine_id) or self._ensure_container()
            if error:
                return RunResult(exit_code=127 if error == _NOT_FOUND else 1,
                                 stdout="", stderr=error)
        try:
            proc = self._exec(command, timeout, cwd, injected=injected)
            if self.container and _gone(proc, self.container):
                # Removed or stopped since it was last seen (by cleanup, by hand, by a Docker restart):
                # forget it and start it again once, unless a removal of its machine took it.
                with _ready_lock:
                    _ready.pop(self.container, None)
                error = _switched_off(self.machine_id) or self._ensure_container()
                if error:
                    return RunResult(exit_code=127 if error == _NOT_FOUND else 1, stdout="", stderr=error)
                proc = self._exec(command, timeout, cwd, injected=injected)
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
            with _ready_lock:
                _last_used[self.container] = time.time()
        argv, script = long_command(self._argv(command, cwd))
        return {"args": argv} if script is None else {"args": argv, "_stdin": script.decode("utf-8")}

    def spawn(self, command: str,
              cwd: str | None = None) -> subprocess.Popen:
        # A one-shot container is torn down with its client (--rm); a
        # session container keeps running and only this exec ends.
        spec = self.spawn_spec(command, cwd=_container_path(cwd) if cwd else cwd)
        script = spec.pop("_stdin", None)
        return write_script(spawned_on(self.machine_id, subprocess.Popen(
            **spec,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=no_window_creation_flags(),
        )), script)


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
        _last_used.clear()


def _parse_docker_timestamp(raw: str) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    from datetime import datetime, timezone

    cleaned = raw.strip()
    if " +0000" in cleaned:
        cleaned = cleaned.split(" +0000", 1)[0]
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(cleaned[:19], fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return None


def reap_idle_containers(
    *,
    idle_seconds: float = 1800.0,
    now: float | None = None,
    runner: Callable[..., Any] | None = None,
) -> list[str]:
    """Remove this installation's containers that have been idle longer than ``idle_seconds``."""
    cutoff_s = max(0.0, float(idle_seconds))
    current_ts = time.time() if now is None else float(now)
    run_cmd = runner or subprocess.run
    flags = no_window_creation_flags()
    try:
        listed = run_cmd(
            [
                "docker", "ps", "-a",
                "--filter", f"label={HOME_LABEL}={home_label()}",
                "--format", "{{.ID}}\t{{.Names}}\t{{.CreatedAt}}",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=flags,
        )
    except Exception:
        return []
    if getattr(listed, "returncode", 1) != 0:
        return []
    stale_ids: list[str] = []
    stale_names: list[str] = []
    with _ready_lock:
        last_used_snap = dict(_last_used)
    for line in (getattr(listed, "stdout", "") or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        cid = parts[0].strip()
        cname = parts[1].strip()
        created_raw = parts[2].strip() if len(parts) > 2 else ""
        if not cid:
            continue
        last_active = last_used_snap.get(cname) or last_used_snap.get(cid)
        if last_active is None:
            last_active = _parse_docker_timestamp(created_raw)
        if last_active is not None and (current_ts - last_active) >= cutoff_s:
            stale_ids.append(cid)
            stale_names.append(cname or cid)
    if not stale_ids:
        return []
    try:
        rm = run_cmd(
            ["docker", "rm", "-f", *stale_ids],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=flags,
        )
        if getattr(rm, "returncode", 1) != 0:
            return []
    except Exception:
        return []
    with _ready_lock:
        for name in stale_names + stale_ids:
            _ready.pop(name, None)
            _last_used.pop(name, None)
    return stale_names


def end_idle() -> list[str]:
    """Remove the containers unused for their time. Memory being short does not shorten it: one may hold its
    conversation's files."""
    return reap_idle_containers()
