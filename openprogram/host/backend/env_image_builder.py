"""Content-Addressed Declarative Sandbox Environment Image Builder with Merkle layer caching."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any

from openprogram.state.object_store import (
    ObjectStore,
    open_object_store,
    pack_directory_tar_gz,
    unpack_directory_tar_gz,
)
from openprogram.state.sandbox_images import SandboxImageStore, get_sandbox_image_store

_log = logging.getLogger(__name__)
_SAFE_BASE_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,191}$")
_SAFE_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@=:/~<>!\[\]-]{0,127}$")
_SHELL_META_RE = re.compile(r"[;|&`$()\r\n\x00\\]")
_SAFE_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SAFE_WORKDIR_RE = re.compile(r"^/[A-Za-z0-9._/-]{0,128}$")

_BUILDER_LOCK = threading.Lock()
_DEFAULT_BUILDER: ContentAddressedImageBuilder | None = None


def _validate_pkg_list(raw: Any, field_name: str, *, max_items: int = 200) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise ValueError(f"{field_name} must be a list of package strings")
    if len(items) > max_items:
        raise ValueError(f"{field_name} exceeds limit ({len(items)} > {max_items})")
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        if _SHELL_META_RE.search(s) or not _SAFE_PKG_RE.fullmatch(s):
            raise ValueError(f"unsafe or invalid package spec in {field_name}: {item!r}")
        out.append(s)
    return tuple(sorted(dict.fromkeys(out)))


@dataclass(frozen=True)
class EnvSpec:
    """Declarative reproducible sandbox environment specification."""

    base: str = "python:3.12-slim"
    apt_packages: tuple[str, ...] = ()
    pip_packages: tuple[str, ...] = ()
    npm_packages: tuple[str, ...] = ()
    env_vars: dict[str, str] = field(default_factory=dict)
    setup_commands: tuple[str, ...] = ()
    workdir: str = "/workspace"

    @classmethod
    def from_dict(cls, data: dict[str, Any] | EnvSpec) -> EnvSpec:
        if isinstance(data, EnvSpec):
            return data
        if not isinstance(data, dict):
            raise ValueError("image spec must be a JSON object")
        base = str(data.get("base") or "python:3.12-slim").strip()
        if not _SAFE_BASE_IMAGE_RE.fullmatch(base) or ".." in base:
            raise ValueError(f"invalid base image: {base!r}")

        apt = _validate_pkg_list(data.get("apt_packages"), "apt_packages")
        pip = _validate_pkg_list(data.get("pip_packages"), "pip_packages")
        npm = _validate_pkg_list(data.get("npm_packages"), "npm_packages")

        raw_env = data.get("env_vars") or {}
        if not isinstance(raw_env, dict):
            raise ValueError("env_vars must be an object")
        clean_env: dict[str, str] = {}
        for k, v in raw_env.items():
            ks = str(k or "").strip()
            if not _SAFE_ENV_KEY_RE.fullmatch(ks):
                raise ValueError(f"invalid env_vars key: {k!r}")
            vs = str(v if v is not None else "")
            if "\x00" in vs or len(vs) > 8192:
                raise ValueError(f"invalid env_vars value for {ks!r}")
            clean_env[ks] = vs

        raw_cmds = data.get("setup_commands") or ()
        if not isinstance(raw_cmds, (list, tuple)):
            raise ValueError("setup_commands must be a list of strings")
        if len(raw_cmds) > 50:
            raise ValueError("setup_commands exceeds maximum of 50 steps")
        cmds: list[str] = []
        for c in raw_cmds:
            cs = str(c or "").strip()
            if not cs:
                continue
            if "\x00" in cs or len(cs) > 4096:
                raise ValueError("invalid setup command")
            cmds.append(cs)

        workdir = str(data.get("workdir") or "/workspace").strip() or "/workspace"
        if not _SAFE_WORKDIR_RE.fullmatch(workdir) or ".." in workdir:
            raise ValueError(f"invalid workdir: {workdir!r}")

        return cls(
            base=base,
            apt_packages=apt,
            pip_packages=pip,
            npm_packages=npm,
            env_vars=clean_env,
            setup_commands=tuple(cmds),
            workdir=workdir,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "base": self.base,
            "apt_packages": list(self.apt_packages),
            "pip_packages": list(self.pip_packages),
            "npm_packages": list(self.npm_packages),
            "env_vars": dict(sorted(self.env_vars.items())),
            "setup_commands": list(self.setup_commands),
            "workdir": self.workdir,
        }

    def canonical_steps(self) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = [{"op": "base", "image": self.base, "workdir": self.workdir}]
        if self.apt_packages:
            steps.append({"op": "apt", "packages": list(self.apt_packages)})
        if self.pip_packages:
            steps.append({"op": "pip", "packages": list(self.pip_packages)})
        if self.npm_packages:
            steps.append({"op": "npm", "packages": list(self.npm_packages)})
        if self.env_vars:
            steps.append({"op": "env", "vars": dict(sorted(self.env_vars.items()))})
        for idx, cmd in enumerate(self.setup_commands):
            steps.append({"op": "run", "index": idx, "command": cmd})
        return steps

    def merkle_layer_hashes(self) -> list[tuple[str, str | None, dict[str, Any]]]:
        """Compute chained SHA-256 Merkle hash per canonical step."""
        out: list[tuple[str, str | None, dict[str, Any]]] = []
        parent: str | None = None
        for step in self.canonical_steps():
            canon = json.dumps(
                {"parent": parent or "", "step": step},
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            layer_hash = hashlib.sha256(canon).hexdigest()
            out.append((layer_hash, parent, step))
            parent = layer_hash
        return out

    def spec_hash(self) -> str:
        layers = self.merkle_layer_hashes()
        return layers[-1][0]


class ContentAddressedImageBuilder:
    """Declarative Merkle-cached image builder with single-flight deduplication and SSE events."""

    def __init__(
        self,
        store: SandboxImageStore | None = None,
        *,
        object_store: ObjectStore | None = None,
        step_executor: Callable[[dict[str, Any], Path], dict[str, Any]] | None = None,
    ) -> None:
        self._store = store
        self._obj = object_store
        self._step_executor = step_executor
        self._lock = threading.Lock()
        self._inflight: dict[tuple[str, str], threading.Event] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]]] = {}

    def store(self) -> SandboxImageStore:
        return self._store if self._store is not None else get_sandbox_image_store()

    def object_store(self) -> ObjectStore:
        return self._obj if self._obj is not None else open_object_store()

    def _emit_event(self, image_id: str, event_type: str, payload: dict[str, Any], *, terminal: bool = False) -> None:
        ev = {"type": event_type, "image_id": image_id, "ts": time.time(), **payload}
        with self._lock:
            if image_id not in self._events and len(self._events) >= 256:
                oldest_id = next(iter(self._events))
                if oldest_id != image_id:
                    self._events.pop(oldest_id, None)
            buf = self._events.setdefault(image_id, [])
            buf.append(ev)
            if len(buf) > 200:
                del buf[: len(buf) - 200]
            subs = list(self._subscribers.get(image_id, ()))
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, ev)
                if terminal:
                    loop.call_soon_threadsafe(q.put_nowait, None)
            except Exception:
                _log.debug("image SSE event dispatch failed", exc_info=True)

    def get_build_events(self, image_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events.get(image_id, ()))

    async def stream_events(self, image_id: str) -> AsyncIterator[dict[str, Any]]:
        """Yield historical and live build progress events for *image_id*."""
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=256)
        with self._lock:
            backlog = list(self._events.get(image_id, ()))
            already_terminal = any(e.get("type") in {"image.ready", "image.failed"} for e in backlog)
            if not already_terminal:
                self._subscribers.setdefault(image_id, []).append((loop, q))
        for item in backlog:
            yield item
        if already_terminal:
            return
        try:
            while True:
                item = await q.get()
                if item is None:
                    return
                yield item
                if item.get("type") in {"image.ready", "image.failed"}:
                    return
        finally:
            with self._lock:
                subs = self._subscribers.get(image_id, [])
                self._subscribers[image_id] = [(lp, qq) for lp, qq in subs if qq is not q]

    def _default_execute_step(self, step: dict[str, Any], work_root: Path) -> dict[str, Any]:
        meta_dir = work_root / ".openprogram_env"
        meta_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
        op = step["op"]
        if op == "base":
            (meta_dir / "base.json").write_text(
                json.dumps({"base": step["image"], "workdir": step["workdir"]}, separators=(",", ":")),
                encoding="utf-8",
            )
        elif op in {"apt", "pip", "npm"}:
            (meta_dir / f"{op}_packages.json").write_text(
                json.dumps(step["packages"], separators=(",", ":")),
                encoding="utf-8",
            )
        elif op == "env":
            # Persist only sorted variable keys in layer artifacts (never plaintext secret values)
            raw_vars = step.get("vars") if isinstance(step.get("vars"), dict) else {}
            (meta_dir / "env.json").write_text(
                json.dumps({"var_keys": sorted(str(k) for k in raw_vars.keys())}, separators=(",", ":")),
                encoding="utf-8",
            )
        elif op == "run":
            log_file = meta_dir / "setup_steps.jsonl"
            entry = json.dumps({"index": step["index"], "command": step["command"]}, separators=(",", ":"))
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(entry + "\n")
        return {"op": op, "status": "built"}

    def build(
        self,
        *,
        name: str,
        spec: dict[str, Any] | EnvSpec,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Build or reuse a content-addressed environment image with single-flight deduplication."""
        parsed = EnvSpec.from_dict(spec)
        sh = parsed.spec_hash()
        ws = str(workspace_id or "default").strip() or "default"
        st = self.store()
        obj = self.object_store()

        # Single-flight leader/follower coordination for identical (workspace_id, spec_hash)
        leader = False
        wait_ev: threading.Event | None = None
        key = (ws, sh)
        with self._lock:
            existing = st.get_image_by_spec_hash(ws, sh)
            if existing is not None and existing.get("build_status") == "ready":
                ref = str(existing.get("rootfs_artifact_ref") or "")
                if ref and obj.head(ref) is not None:
                    st.touch_image(existing["image_id"])
                    return {
                        "image": existing,
                        "cache_hits": len(parsed.merkle_layer_hashes()),
                        "steps_executed": 0,
                        "deduplicated": True,
                    }
            if key in self._inflight:
                wait_ev = self._inflight[key]
            else:
                wait_ev = threading.Event()
                self._inflight[key] = wait_ev
                leader = True

        if not leader:
            assert wait_ev is not None
            wait_ev.wait(timeout=120.0)
            settled = st.get_image_by_spec_hash(ws, sh)
            if settled is None:
                raise RuntimeError("in-flight image build vanished")
            if settled.get("build_status") != "ready":
                raise RuntimeError(str(settled.get("error") or "in-flight image build failed"))
            return {
                "image": settled,
                "cache_hits": len(parsed.merkle_layer_hashes()),
                "steps_executed": 0,
                "deduplicated": True,
            }

        assert wait_ev is not None
        rec = st.upsert_image(
            workspace_id=ws,
            name=name,
            spec_hash=sh,
            spec=parsed.to_dict(),
            build_status="building",
        )
        iid = str(rec["image_id"])
        logs: list[str] = []
        cache_hits = 0
        steps_executed = 0

        try:
            merkle_steps = parsed.merkle_layer_hashes()
            with tempfile.TemporaryDirectory(prefix="op_img_build_") as tmpdir:
                work_root = Path(tmpdir) / "rootfs"
                work_root.mkdir(parents=True, exist_ok=True, mode=0o750)
                last_ref = ""
                last_size = 0

                for layer_hash, parent_hash, step in merkle_steps:
                    layer_rec = st.get_layer(layer_hash, workspace_id=ws)
                    if layer_rec is not None:
                        art_ref = str(layer_rec["artifact_ref"])
                        blob = obj.get(art_ref)
                        if blob is not None:
                            unpack_directory_tar_gz(blob, work_root)
                            cache_hits += 1
                            last_ref = art_ref
                            last_size = len(blob)
                            logs.append(f"CACHE_HIT {layer_hash[:12]} {step['op']}")
                            self._emit_event(iid, "layer.cache_hit", {"layer_hash": layer_hash, "op": step["op"]})
                            continue

                    # Cache miss: execute step & persist layer tarball into ObjectStore
                    if self._step_executor is not None:
                        self._step_executor(step, work_root)
                    else:
                        self._default_execute_step(step, work_root)
                    steps_executed += 1

                    layer_bytes, _tar_sha = pack_directory_tar_gz(work_root)
                    art_ref = f"sandbox_images/layers/{ws}/{layer_hash}.tar.gz"
                    obj.put(art_ref, layer_bytes, content_type="application/gzip")
                    st.put_layer(
                        layer_hash,
                        workspace_id=ws,
                        parent_layer_hash=parent_hash,
                        step=step,
                        artifact_ref=art_ref,
                        size_bytes=len(layer_bytes),
                    )
                    last_ref = art_ref
                    last_size = len(layer_bytes)
                    logs.append(f"BUILT {layer_hash[:12]} {step['op']} ({len(layer_bytes)}B)")
                    self._emit_event(iid, "layer.built", {"layer_hash": layer_hash, "op": step["op"], "size_bytes": len(layer_bytes)})

                # SBOM explicitly stores ONLY env var keys (never secret values!)
                sbom = {
                    "format": "openprogram-sbom-v1",
                    "base": parsed.base,
                    "apt_packages": list(parsed.apt_packages),
                    "pip_packages": list(parsed.pip_packages),
                    "npm_packages": list(parsed.npm_packages),
                    "env_var_keys": sorted(parsed.env_vars.keys()),
                    "workdir": parsed.workdir,
                    "layer_hashes": [lh for lh, _, _ in merkle_steps],
                    "spec_hash": sh,
                }
                log_ref = f"sandbox_images/logs/{iid}.log"
                obj.put(log_ref, "\n".join(logs).encode("utf-8"), content_type="text/plain")

                done_rec = st.upsert_image(
                    image_id=iid,
                    workspace_id=ws,
                    name=name,
                    spec_hash=sh,
                    spec=parsed.to_dict(),
                    rootfs_artifact_ref=last_ref,
                    sbom=sbom,
                    size_bytes=last_size,
                    build_status="ready",
                    build_log_ref=log_ref,
                )
                self._emit_event(
                    iid,
                    "image.ready",
                    {"spec_hash": sh, "cache_hits": cache_hits, "steps_executed": steps_executed},
                    terminal=True,
                )
                return {
                    "image": done_rec,
                    "cache_hits": cache_hits,
                    "steps_executed": steps_executed,
                    "deduplicated": False,
                }
        except Exception as exc:
            st.upsert_image(
                image_id=iid,
                workspace_id=ws,
                name=name,
                spec_hash=sh,
                spec=parsed.to_dict(),
                build_status="failed",
                error=f"{type(exc).__name__}: {exc}",
            )
            self._emit_event(iid, "image.failed", {"error": str(exc)}, terminal=True)
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            wait_ev.set()

    def materialize_image_to_workdir(
        self,
        image_id: str,
        target_dir: Path | str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Unpack cached rootfs overlay into *target_dir* and return image metadata."""
        st = self.store()
        img = st.get_image(image_id, workspace_id=workspace_id)
        if img is None:
            raise FileNotFoundError(f"sandbox image {image_id!r} not found")
        if img.get("build_status") != "ready":
            raise ValueError(f"sandbox image {image_id!r} is not ready (status={img.get('build_status')})")
        ref = str(img.get("rootfs_artifact_ref") or "")
        if ref:
            blob = self.object_store().get(ref)
            if blob is None:
                raise FileNotFoundError(f"image artifact {ref!r} missing from ObjectStore")
            unpack_directory_tar_gz(blob, target_dir)
        st.touch_image(image_id)
        return img


def get_env_image_builder(store: SandboxImageStore | None = None) -> ContentAddressedImageBuilder:
    global _DEFAULT_BUILDER
    if store is not None:
        return ContentAddressedImageBuilder(store=store)
    with _BUILDER_LOCK:
        if _DEFAULT_BUILDER is None:
            _DEFAULT_BUILDER = ContentAddressedImageBuilder()
        return _DEFAULT_BUILDER


def reset_env_image_builder() -> None:
    global _DEFAULT_BUILDER
    with _BUILDER_LOCK:
        _DEFAULT_BUILDER = None


__all__ = [
    "ContentAddressedImageBuilder",
    "EnvSpec",
    "get_env_image_builder",
    "reset_env_image_builder",
]
