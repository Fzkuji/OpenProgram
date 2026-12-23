"""Hardware, runtime toolchain, GPU, battery & local LLM prober for multi-computer mesh scheduling."""
from __future__ import annotations

import contextlib
from dataclasses import asdict, dataclass, field
import json
import logging
import os
from pathlib import Path
import platform
import shutil
import subprocess
import time
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from openprogram.state.mesh_state import MeshStateStore, _safe_finite_float, get_mesh_state_store

_log = logging.getLogger(__name__)
_TELEMETRY_CRDT_NS = "mesh.node_telemetry"


@dataclass(frozen=True)
class GpuDevice:
    """Single physical or unified GPU device reported by a mesh node."""

    index: int
    name: str
    vram_total_gb: float
    vram_free_gb: float
    vendor: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LocalLlmModel:
    """Local OpenAI-compatible or Ollama LLM endpoint advertised by a node."""

    backend: str
    model: str
    base_url: str
    context_len: int = 8192
    quantized: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class NodeTelemetrySnapshot:
    """Normalized hardware and runtime capability snapshot for a mesh node."""

    node_id: str
    os: str
    arch: str
    cpu_cores: int
    cpu_load_1m: float = 0.0
    ram_total_mb: int = 0
    ram_free_mb: int = 0
    gpu_devices: tuple[GpuDevice, ...] = ()
    disk_free_gb: float = 0.0
    has_docker: bool = False
    has_xcode: bool = False
    installed_runtimes: tuple[str, ...] = ()
    local_llm_models: tuple[LocalLlmModel, ...] = ()
    region: str = ""
    on_battery: bool = False
    peer_rtt_ms: float = 0.0
    cloud_burst_cost_per_hr: float = 0.0
    is_cloud_burst: bool = False
    labels: dict[str, str] = field(default_factory=dict)
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "os": self.os,
            "arch": self.arch,
            "cpu_cores": self.cpu_cores,
            "cpu_load_1m": self.cpu_load_1m,
            "ram_total_mb": self.ram_total_mb,
            "ram_free_mb": self.ram_free_mb,
            "gpu_devices": [g.to_dict() for g in self.gpu_devices],
            "disk_free_gb": self.disk_free_gb,
            "has_docker": self.has_docker,
            "has_xcode": self.has_xcode,
            "installed_runtimes": list(self.installed_runtimes),
            "local_llm_models": [m.to_dict() for m in self.local_llm_models],
            "region": self.region,
            "on_battery": self.on_battery,
            "peer_rtt_ms": self.peer_rtt_ms,
            "cloud_burst_cost_per_hr": self.cloud_burst_cost_per_hr,
            "is_cloud_burst": self.is_cloud_burst,
            "labels": dict(self.labels),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NodeTelemetrySnapshot:
        gpus = tuple(
            GpuDevice(
                index=int(g.get("index", idx)),
                name=str(g.get("name") or "GPU"),
                vram_total_gb=float(g.get("vram_total_gb") or 0.0),
                vram_free_gb=float(g.get("vram_free_gb") or g.get("vram_total_gb") or 0.0),
                vendor=str(g.get("vendor") or "unknown"),
            )
            for idx, g in enumerate(data.get("gpu_devices") or ())
            if isinstance(g, dict)
        )
        llms = tuple(
            LocalLlmModel(
                backend=str(m.get("backend") or "ollama"),
                model=str(m.get("model") or ""),
                base_url=str(m.get("base_url") or ""),
                context_len=int(m.get("context_len") or 8192),
                quantized=bool(m.get("quantized", False)),
            )
            for m in (data.get("local_llm_models") or ())
            if isinstance(m, dict) and m.get("model") and m.get("base_url")
        )
        return cls(
            node_id=str(data.get("node_id") or ""),
            os=str(data.get("os") or "").lower(),
            arch=str(data.get("arch") or "").lower(),
            cpu_cores=max(1, int(data.get("cpu_cores") or 1)),
            cpu_load_1m=float(data.get("cpu_load_1m") or 0.0),
            ram_total_mb=int(data.get("ram_total_mb") or 0),
            ram_free_mb=int(data.get("ram_free_mb") or 0),
            gpu_devices=gpus,
            disk_free_gb=float(data.get("disk_free_gb") or 0.0),
            has_docker=bool(data.get("has_docker", False)),
            has_xcode=bool(data.get("has_xcode", False)),
            installed_runtimes=tuple(str(r) for r in (data.get("installed_runtimes") or ())),
            local_llm_models=llms,
            region=str(data.get("region") or "").lower(),
            on_battery=bool(data.get("on_battery", False)),
            peer_rtt_ms=float(data.get("peer_rtt_ms") or 0.0),
            cloud_burst_cost_per_hr=float(data.get("cloud_burst_cost_per_hr") or 0.0),
            is_cloud_burst=bool(data.get("is_cloud_burst", False)),
            labels=dict(data.get("labels") or {}),
            updated_at=float(data.get("updated_at") or 0.0),
        )


def _probe_ram_mb(sys_name: str) -> tuple[int, int]:
    """Return ``(ram_total_mb, ram_free_mb)`` using OS-native stdlib probes."""
    if sys_name == "linux":
        try:
            total_kb = 0
            avail_kb = 0
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
            return total_kb // 1024, (avail_kb or total_kb) // 1024
        except Exception:
            _log.debug("/proc/meminfo probe failed", exc_info=True)
            return 0, 0

    if sys_name == "darwin":
        try:
            out = subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"],
                text=True,
                timeout=1.0,
            ).strip()
            total_mb = max(0, int(out) // (1024 * 1024))
            free_mb = total_mb // 2
            try:
                vm = subprocess.check_output(["vm_stat"], text=True, timeout=1.0)
                page_size = 4096
                free_pages = 0
                inactive_pages = 0
                for line in vm.splitlines():
                    if "page size of" in line:
                        parts = line.split("page size of", 1)[1].strip().split()
                        if parts and parts[0].isdigit():
                            page_size = int(parts[0])
                    elif line.startswith("Pages free:"):
                        free_pages = int(line.split(":", 1)[1].strip().rstrip("."))
                    elif line.startswith("Pages inactive:"):
                        inactive_pages = int(line.split(":", 1)[1].strip().rstrip("."))
                est_free = ((free_pages + inactive_pages) * page_size) // (1024 * 1024)
                if est_free > 0:
                    free_mb = min(total_mb, est_free)
            except Exception:
                _log.debug("vm_stat probe failed", exc_info=True)
            return total_mb, free_mb
        except Exception:
            _log.debug("sysctl hw.memsize probe failed", exc_info=True)
            return 0, 0
    return 0, 0


def _probe_gpus(sys_name: str, arch_name: str, ram_total_mb: int, ram_free_mb: int) -> tuple[GpuDevice, ...]:
    """Detect NVIDIA CUDA GPUs via ``nvidia-smi`` or Apple Silicon unified GPU."""
    nvsmi = shutil.which("nvidia-smi")
    if nvsmi:
        try:
            out = subprocess.check_output(
                [
                    nvsmi,
                    "--query-gpu=index,name,memory.total,memory.free",
                    "--format=csv,noheader,nounits",
                ],
                text=True,
                encoding="utf-8", errors="replace",
                timeout=1.5,
            )
            devs: list[GpuDevice] = []
            for line in out.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 4:
                    continue
                devs.append(
                    GpuDevice(
                        index=int(parts[0]),
                        name=parts[1],
                        vram_total_gb=round(float(parts[2]) / 1024.0, 2),
                        vram_free_gb=round(float(parts[3]) / 1024.0, 2),
                        vendor="nvidia",
                    )
                )
            if devs:
                return tuple(devs)
        except Exception:
            _log.debug("nvidia-smi probe failed", exc_info=True)

    if sys_name == "darwin" and arch_name in {"arm64", "aarch64"} and ram_total_mb > 0:
        # Apple Silicon reserves ~75% unified RAM as Metal GPU working set ceiling.
        tot_gb = round((ram_total_mb / 1024.0) * 0.75, 2)
        free_gb = round((max(ram_free_mb, ram_total_mb // 4) / 1024.0) * 0.75, 2)
        return (
            GpuDevice(
                index=0,
                name="Apple Silicon Unified GPU",
                vram_total_gb=tot_gb,
                vram_free_gb=min(tot_gb, free_gb),
                vendor="apple",
            ),
        )
    return ()


def _probe_on_battery(sys_name: str) -> bool:
    """Detect whether the current computer is running on battery power."""
    if sys_name == "darwin" and shutil.which("pmset"):
        try:
            out = subprocess.check_output(["pmset", "-g", "batt"], text=True, timeout=0.6)
            return "Battery Power" in out
        except Exception:
            _log.debug("pmset battery probe failed", exc_info=True)
            return False
    if sys_name == "linux":
        try:
            ps_root = Path("/sys/class/power_supply")
            if ps_root.is_dir():
                for status_file in ps_root.glob("BAT*/status"):
                    if status_file.read_text(encoding="utf-8", errors="replace").strip().lower() == "discharging":
                        return True
        except Exception:
            _log.debug("linux battery probe failed", exc_info=True)
            return False
    return False


def _probe_local_llm_endpoints() -> tuple[LocalLlmModel, ...]:
    """Inspect local loopback Ollama and vLLM/OpenAI-compatible servers quickly."""
    discovered: list[LocalLlmModel] = []
    # Ollama default port 11434
    try:
        req = Request("http://127.0.0.1:11434/api/tags", method="GET")
        with urlopen(req, timeout=0.5) as resp:  # noqa: S310
            if getattr(resp, "status", 200) == 200:
                payload = json.loads(resp.read(262144).decode("utf-8", errors="replace"))
                for item in payload.get("models") or ():
                    if isinstance(item, dict) and item.get("name"):
                        discovered.append(
                            LocalLlmModel(
                                backend="ollama",
                                model=str(item["name"]),
                                base_url="http://127.0.0.1:11434/v1",
                                context_len=8192,
                                quantized=True,
                            )
                        )
    except (URLError, TimeoutError, ValueError, OSError):
        _log.debug("local ollama probe skipped", exc_info=True)

    # OpenAI-compatible local inference (vLLM / llama.cpp / LM Studio on 8000)
    try:
        req = Request("http://127.0.0.1:8000/v1/models", method="GET")
        with urlopen(req, timeout=0.5) as resp:  # noqa: S310
            if getattr(resp, "status", 200) == 200:
                payload = json.loads(resp.read(262144).decode("utf-8", errors="replace"))
                for item in payload.get("data") or ():
                    if isinstance(item, dict) and item.get("id"):
                        discovered.append(
                            LocalLlmModel(
                                backend="vllm",
                                model=str(item["id"]),
                                base_url="http://127.0.0.1:8000/v1",
                                context_len=32768,
                                quantized=False,
                            )
                        )
    except (URLError, TimeoutError, ValueError, OSError):
        _log.debug("local vllm probe skipped", exc_info=True)

    return tuple(discovered)


def probe_local_hardware(
    *,
    node_id: str = "",
    probe_local_llms: bool = False,
    extra_labels: dict[str, str] | None = None,
) -> NodeTelemetrySnapshot:
    """Inspect local machine OS, CPU, RAM, GPUs, disk, tools, battery & local LLMs."""
    sys_name = platform.system().strip().lower() or "linux"
    mach = platform.machine().strip().lower() or "x86_64"
    arch_norm = "arm64" if mach in {"arm64", "aarch64"} else ("x86_64" if mach in {"x86_64", "amd64"} else mach)
    cpu_cores = max(1, int(os.cpu_count() or 1))
    load_1m = 0.0
    if hasattr(os, "getloadavg"):
        with contextlib.suppress(OSError):
            load_1m = round(float(os.getloadavg()[0]), 2)

    ram_total_mb, ram_free_mb = _probe_ram_mb(sys_name)
    gpus = _probe_gpus(sys_name, arch_norm, ram_total_mb, ram_free_mb)

    disk_free_gb = 0.0
    with contextlib.suppress(OSError):
        usage = shutil.disk_usage(Path.cwd())
        disk_free_gb = round(float(usage.free) / (1024.0**3), 2)

    has_docker = shutil.which("docker") is not None
    has_xcode = sys_name == "darwin" and shutil.which("xcodebuild") is not None
    runtimes: list[str] = []
    for tool_name in ("docker", "xcodebuild", "python3", "node", "go", "rustc", "cargo", "uv", "pytest"):
        if shutil.which(tool_name) is not None:
            runtimes.append("xcode" if tool_name == "xcodebuild" else tool_name)

    llms = _probe_local_llm_endpoints() if probe_local_llms else ()
    region = os.environ.get("OPENPROGRAM_WORKER_REGION", "").strip().lower()
    on_battery = _probe_on_battery(sys_name)

    return NodeTelemetrySnapshot(
        node_id=str(node_id or "").strip(),
        os=sys_name,
        arch=arch_norm,
        cpu_cores=cpu_cores,
        cpu_load_1m=load_1m,
        ram_total_mb=ram_total_mb,
        ram_free_mb=ram_free_mb,
        gpu_devices=gpus,
        disk_free_gb=disk_free_gb,
        has_docker=has_docker,
        has_xcode=has_xcode,
        installed_runtimes=tuple(sorted(set(runtimes))),
        local_llm_models=llms,
        region=region,
        on_battery=on_battery,
        peer_rtt_ms=0.0,
        cloud_burst_cost_per_hr=0.0,
        is_cloud_burst=False,
        labels=dict(extra_labels or {}),
        updated_at=time.time(),
    )


def publish_local_telemetry(
    store: MeshStateStore | None = None,
    *,
    snapshot: NodeTelemetrySnapshot | None = None,
    probe_local_llms: bool = False,
    propagate_crdt: bool = True,
) -> dict[str, Any]:
    """Persist local node hardware telemetry and replicate it into mesh CRDT state."""
    st = store or get_mesh_state_store()
    ident = st.get_identity()
    snap = snapshot or probe_local_hardware(node_id=ident.node_id, probe_local_llms=probe_local_llms)
    doc = snap.to_dict()
    doc["node_id"] = ident.node_id
    saved = st.upsert_node_telemetry(ident.node_id, doc, now=doc.get("updated_at") or time.time())
    if propagate_crdt:
        st.put_crdt(
            _TELEMETRY_CRDT_NS,
            ident.node_id,
            saved,
            origin_node_id=ident.node_id,
        )
    return saved


def sync_telemetry_from_crdt(store: MeshStateStore | None = None) -> int:
    """Ingest replicated peer telemetry entries from CRDT ``mesh.node_telemetry``."""
    st = store or get_mesh_state_store()
    ident = st.get_identity()
    entries = st.list_crdt(namespace=_TELEMETRY_CRDT_NS, include_deleted=False)
    synced = 0
    now_wall = time.time()
    for entry in entries:
        val = entry.value
        if not isinstance(val, dict):
            continue
        nid = str(entry.key or val.get("node_id") or "").strip()
        if not nid or nid == ident.node_id:
            continue
        if st.is_revoked(nid):
            continue
        # Only accept CRDT telemetry asserted by the originating peer (anti-spoofing)
        if entry.origin_node_id and entry.origin_node_id != nid:
            continue
        # Cloud-burst nodes may only be registered via operator API, never via peer CRDT.
        peer = st.get_peer(nid)
        if peer is None:
            continue
        sanitized = dict(val)
        sanitized["is_cloud_burst"] = False
        sanitized["cloud_burst_cost_per_hr"] = 0.0
        raw_upd = _safe_finite_float(val.get("updated_at"), _safe_finite_float(entry.updated_at, now_wall))
        clamped_upd = min(raw_upd, now_wall) if raw_upd > 0.0 else now_wall
        try:
            st.upsert_node_telemetry(nid, sanitized, now=clamped_upd)
            synced += 1
        except (TypeError, ValueError):
            _log.debug("ignoring malformed CRDT telemetry for %s", nid, exc_info=True)
    return synced


__all__ = [
    "GpuDevice",
    "LocalLlmModel",
    "NodeTelemetrySnapshot",
    "probe_local_hardware",
    "publish_local_telemetry",
    "sync_telemetry_from_crdt",
]
