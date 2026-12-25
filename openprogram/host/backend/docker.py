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
import math
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import uuid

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
                 egress_evaluator: Any | None = None,
                 internal_network: str | None = None,
                 strict_egress: bool = False,
                 workspace_id: str | None = None,
                 org_id: str | None = None,
                 project_id: str | None = None,
                 use_warm_pool: bool = False,
                 inject_vault_secrets: bool = True,
                 secret_env: dict[str, str] | None = None,
                 proxy_bind_host: str | None = None,
                 proxy_advertise_host: str = "host.docker.internal",
                 credential_table: Any | None = None,
                 gpu_count: int | str | None = None,
                 gpu_type: str | None = None,
                 volume_mounts: tuple[tuple[str, str, bool], ...] = ()) -> None:
        from openprogram.host.sandbox.network_policy import parse_domains

        self.image = image
        self.container = container
        self.mounts = tuple(m for m in mounts if m)
        self.volume_mounts = tuple(
            (str(hp), str(mp).lstrip("/"), bool(ro))
            for hp, mp, ro in (volume_mounts or ())
            if hp and mp
        )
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
        self.egress_evaluator = egress_evaluator
        self.internal_network = (
            str(internal_network).strip()
            if isinstance(internal_network, str) and internal_network.strip()
            else None
        )
        self.strict_egress = bool(strict_egress)
        self.workspace_id = str(workspace_id).strip() if workspace_id else None
        self.org_id = str(org_id).strip() if org_id else None
        self.project_id = str(project_id).strip() if project_id else None
        self.use_warm_pool = bool(use_warm_pool)
        self.inject_vault_secrets = bool(inject_vault_secrets)
        self.secret_env = {str(k): str(v) for k, v in (secret_env or {}).items()}
        default_bind = "0.0.0.0" if sys.platform.startswith("linux") else "127.0.0.1"  # noqa: S104 - Linux container bridge needs host bind
        self.proxy_bind_host = str(proxy_bind_host or default_bind)
        self.proxy_advertise_host = str(proxy_advertise_host or "host.docker.internal")
        self.credential_table = credential_table
        self._managed_proxy: Any = None
        self.forked_from_snapshot: str | None = None
        if isinstance(gpu_count, str) and gpu_count.strip().lower() == "all":
            self.gpu_count: int | str | None = "all"
        elif gpu_count is not None:
            if isinstance(gpu_count, bool) or not isinstance(gpu_count, int) or gpu_count < 0 or gpu_count > 64:
                raise ValueError("gpu_count must be an integer between 0 and 64 or 'all'")
            self.gpu_count = gpu_count
        else:
            self.gpu_count = None
        clean_gtype = str(gpu_type).strip() if isinstance(gpu_type, str) and gpu_type.strip() else None
        if clean_gtype is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", clean_gtype):
            raise ValueError(f"invalid gpu_type: {gpu_type!r}")
        self.gpu_type = clean_gtype

    @property
    def _warm_pool_config_key(self) -> str:
        extra = [
            f"hardened={int(self.hardened)}",
            f"network={int(self.network)}",
            f"netname={self._resolved_internal_network() or ''}",
            f"ports={self.allowed_ports}",
            f"mem={self.memory_mb}",
            f"cpus={self.cpus}",
            f"ro={int(self.read_only)}",
            f"tmpfs={self.tmpfs_mb}",
            f"gpu={self.gpu_count}:{self.gpu_type or ''}",
            f"vol_mounts={self.volume_mounts}",
            f"domains={self.allowed_domains}",
        ]
        return _mount_hash(self.image, extra)

    @property
    def warm_pool_profile_key(self) -> str:
        """Tenant-isolated warm pool profile key across org/workspace/project/image/config."""
        return (
            f"{self.org_id or 'default'}:{self.workspace_id or 'default'}:"
            f"{self.project_id or 'default'}:{self.image}:{self._warm_pool_config_key}"
        )

    def _resolved_internal_network(self) -> str | None:
        if not self.network:
            return None
        candidate: str | None = None
        if self.internal_network:
            candidate = str(self.internal_network).strip()
        elif self.strict_egress and self.allowed_domains is not None:
            candidate = os.environ.get("OPENPROGRAM_DOCKER_INTERNAL_NETWORK", "").strip() or "op-egress-internal"
        if not candidate:
            return None
        lowered = candidate.lower()
        if lowered in {"host", "bridge", "none", "default"} or lowered.startswith("container:"):
            raise ValueError(f"forbidden Docker internal network name: {candidate!r}")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", candidate):
            raise ValueError(f"invalid Docker internal network name: {candidate!r}")
        return candidate

    def _ensure_internal_network(self, *, runner: Callable[..., Any] | None = None) -> str | None:
        net_name = self._resolved_internal_network()
        if not net_name:
            return None
        run_cmd = runner or subprocess.run
        flags = no_window_creation_flags()
        try:
            inspect_proc = run_cmd(
                ["docker", "network", "inspect", net_name],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, creationflags=flags,
            )
        except FileNotFoundError:
            return _NOT_FOUND
        except subprocess.TimeoutExpired:
            return "docker network inspect timed out"
        if getattr(inspect_proc, "returncode", 1) == 0:
            return None
        try:
            created = run_cmd(
                [
                    "docker", "network", "create", "--internal",
                    "-o", "com.docker.network.bridge.enable_icc=false",
                    "--label", f"{HOME_LABEL}={home_label()}",
                    net_name,
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, creationflags=flags,
            )
        except FileNotFoundError:
            return _NOT_FOUND
        except subprocess.TimeoutExpired:
            return "docker network create timed out"
        if getattr(created, "returncode", 1) != 0:
            return f"docker network create failed: {(getattr(created, 'stderr', '') or '').strip()}"
        return None

    def _ensure_managed_egress_proxy(self) -> None:
        if not self.network or (self.allowed_domains is None and self.credential_table is None) or self.egress_proxy_url:
            return
        from openprogram.host.sandbox.network_runner import ManagedEgressProxy

        if self._managed_proxy is None:
            self._managed_proxy = ManagedEgressProxy(
                self.allowed_domains,
                bind_host=self.proxy_bind_host,
                advertise_host=self.proxy_advertise_host,
                allowed_ports=self.allowed_ports,
                evaluator=self.egress_evaluator,
                credential_table=self.credential_table,
            )
        self.egress_proxy_url = self._managed_proxy.start()

    def _exec_egress_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        if self.network and self.egress_proxy_url:
            env.update({
                "HTTP_PROXY": self.egress_proxy_url,
                "HTTPS_PROXY": self.egress_proxy_url,
                "ALL_PROXY": self.egress_proxy_url,
                "NO_PROXY": "localhost,127.0.0.1",
                "http_proxy": self.egress_proxy_url,
                "https_proxy": self.egress_proxy_url,
                "all_proxy": self.egress_proxy_url,
                "no_proxy": "localhost,127.0.0.1",
            })
        if self.credential_table is not None:
            env.update(self.credential_table.placeholder_env())
        return env

    def close(self) -> None:
        proxy = self._managed_proxy
        self._managed_proxy = None
        if proxy is not None:
            proxy.stop()

    def release_to_pool(self) -> bool:
        """Return an active persistent container to the tenant-partitioned warm pool."""
        if not self.container or not self.use_warm_pool:
            return False
        return get_docker_warm_pool().release(self.warm_pool_profile_key, self.container)

    def _resolve_injected_env(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        if self.inject_vault_secrets and (self.org_id or self.workspace_id or self.project_id):
            from openprogram.state.secrets.vault import get_secret_vault

            merged.update(
                get_secret_vault().resolve_env(
                    org_id=self.org_id,
                    workspace_id=self.workspace_id,
                    project_id=self.project_id,
                )
            )
        merged.update(self.secret_env)
        return merged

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

    def check_egress_domain(self, host: str) -> bool:
        """Return whether ``host`` is allowed under configured container egress domains."""
        if not self.network:
            return False
        if self.allowed_domains is None:
            return True
        from openprogram.host.sandbox.network_policy import permits

        return permits(self.allowed_domains, host)

    def _hardening_flags(self) -> list[str]:
        flags = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--pids-limit", "512"]
        if not self.network:
            flags += ["--network", "none"]
        elif net_name := self._resolved_internal_network():
            flags += ["--network", net_name]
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
        if self.gpu_count == "all":
            flags += ["--gpus", "all"]
        elif isinstance(self.gpu_count, int) and self.gpu_count > 0:
            flags += ["--gpus", f"count={int(self.gpu_count)}"]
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
        if self.gpu_count is not None or self.gpu_type is not None:
            extra.append(f"gpu={self.gpu_count}:{self.gpu_type or ''}")
        if self.volume_mounts:
            extra.append(f"vol_mounts={self.volume_mounts}")
        if self.allowed_domains is not None:
            extra.append(f"domains={self.allowed_domains}")
        if self.egress_proxy_url and not self.use_warm_pool:
            extra.append(f"proxy={self.egress_proxy_url}")
        if net_name := self._resolved_internal_network():
            extra.append(f"netname={net_name}")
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
            if self.use_warm_pool and not self.mounts:
                pooled = get_docker_warm_pool().acquire(self.warm_pool_profile_key)
                if pooled:
                    flags = no_window_creation_flags()
                    try:
                        pcheck = subprocess.run(
                            ["docker", "inspect", "-f", "{{.State.Running}}", pooled],
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=30, creationflags=flags,
                        )
                    except (FileNotFoundError, subprocess.TimeoutExpired):
                        pcheck = None
                    if pcheck is not None and pcheck.returncode == 0:
                        if pcheck.stdout.strip() != "true":
                            started = subprocess.run(
                                ["docker", "start", pooled],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=60, creationflags=flags,
                            )
                            if started.returncode != 0:
                                pcheck = None
                        if pcheck is not None:
                            self.container = pooled
                            with _ready_lock:
                                _ready[self.container] = self.mount_key
                                _last_used[self.container] = time.time()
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
                net_err = self._ensure_internal_network()
                if net_err:
                    return net_err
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
                for hpath, msub, ro in self.volume_mounts:
                    mode_flag = "ro" if ro else "rw"
                    argv += ["-v", f"{hpath}:/workspace/{msub}:{mode_flag}"]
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

    def prewarm_pool(
        self,
        count: int = 1,
        *,
        runner: Callable[..., Any] | None = None,
    ) -> list[str]:
        """Pre-warm detached containers into :class:`DockerWarmPool` for fast acquisition."""
        net_err = self._ensure_internal_network(runner=runner)
        if net_err:
            raise RuntimeError(net_err)
        run_cmd = runner or subprocess.run
        flags = no_window_creation_flags()

        def _create_warm() -> str:
            cname = f"op-warm-{uuid.uuid4().hex[:10]}"
            argv = [
                "docker", "run", "-d", "--init", "--name", cname,
                *self._hardening_flags(),
                *self._resource_flags(),
            ]
            if self.network and self.allowed_domains is not None:
                argv += ["--add-host", "host.docker.internal:host-gateway"]
            argv += [
                "--label", "openprogram.warm=1",
                "--label", f"{HOME_LABEL}={home_label()}",
                self.image, "tail", "-f", "/dev/null",
            ]
            proc = run_cmd(
                argv,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=300, creationflags=flags,
            )
            if getattr(proc, "returncode", 1) != 0:
                raise RuntimeError(f"docker warm run failed: {(getattr(proc, 'stderr', '') or '').strip()}")
            return cname

        def _destroy_warm(ids: list[str]) -> None:
            if not ids:
                return
            run_cmd(
                ["docker", "rm", "-f", *ids],
                capture_output=True, timeout=60, creationflags=flags,
            )

        return get_docker_warm_pool().ensure_warm(
            self.warm_pool_profile_key,
            count,
            creator=_create_warm,
            destroyer=_destroy_warm,
        )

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

    def snapshot(
        self,
        name: str | None = None,
        *,
        runner: Callable[..., Any] | None = None,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
        record_registry: bool = True,
    ) -> dict[str, Any]:
        if not self.container:
            raise RuntimeError("snapshot() requires a persistent session container")
        tag = str(name or f"{self.container}-snap-{uuid.uuid4().hex[:8]}").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", tag):
            raise ValueError(f"invalid snapshot tag: {tag!r}")
        run_cmd = runner or subprocess.run
        proc = run_cmd(
            ["docker", "commit", self.container, tag],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, creationflags=no_window_creation_flags(),
        )
        if getattr(proc, "returncode", 1) != 0:
            raise RuntimeError(f"docker commit failed: {(getattr(proc, 'stderr', '') or '').strip()}")
        commit_id = (getattr(proc, "stdout", "") or "").strip()
        if record_registry:
            try:
                from openprogram.host.backend.sandbox_snapshots import get_sandbox_snapshot_registry

                get_sandbox_snapshot_registry().record(
                    snapshot_id=tag,
                    backend_id=self.backend_id,
                    source_ref=self.container,
                    artifact_ref=tag,
                    execution_id=execution_id,
                    checkpoint_id=checkpoint_id,
                    metadata={"image": tag, "commit_id": commit_id},
                )
            except Exception:
                _log.debug("snapshot registry record skipped for %s", tag, exc_info=True)
        return {
            "container": self.container,
            "image": tag,
            "commit_id": commit_id,
        }

    def fork(
        self,
        snapshot_id: str | None = None,
        *,
        name: str | None = None,
        container_name: str | None = None,
        runner: Callable[..., Any] | None = None,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> "DockerBackend":
        resolved_snap_id: str
        image_tag: str
        if snapshot_id is None:
            snap = self.snapshot(
                name=name,
                runner=runner,
                execution_id=execution_id,
                checkpoint_id=checkpoint_id,
            )
            resolved_snap_id = str(snap.get("snapshot_id") or snap["image"])
            image_tag = str(snap["image"])
        else:
            resolved_snap_id = str(snapshot_id).strip()
            image_tag = resolved_snap_id
            try:
                from openprogram.host.backend.sandbox_snapshots import get_sandbox_snapshot_registry

                rec = get_sandbox_snapshot_registry().get(resolved_snap_id)
                if rec is not None and rec.artifact_ref:
                    image_tag = rec.artifact_ref
            except Exception:
                _log.debug("snapshot lookup unavailable for %s", resolved_snap_id, exc_info=True)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", image_tag):
            raise ValueError(f"invalid snapshot image tag: {image_tag!r}")
        base_name = self.container or "openprogram"
        child_container = str(container_name or f"{base_name}-fork-{uuid.uuid4().hex[:8]}").strip()
        child = DockerBackend(
            image=image_tag,
            container=child_container,
            mounts=self.mounts,
            labels=dict(self.labels),
            network=self.network,
            hardened=self.hardened,
            memory_mb=self.memory_mb,
            cpus=self.cpus,
            read_only=self.read_only,
            tmpfs_mb=self.tmpfs_mb,
            allowed_domains=self.allowed_domains,
            egress_proxy_url=self.egress_proxy_url,
            workspace_id=self.workspace_id,
            org_id=self.org_id,
            project_id=self.project_id,
            use_warm_pool=self.use_warm_pool,
            inject_vault_secrets=self.inject_vault_secrets,
            secret_env=self.secret_env,
            proxy_bind_host=self.proxy_bind_host,
            proxy_advertise_host=self.proxy_advertise_host,
        )
        child.machine_id = self.machine_id
        child.forked_from_snapshot = resolved_snap_id
        return child

    def pty_stream_spec(
        self,
        command: str = "/bin/sh",
        *,
        cols: int = 120,
        rows: int = 36,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        c = max(10, int(cols))
        r = max(4, int(rows))
        target_cwd = _container_path(cwd) if cwd else cwd
        env_args = ["-e", f"COLUMNS={c}", "-e", f"LINES={r}"]
        workdir_args = ["-w", target_cwd] if target_cwd else []
        shell_cmd = shlex.split(command) if isinstance(command, str) and command.strip() else ["/bin/sh"]
        if self.container:
            argv = ["docker", "exec", "-it", *env_args, *workdir_args, self.container, *shell_cmd]
        else:
            self._ensure_managed_egress_proxy()
            mount_flags: list[str] = []
            for path in self.mounts:
                mount_flags += ["-v", f"{path}:{_container_path(path)}"]
            if not target_cwd and self.mounts:
                workdir_args = ["-w", _container_path(self.mounts[0])]
            argv = [
                "docker", "run", "-it", "--rm",
                *self._hardening_flags(),
                *self._resource_flags(),
                *self._port_flags(),
                *self._egress_flags(),
                *mount_flags,
                *env_args,
                *workdir_args,
                self.image,
                *shell_cmd,
            ]
        return {
            "mode": "docker_exec_pty",
            "container": self.container,
            "image": self.image,
            "argv": argv,
            "cwd": target_cwd,
            "cols": c,
            "rows": r,
        }

    def diff(self, *, runner: Callable[..., Any] | None = None) -> list[dict[str, str]]:
        if not self.container:
            raise RuntimeError("diff() requires a persistent session container")
        run_cmd = runner or subprocess.run
        proc = run_cmd(
            ["docker", "diff", self.container],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=no_window_creation_flags(),
        )
        if getattr(proc, "returncode", 1) != 0:
            raise RuntimeError(f"docker diff failed: {(getattr(proc, 'stderr', '') or '').strip()}")
        rows: list[dict[str, str]] = []
        for raw in (getattr(proc, "stdout", "") or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            code, _, path = line.partition(" ")
            rows.append({"change": code.strip(), "path": path.strip()})
        return rows

    def forward_port(
        self,
        container_port: int,
        host_port: int | None = None,
        *,
        runner: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        cport = int(container_port)
        if cport <= 0 or cport > 65535:
            raise ValueError("container_port must be 1..65535")
        if not self.container:
            raise RuntimeError("forward_port() requires a persistent session container")
        run_cmd = runner or subprocess.run
        proc = run_cmd(
            ["docker", "port", self.container, f"{cport}/tcp"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=no_window_creation_flags(),
        )
        if getattr(proc, "returncode", 1) != 0:
            raise RuntimeError(f"docker port failed: {(getattr(proc, 'stderr', '') or '').strip()}")
        first_line = next(
            (ln.strip() for ln in (getattr(proc, "stdout", "") or "").splitlines() if ln.strip()),
            "",
        )
        if ":" not in first_line:
            raise RuntimeError(f"port {cport}/tcp is not published on container {self.container}")
        host_ip, _, mapped_raw = first_line.rpartition(":")
        mapped_port = int(mapped_raw.strip())
        if host_port is not None and mapped_port != int(host_port):
            raise RuntimeError(
                f"published port mismatch for {cport}/tcp: expected {host_port}, got {mapped_port}"
            )
        return {
            "container": self.container,
            "container_port": cport,
            "host_ip": host_ip.strip("[]") or "0.0.0.0",
            "host_port": mapped_port,
        }

    def get_published_host_port(self, container_port: int) -> int | None:
        """Return configured or live-mapped host port for ``container_port``, if published."""
        cport = int(container_port)
        for cp, hp in self.publish_ports:
            if cp == cport and hp is not None:
                return int(hp)
        if not self.container:
            return None
        try:
            res = self.forward_port(cport)
            return int(res["host_port"])
        except Exception:
            return None

    def _validated_container_rel_path(self, rel_path: str, *, allow_root: bool = False) -> str:
        raw = str(rel_path or "").strip()
        if "\x00" in raw or "\\" in raw or raw.startswith("/"):
            raise PermissionError("invalid container-relative path")
        if raw in ("", "."):
            if not allow_root:
                raise ValueError("path must not be empty")
            return "."
        from pathlib import PurePosixPath

        p = PurePosixPath(raw)
        if p.is_absolute() or ".." in p.parts:
            raise PermissionError("path traversal ('..') forbidden in container")
        parts = [seg for seg in p.parts if seg not in ("", ".")]
        if not parts:
            if not allow_root:
                raise ValueError("path must not be empty")
            return "."
        return "/".join(parts)

    def write_file(self, rel_path: str, content: bytes) -> None:
        """Write ``content`` into an active container under its working directory."""
        if not self.container:
            raise RuntimeError("DockerBackend file sync requires an active persistent container")
        clean = self._validated_container_rel_path(rel_path, allow_root=False)
        parent = clean.rpartition("/")[0] or "."
        flags = no_window_creation_flags()
        proc = subprocess.run(
            ["docker", "exec", "-i", self.container, "sh", "-c", 'mkdir -p -- "$1" && cat > "$2"', "_", parent, clean],
            input=bytes(content),
            capture_output=True,
            timeout=30,
            creationflags=flags,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or b"").decode("utf-8", errors="replace").strip() or "docker write_file failed")

    def read_file(self, rel_path: str) -> bytes:
        """Read bytes from an active container under its working directory."""
        if not self.container:
            raise RuntimeError("DockerBackend file sync requires an active persistent container")
        clean = self._validated_container_rel_path(rel_path, allow_root=False)
        flags = no_window_creation_flags()
        proc = subprocess.run(
            ["docker", "exec", self.container, "sh", "-c", 'test -f "$1" && test ! -L "$1" && cat -- "$1"', "_", clean],
            capture_output=True,
            timeout=30,
            creationflags=flags,
        )
        if proc.returncode != 0:
            raise FileNotFoundError(f"file {clean!r} not found or not a regular file in container {self.container}")
        return bytes(proc.stdout or b"")

    def list_files(self, rel_path: str = ".") -> list[dict[str, Any]]:
        """List files inside an active container directory."""
        if not self.container:
            raise RuntimeError("DockerBackend file sync requires an active persistent container")
        clean = self._validated_container_rel_path(rel_path, allow_root=True)
        flags = no_window_creation_flags()
        proc = subprocess.run(
            [
                "docker",
                "exec",
                self.container,
                "sh",
                "-c",
                'for f in "$1"/* "$1"/.[!.]*; do [ -e "$f" ] || continue; [ -L "$f" ] && continue; if [ -d "$f" ]; then printf "D\\t0\\t%s\\n" "$f"; else sz=$(wc -c < "$f" 2>/dev/null || echo 0); printf "F\\t%s\\t%s\\n" "$sz" "$f"; fi; done',
                "_",
                clean,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=flags,
        )
        if proc.returncode != 0:
            raise FileNotFoundError(f"directory {clean!r} not found in container {self.container}")
        out: list[dict[str, Any]] = []
        for line in (proc.stdout or "").splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            kind, sz_raw, path_str = parts
            norm = path_str[2:] if path_str.startswith("./") else path_str
            try:
                sz = int(sz_raw.strip())
            except ValueError:
                sz = 0
            out.append({"path": norm, "is_dir": kind == "D", "bytes": sz, "mtime": 0.0})
        return sorted(out, key=lambda x: str(x["path"]))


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
    warm_ids = get_docker_warm_pool().idle_ids()
    for line in (getattr(listed, "stdout", "") or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        cid = parts[0].strip()
        cname = parts[1].strip()
        created_raw = parts[2].strip() if len(parts) > 2 else ""
        if not cid or cid in warm_ids or cname in warm_ids:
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


class DockerWarmPool:
    """Opt-in pre-warmed container pool keyed by ``(image, profile_key)``."""

    def __init__(
        self,
        *,
        max_warm: int | None = None,
        ttl_s: float = 900.0,
        clock=time.monotonic,
    ) -> None:
        if max_warm is None:
            raw = os.environ.get("OPENPROGRAM_DOCKER_WARM_POOL_SIZE", "0").strip()
            try:
                max_warm = max(0, int(raw or "0"))
            except ValueError:
                max_warm = 0
        self._base_max_warm = max(0, min(64, int(max_warm)))
        self.max_warm = self._base_max_warm
        self.ttl_s = max(10.0, float(ttl_s))
        self._clock = clock
        self._lock = threading.Lock()
        # key -> list[(container_id, released_at)]
        self._idle: dict[str, list[tuple[str, float]]] = {}
        self._profile_configs: dict[str, dict[str, Any]] = {}
        self._acquisitions: dict[str, list[float]] = {}
        self._in_flight: dict[str, int] = {}

    def _profile_ttl_locked(self, profile_key: str) -> float:
        cfg = self._profile_configs.get(profile_key)
        if cfg is not None:
            return max(1.0, float(cfg.get("idle_ttl_s") or self.ttl_s))
        return self.ttl_s

    @property
    def warm_count(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._idle.values())

    def idle_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(cid for entries in self._idle.values() for cid, _ in entries)

    def _prune_acquisitions_locked(self, profile_key: str, now: float, window_s: float = 60.0) -> list[float]:
        cutoff = now - window_s
        recent = [ts for ts in self._acquisitions.get(profile_key, ()) if ts >= cutoff]
        if recent:
            self._acquisitions[profile_key] = recent
        else:
            self._acquisitions.pop(profile_key, None)
        return recent

    def configure_profile(
        self,
        profile_key: str,
        *,
        min_warm: int = 0,
        max_warm: int = 4,
        idle_ttl_s: float = 900.0,
    ) -> dict[str, Any]:
        """Configure demand-driven warm-pool bounds for ``profile_key``."""
        key = str(profile_key or "").strip()
        if not key:
            raise ValueError("profile_key must not be empty")
        lo = int(min_warm)
        hi = int(max_warm)
        ttl = max(1.0, float(idle_ttl_s))
        if lo < 0 or hi < 0 or lo > hi or hi > 64:
            raise ValueError("require 0 <= min_warm <= max_warm <= 64")
        with self._lock:
            self._profile_configs[key] = {
                "profile_key": key,
                "min_warm": lo,
                "max_warm": hi,
                "idle_ttl_s": ttl,
            }
            configured_total = sum(int(cfg["max_warm"]) for cfg in self._profile_configs.values())
            self.max_warm = min(64, max(self._base_max_warm, configured_total))
            return dict(self._profile_configs[key])

    def _desired_warm_locked(self, profile_key: str, now: float) -> int:
        cfg = self._profile_configs.get(profile_key)
        if cfg is None:
            return 0
        recent = self._prune_acquisitions_locked(profile_key, now)
        lo = int(cfg["min_warm"])
        hi = int(cfg["max_warm"])
        target = max(lo, min(hi, lo + math.ceil(len(recent) * 0.5)))
        return min(target, self.max_warm)

    def desired_warm_count(self, profile_key: str) -> int:
        """Return demand-adjusted warm container target for ``profile_key``."""
        with self._lock:
            return self._desired_warm_locked(profile_key, float(self._clock()))

    def reconcile_pool(
        self,
        profile_key: str,
        *,
        creator: Callable[[], str],
        destroyer: Callable[[list[str]], Any] | None = None,
    ) -> dict[str, Any]:
        """Scale warm containers up to demand target or down when idle beyond ``idle_ttl_s``."""
        now = float(self._clock())
        with self._lock:
            cfg = self._profile_configs.get(profile_key)
            if cfg is None:
                return {
                    "profile_key": profile_key,
                    "desired": 0,
                    "before": len(self._idle.get(profile_key) or ()),
                    "after": len(self._idle.get(profile_key) or ()),
                    "created": [],
                    "evicted": [],
                }
            desired = self._desired_warm_locked(profile_key, now)
            ttl = float(cfg["idle_ttl_s"])
            bucket = list(self._idle.get(profile_key) or ())
            before = len(bucket)
            evict: list[str] = []
            # Sort oldest first to trim excess beyond desired cleanly
            if len(bucket) > desired:
                excess = len(bucket) - desired
                kept: list[tuple[str, float]] = []
                # Keep newest up to desired if younger than ttl; evict expired or cap overflow
                hard_excess = max(0, len(bucket) - int(cfg["max_warm"]))
                for cid, ts in bucket:
                    if hard_excess > 0:
                        evict.append(cid)
                        hard_excess -= 1
                        excess = max(0, excess - 1)
                    elif excess > 0 and (now - ts) >= ttl:
                        evict.append(cid)
                        excess -= 1
                    else:
                        kept.append((cid, ts))
                if kept:
                    self._idle[profile_key] = kept
                else:
                    self._idle.pop(profile_key, None)
        if evict:
            self._remove_containers(evict, destroyer=destroyer)
        created = self.ensure_warm(profile_key, desired, creator=creator, destroyer=destroyer)
        with self._lock:
            after = len(self._idle.get(profile_key) or ())
        return {
            "profile_key": profile_key,
            "desired": desired,
            "before": before,
            "after": after,
            "created": created,
            "evicted": evict,
        }

    def pool_status(self) -> dict[str, Any]:
        """Return extended pool statistics including per-profile auto-scaler targets."""
        now = float(self._clock())
        with self._lock:
            acquisitions: dict[str, int] = {}
            desired_targets: dict[str, int] = {}
            for pk in set(self._profile_configs) | set(self._idle) | set(self._acquisitions):
                acquisitions[pk] = len(self._prune_acquisitions_locked(pk, now))
                if pk in self._profile_configs:
                    desired_targets[pk] = self._desired_warm_locked(pk, now)
            return {
                "max_warm": self.max_warm,
                "warm_count": self._total_locked(),
                "profiles": {k: len(v) for k, v in self._idle.items()},
                "configs": {k: dict(v) for k, v in self._profile_configs.items()},
                "recent_acquisitions_60s": acquisitions,
                "desired_targets": desired_targets,
            }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "max_warm": self.max_warm,
                "warm_count": self._total_locked(),
                "profiles": {k: len(v) for k, v in self._idle.items()},
            }

    def ensure_warm(
        self,
        profile_key: str,
        count: int,
        *,
        creator: Callable[[], str],
        destroyer: Callable[[list[str]], Any] | None = None,
    ) -> list[str]:
        """Pre-populate idle warm containers for ``profile_key`` up to ``count``, profile cap, and ``max_warm``."""
        target = max(0, int(count))
        if self.max_warm <= 0 or target <= 0:
            return []
        with self._lock:
            cfg = self._profile_configs.get(profile_key)
            prof_cap = int(cfg["max_warm"]) if cfg is not None else self.max_warm
            eff_target = min(target, prof_cap)
            current_bucket = len(self._idle.get(profile_key) or ()) + self._in_flight.get(profile_key, 0)
            total = self._total_locked() + sum(self._in_flight.values())
            headroom = max(0, self.max_warm - total)
            need = min(max(0, eff_target - current_bucket), headroom)
            if need > 0:
                self._in_flight[profile_key] = self._in_flight.get(profile_key, 0) + need
        if need <= 0:
            return []
        created: list[str] = []
        overflow: list[str] = []
        remaining = need
        try:
            for _ in range(need):
                cid = creator()
                remaining -= 1
                now = self._clock()
                with self._lock:
                    self._in_flight[profile_key] = max(0, self._in_flight.get(profile_key, 0) - 1)
                    cfg = self._profile_configs.get(profile_key)
                    p_cap = int(cfg["max_warm"]) if cfg is not None else self.max_warm
                    cur_len = len(self._idle.get(profile_key) or ())
                    if self._total_locked() >= self.max_warm or cur_len >= p_cap:
                        overflow.append(cid)
                        continue
                    bucket = self._idle.setdefault(profile_key, [])
                    bucket.append((cid, now))
                    created.append(cid)
        finally:
            if remaining > 0:
                with self._lock:
                    self._in_flight[profile_key] = max(0, self._in_flight.get(profile_key, 0) - remaining)
                    if self._in_flight.get(profile_key, 0) == 0:
                        self._in_flight.pop(profile_key, None)
            else:
                with self._lock:
                    if self._in_flight.get(profile_key, 0) == 0:
                        self._in_flight.pop(profile_key, None)
            if overflow:
                self._remove_containers(overflow, destroyer=destroyer)
        return created

    def acquire(
        self,
        profile_key: str,
        *,
        creator: Callable[[], str] | None = None,
        health_check: Callable[[str], bool] | None = None,
        destroyer: Callable[[list[str]], Any] | None = None,
    ) -> str | None:
        now = float(self._clock())
        with self._lock:
            self._prune_acquisitions_locked(profile_key, now)
            self._acquisitions.setdefault(profile_key, []).append(now)
            ttl = self._profile_ttl_locked(profile_key)
        if self.max_warm <= 0:
            return creator() if creator is not None else None
        unhealthy: list[str] = []
        selected: str | None = None
        try:
            while True:
                with self._lock:
                    bucket = self._idle.get(profile_key) or []
                    candidate: str | None = None
                    while bucket:
                        cid, ts = bucket.pop()
                        if (now - ts) < ttl:
                            candidate = cid
                            break
                        unhealthy.append(cid)
                    if not bucket:
                        self._idle.pop(profile_key, None)
                if candidate is None:
                    break
                try:
                    healthy = health_check is None or bool(health_check(candidate))
                except Exception:
                    unhealthy.append(candidate)
                    raise
                if healthy:
                    selected = candidate
                    break
                unhealthy.append(candidate)
        finally:
            if unhealthy:
                self._remove_containers(unhealthy, destroyer=destroyer)
        if selected is not None:
            return selected
        return creator() if creator is not None else None

    def release(
        self,
        profile_key: str,
        container_id: str,
        *,
        destroyer: Callable[[list[str]], Any] | None = None,
    ) -> bool:
        if self.max_warm <= 0:
            if destroyer is not None:
                destroyer([container_id])
            return False
        now = self._clock()
        evicted: list[str] = []
        with self._lock:
            bucket = self._idle.setdefault(profile_key, [])
            bucket[:] = [(cid, ts) for cid, ts in bucket if cid != container_id]
            bucket.append((container_id, now))
            while self._total_locked() > self.max_warm and bucket:
                cid, _ = bucket.pop(0)
                evicted.append(cid)
            if not bucket:
                self._idle.pop(profile_key, None)
        if evicted:
            self._remove_containers(evicted, destroyer=destroyer)
        return container_id not in evicted

    def _total_locked(self) -> int:
        return sum(len(v) for v in self._idle.values())

    @staticmethod
    def _remove_containers(ids: list[str], *, destroyer: Callable[[list[str]], Any] | None = None) -> None:
        if not ids:
            return
        if destroyer is not None:
            destroyer(ids)
            return
        try:
            subprocess.run(
                ["docker", "rm", "-f", *ids],
                capture_output=True, timeout=60, creationflags=no_window_creation_flags(),
            )
        except Exception:
            _log.debug("warm pool cleanup failed for %s", ids, exc_info=True)

    def drain_idle(
        self,
        *,
        at_most: float | None = None,
        force_all: bool = False,
        destroyer: Callable[[list[str]], Any] | None = None,
    ) -> list[str]:
        now = self._clock()
        stale: list[str] = []
        with self._lock:
            for k in list(self._idle.keys()):
                ttl = self._profile_ttl_locked(k)
                if at_most is not None:
                    ttl = min(ttl, at_most)
                kept: list[tuple[str, float]] = []
                for cid, ts in self._idle[k]:
                    if force_all or (now - ts) >= ttl:
                        stale.append(cid)
                    else:
                        kept.append((cid, ts))
                if kept:
                    self._idle[k] = kept
                else:
                    self._idle.pop(k, None)
        self._remove_containers(stale, destroyer=destroyer)
        return stale


_WARM_POOL_LOCK = threading.Lock()
_WARM_POOL: DockerWarmPool | None = None


def get_docker_warm_pool() -> DockerWarmPool:
    global _WARM_POOL
    with _WARM_POOL_LOCK:
        if _WARM_POOL is None:
            _WARM_POOL = DockerWarmPool()
        return _WARM_POOL


def reset_docker_warm_pool() -> None:
    global _WARM_POOL
    with _WARM_POOL_LOCK:
        pool = _WARM_POOL
        _WARM_POOL = None
    if pool is not None:
        pool.drain_idle(force_all=True)


def end_idle(at_most: float | None = None) -> list[str]:
    """Remove the containers unused for their time. ``at_most`` shortens it for warm ones
    alone: one a conversation uses may hold its files."""
    return [*get_docker_warm_pool().drain_idle(at_most=at_most), *reap_idle_containers()]
