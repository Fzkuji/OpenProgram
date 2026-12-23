"""Unified Live Memory + Filesystem Sandbox Hibernation & Restore helpers."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import logging
import shutil
import struct
import subprocess
from typing import Any
import zlib

from openprogram.state.object_store import ObjectStore, open_object_store

_log = logging.getLogger(__name__)
_ARTIFACT_MAGIC = b"OPMC1"


@dataclass(frozen=True)
class MemoryCheckpointArtifact:
    """Serialized compressed memory+process+env checkpoint uploaded to ObjectStore."""

    driver: str
    fs_snapshot_id: str | None
    mem_artifact_ref: str
    mem_bytes: int
    state_digest: str
    process_manifest: dict[str, Any] = field(default_factory=dict)
    env_state: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024
_BLOCKED_ENV_KEYS = frozenset({
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "NO_PROXY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "PATH",
    "HOME",
    "SHELL",
    "BASH_ENV",
    "PROMPT_COMMAND",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "NODE_OPTIONS",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
})


def _sanitize_env_state(env_state: dict[str, Any] | None) -> dict[str, str]:
    """Filter out dangerous dynamic-linker, proxy, path & shell overrides while keeping app vars."""
    if not isinstance(env_state, dict):
        return {}
    clean: dict[str, str] = {}
    for k, v in env_state.items():
        ks = str(k or "").strip()
        ku = ks.upper()
        if (
            not ks
            or ku in _BLOCKED_ENV_KEYS
            or ku.startswith("LD_")
            or ku.startswith("DYLD_")
            or "\x00" in ks
            or "=" in ks
        ):
            continue
        vs = str(v if v is not None else "")
        if "\x00" in vs:
            continue
        clean[ks[:128]] = vs[:16384]
    return clean


def compress_state_payload(payload: dict[str, Any], raw_mem: bytes = b"") -> tuple[bytes, str]:
    """Pack JSON checkpoint metadata + raw VM RAM pages, zlib-compress, and SHA-256 digest."""
    meta_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    raw_blob = _ARTIFACT_MAGIC + struct.pack(">II", len(meta_bytes), len(raw_mem)) + meta_bytes + raw_mem
    compressed = zlib.compress(raw_blob, level=6)
    digest = hashlib.sha256(compressed).hexdigest()
    return compressed, digest


def decompress_state_payload(blob: bytes, *, expected_digest: str | None = None) -> tuple[dict[str, Any], bytes]:
    """Verify SHA-256 digest and unpack compressed memory checkpoint artifact with 64 MiB bound."""
    if not blob:
        raise ValueError("empty memory checkpoint artifact")
    if expected_digest:
        actual = hashlib.sha256(blob).hexdigest()
        if actual != expected_digest:
            raise ValueError(f"memory checkpoint digest mismatch: expected {expected_digest}, got {actual}")
    decomp = zlib.decompressobj()
    raw_blob = decomp.decompress(blob, _MAX_DECOMPRESSED_BYTES + 1)
    if len(raw_blob) > _MAX_DECOMPRESSED_BYTES or decomp.unconsumed_tail:
        raise ValueError("memory checkpoint exceeds 64 MiB decompressed limit")
    raw_blob += decomp.flush(_MAX_DECOMPRESSED_BYTES + 1 - len(raw_blob))
    if len(raw_blob) > _MAX_DECOMPRESSED_BYTES:
        raise ValueError("memory checkpoint exceeds 64 MiB decompressed limit")
    if not raw_blob.startswith(_ARTIFACT_MAGIC) or len(raw_blob) < len(_ARTIFACT_MAGIC) + 8:
        raise ValueError("corrupted memory checkpoint header")
    off = len(_ARTIFACT_MAGIC)
    meta_len, mem_len = struct.unpack(">II", raw_blob[off : off + 8])
    off += 8
    if off + meta_len + mem_len > len(raw_blob):
        raise ValueError("truncated memory checkpoint payload")
    meta_bytes = raw_blob[off : off + meta_len]
    mem_bytes = raw_blob[off + meta_len : off + meta_len + mem_len]
    parsed = json.loads(meta_bytes.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("invalid checkpoint metadata")
    return parsed, mem_bytes


def hibernate_driver_state(
    driver: Any,
    *,
    sandbox_id: str,
    driver_name: str,
    workdir: str | None = None,
    fs_snapshot_id: str | None = None,
    process_manifest: dict[str, Any] | None = None,
    env_state: dict[str, Any] | None = None,
    checkpoint_id: str | None = None,
    object_store: ObjectStore | None = None,
) -> MemoryCheckpointArtifact:
    """Capture live VM/CRIU/process+env memory state and persist compressed artifact to ObjectStore."""
    obj = object_store or open_object_store()
    clean_env = _sanitize_env_state(env_state)
    proc_manifest = dict(process_manifest or {})
    driver_meta: dict[str, Any] = {}
    raw_mem = b""

    if driver is not None and hasattr(driver, "hibernate_vm"):
        vm_res = driver.hibernate_vm(checkpoint_id=checkpoint_id)
        if isinstance(vm_res, dict):
            raw_mem = bytes(vm_res.pop("mem_bytes", b"") or b"")
            driver_meta.update(vm_res)
    elif driver_name == "docker" and driver is not None:
        container = str(getattr(driver, "container", "") or "").strip()
        docker_bin = shutil.which("docker")
        criu_name = checkpoint_id or f"op-ckpt-{sandbox_id}"
        criu_ok = False
        if container and docker_bin:
            try:
                proc = subprocess.run(
                    [docker_bin, "checkpoint", "create", "--leave-running=false", container, criu_name],
                    capture_output=True,
                    text=True,
                    encoding="utf-8", errors="replace",
                    timeout=15.0,
                )
                criu_ok = proc.returncode == 0
                if not criu_ok:
                    driver_meta["criu_stderr"] = proc.stderr[:300]
            except (OSError, subprocess.SubprocessError) as exc:
                _log.debug("docker CRIU checkpoint fallback for %s: %s", container, exc)
        driver_meta["criu_used"] = criu_ok
        driver_meta["criu_checkpoint_name"] = criu_name if criu_ok else None
        driver_meta["criu_fallback"] = not criu_ok

    payload = {
        "sandbox_id": sandbox_id,
        "driver": driver_name,
        "fs_snapshot_id": fs_snapshot_id,
        "workdir": workdir,
        "process_manifest": proc_manifest,
        "env_state": clean_env,
        "driver_meta": driver_meta,
    }
    compressed, digest = compress_state_payload(payload, raw_mem=raw_mem)
    ref = f"sandbox_checkpoints/{sandbox_id}/{digest[:16]}.zst"
    obj.put(ref, compressed, content_type="application/octet-stream", metadata={"sha256": digest})

    return MemoryCheckpointArtifact(
        driver=driver_name,
        fs_snapshot_id=fs_snapshot_id,
        mem_artifact_ref=ref,
        mem_bytes=len(compressed),
        state_digest=digest,
        process_manifest=proc_manifest,
        env_state=clean_env,
        metadata=driver_meta,
    )


def resume_driver_state(
    driver: Any,
    *,
    driver_name: str,
    artifact_ref: str,
    expected_digest: str | None = None,
    object_store: ObjectStore | None = None,
) -> dict[str, Any]:
    """Load and SHA-256-verify compressed checkpoint from ObjectStore and resume driver state."""
    obj = object_store or open_object_store()
    blob = obj.get(artifact_ref)
    if blob is None:
        raise FileNotFoundError(f"memory checkpoint artifact missing: {artifact_ref!r}")
    state_dict, mem_bytes = decompress_state_payload(blob, expected_digest=expected_digest)
    driver_meta = state_dict.get("driver_meta") if isinstance(state_dict.get("driver_meta"), dict) else {}

    if driver is not None and hasattr(driver, "resume_vm"):
        driver.resume_vm(driver_meta, mem_bytes=mem_bytes)
    elif driver_name == "docker" and driver is not None:
        container = str(getattr(driver, "container", "") or "").strip()
        docker_bin = shutil.which("docker")
        criu_name = driver_meta.get("criu_checkpoint_name")
        if container and docker_bin and driver_meta.get("criu_used") and criu_name:
            try:
                proc = subprocess.run(
                    [docker_bin, "start", "--checkpoint", str(criu_name), container],
                    capture_output=True,
                    text=True,
                    encoding="utf-8", errors="replace",
                    timeout=15.0,
                )
                if proc.returncode != 0:
                    subprocess.run([docker_bin, "start", container], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=10.0)
            except (OSError, subprocess.SubprocessError):
                _log.debug("docker CRIU restore failed for %s", container, exc_info=True)

    return state_dict


__all__ = [
    "MemoryCheckpointArtifact",
    "compress_state_payload",
    "decompress_state_payload",
    "hibernate_driver_state",
    "resume_driver_state",
]
