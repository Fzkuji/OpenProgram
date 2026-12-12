"""Session-scoped LRU cache for pure read-only tool calls with stat fingerprinting & write invalidation."""
from __future__ import annotations

from collections import OrderedDict
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading
from typing import Any

_PATH_ARG_KEYS = ("path", "file_path", "target", "directory", "root", "file", "cwd")
_MUTATING_TOOLS = frozenset({
    "edit",
    "write",
    "apply_patch",
    "bash",
    "terminal_use",
    "execute_code",
    "ptc_execute",
    "delete",
    "remove",
    "rename",
    "move",
    "mkdir",
    "notebook_edit",
    "multi_edit",
})
_SESSION_WIDE_MUTATORS = frozenset({"bash", "terminal_use", "execute_code", "ptc_execute"})
_CROSS_FILE_SEMANTIC_TOOLS = frozenset({"repo_code_graph", "repo_index"})


def _is_cross_file_semantic_tool(name: str) -> bool:
    norm = str(name or "").strip().lower()
    return norm.startswith("lsp_") or norm in _CROSS_FILE_SEMANTIC_TOOLS


def is_mutating_tool(name: str) -> bool:
    return str(name or "").strip().lower() in _MUTATING_TOOLS


def _canonical_args(args: Any) -> str:
    try:
        return json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        return repr(args)


def _extract_paths(args: Any) -> tuple[Path, ...]:
    if not isinstance(args, dict):
        return ()
    paths: list[Path] = []
    for k in _PATH_ARG_KEYS:
        val = args.get(k)
        if isinstance(val, str) and val.strip():
            try:
                paths.append(Path(val).expanduser().resolve())
            except OSError:
                continue
    raw_list = args.get("paths")
    if isinstance(raw_list, (list, tuple)):
        for item in raw_list[:20]:
            if isinstance(item, str) and item.strip():
                try:
                    paths.append(Path(item).expanduser().resolve())
                except OSError:
                    continue
    seen: set[Path] = set()
    uniq: list[Path] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return tuple(uniq)


def _stat_fingerprint(paths: tuple[Path, ...]) -> tuple[tuple[str, int, int] | None, ...]:
    out: list[tuple[str, int, int] | None] = []
    for p in paths:
        try:
            st = os.stat(p)
            out.append((str(p), int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            out.append((str(p), -1, -1))
    return tuple(out)


@dataclass
class _CacheEntry:
    session_id: str
    tool_name: str
    args_key: str
    paths: tuple[Path, ...]
    fingerprint: tuple[tuple[str, int, int] | None, ...]
    result: Any


class SessionToolResultCache:
    """Thread-safe LRU read-only tool cache invalidated by disk stat changes or write tools."""

    def __init__(self, *, max_entries: int = 256) -> None:
        self.max_entries = max(16, int(max_entries))
        self._lock = threading.Lock()
        self._entries: "OrderedDict[tuple[str, str, str], _CacheEntry]" = OrderedDict()
        self._session_epochs: dict[str, int] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    def _epoch_for(self, sid: str) -> int:
        with self._lock:
            local_ep = int(self._session_epochs.get(sid, 0))
        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                raw = get_state_backend_adapter().get("tool_cache_epoch", sid)
                if raw is not None:
                    remote_ep = int(raw.decode("utf-8"))
                    if remote_ep > local_ep:
                        with self._lock:
                            self._session_epochs[sid] = remote_ep
                        return remote_ep
        return local_ep

    def _bump_epoch(self, sid: str) -> int:
        with self._lock:
            while len(self._session_epochs) >= 512 and sid not in self._session_epochs:
                self._session_epochs.pop(next(iter(self._session_epochs)), None)
            nxt = int(self._session_epochs.get(sid, 0)) + 1
            self._session_epochs[sid] = nxt
        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                adapter = get_state_backend_adapter()
                for _attempt in range(4):
                    cur_raw = adapter.get("tool_cache_epoch", sid)
                    cur_remote = int(cur_raw.decode("utf-8")) if cur_raw is not None else 0
                    target = max(nxt, cur_remote + 1)
                    if adapter.cas("tool_cache_epoch", sid, cur_raw, str(target).encode("utf-8"), ttl_s=3600.0):
                        nxt = target
                        break
                else:
                    raw = adapter.get("tool_cache_epoch", sid)
                    if raw is not None:
                        nxt = max(nxt, int(raw.decode("utf-8")) + 1)
                    adapter.set("tool_cache_epoch", sid, str(nxt).encode("utf-8"), ttl_s=3600.0)
                with self._lock:
                    self._session_epochs[sid] = max(self._session_epochs.get(sid, 0), nxt)
        return nxt

    @staticmethod
    def _l2_eligible(tname: str, paths: tuple[Path, ...]) -> bool:
        if not paths or _is_cross_file_semantic_tool(tname):
            return False
        for p in paths:
            try:
                if p.is_dir():
                    return False
            except OSError:
                continue
        return True

    @staticmethod
    def _l2_key(sid: str, epoch: int, tname: str, akey: str, fp: tuple[Any, ...]) -> str:
        import hashlib

        raw = f"{sid}|e={epoch}|{tname}|{akey}|{fp}".encode("utf-8", errors="ignore")
        return hashlib.sha256(raw).hexdigest()[:40]

    def _l2_get(self, sid: str, tname: str, akey: str, paths: tuple[Path, ...], fp: tuple[Any, ...]) -> Any | None:
        if not self._l2_eligible(tname, paths):
            return None
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if not distributed_coordination_enabled():
                return None
            epoch = self._epoch_for(sid)
            raw = get_state_backend_adapter().get("tool_cache", self._l2_key(sid, epoch, tname, akey, fp))
            if raw is None:
                return None
            doc = json.loads(raw.decode("utf-8"))
            if (
                isinstance(doc, dict)
                and int(doc.get("epoch", -1)) == epoch
                and doc.get("fp") == [list(x) if isinstance(x, tuple) else x for x in fp]
            ):
                return doc.get("result")
        except Exception:
            return None
        return None

    def _l2_put(self, sid: str, tname: str, akey: str, paths: tuple[Path, ...], fp: tuple[Any, ...], result: Any) -> None:
        if not self._l2_eligible(tname, paths):
            return
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )
            from openprogram.state.safeguards.taint_ledger import contains_secret_material

            if not distributed_coordination_enabled():
                return
            epoch = self._epoch_for(sid)
            encoded_res = json.dumps(
                {"epoch": epoch, "fp": fp, "result": result},
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            )
            if len(encoded_res) > 262_144 or contains_secret_material(encoded_res):
                return
            get_state_backend_adapter().set(
                "tool_cache",
                self._l2_key(sid, epoch, tname, akey, fp),
                encoded_res.encode("utf-8"),
                ttl_s=300.0,
            )
        except Exception:
            return None

    def _get_l1(self, sid: str, tname: str, akey: str) -> tuple[bool, Any]:
        key = (sid, tname, akey)
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            return False, None
        current_fp = _stat_fingerprint(entry.paths)
        with self._lock:
            entry2 = self._entries.get(key)
            if entry2 is None:
                self._misses += 1
                return True, None
            if current_fp != entry2.fingerprint:
                self._entries.pop(key, None)
                self._invalidations += 1
                self._misses += 1
                return True, None
            self._entries.move_to_end(key)
            self._hits += 1
            return True, entry2.result

    def get(self, session_id: str | None, tool_name: str, args: Any) -> Any | None:
        if not session_id:
            return None
        sid = str(session_id)
        tname = str(tool_name or "")
        if tname.strip().lower() in {"glob", "grep", "list"}:
            return None
        akey = _canonical_args(args)
        found, l1_val = self._get_l1(sid, tname, akey)
        if found:
            return l1_val
        paths = _extract_paths(args)
        fp = _stat_fingerprint(paths)
        l2_val = self._l2_get(sid, tname, akey, paths, fp)
        if l2_val is not None:
            key = (sid, tname, akey)
            with self._lock:
                self._entries[key] = _CacheEntry(
                    session_id=sid,
                    tool_name=tname,
                    args_key=akey,
                    paths=paths,
                    fingerprint=fp,
                    result=l2_val,
                )
                self._hits += 1
            return l2_val
        with self._lock:
            self._misses += 1
        return None

    async def aget(self, session_id: str | None, tool_name: str, args: Any) -> Any | None:
        import asyncio

        if not session_id:
            return None
        sid = str(session_id)
        tname = str(tool_name or "")
        if tname.strip().lower() in {"glob", "grep", "list"}:
            return None
        akey = _canonical_args(args)
        found, l1_val = self._get_l1(sid, tname, akey)
        if found:
            return l1_val
        paths = _extract_paths(args)
        if not self._l2_eligible(tname, paths):
            with self._lock:
                self._misses += 1
            return None
        fp = await asyncio.to_thread(_stat_fingerprint, paths)
        l2_val = await asyncio.to_thread(self._l2_get, sid, tname, akey, paths, fp)
        if l2_val is not None:
            key = (sid, tname, akey)
            with self._lock:
                self._entries[key] = _CacheEntry(
                    session_id=sid,
                    tool_name=tname,
                    args_key=akey,
                    paths=paths,
                    fingerprint=fp,
                    result=l2_val,
                )
                self._hits += 1
            return l2_val
        with self._lock:
            self._misses += 1
        return None

    def _put_l1(self, sid: str, tname: str, akey: str, args: Any, result: Any) -> tuple[tuple[Path, ...], tuple[Any, ...]]:
        paths = _extract_paths(args)
        fp = _stat_fingerprint(paths)
        key = (sid, tname, akey)
        with self._lock:
            self._entries[key] = _CacheEntry(
                session_id=sid,
                tool_name=tname,
                args_key=akey,
                paths=paths,
                fingerprint=fp,
                result=result,
            )
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
        return paths, fp

    def put(self, session_id: str | None, tool_name: str, args: Any, result: Any) -> None:
        if not session_id:
            return
        tname = str(tool_name or "")
        if tname.strip().lower() in {"glob", "grep", "list"}:
            return
        sid = str(session_id)
        akey = _canonical_args(args)
        paths, fp = self._put_l1(sid, tname, akey, args, result)
        self._l2_put(sid, tname, akey, paths, fp, result)

    async def aput(self, session_id: str | None, tool_name: str, args: Any, result: Any) -> None:
        import asyncio

        if not session_id:
            return
        tname = str(tool_name or "")
        if tname.strip().lower() in {"glob", "grep", "list"}:
            return
        sid = str(session_id)
        akey = _canonical_args(args)
        paths, fp = self._put_l1(sid, tname, akey, args, result)
        if self._l2_eligible(tname, paths):
            await asyncio.to_thread(self._l2_put, sid, tname, akey, paths, fp, result)

    def invalidate_path(self, session_id: str, path: Path | str) -> int:
        sid = str(session_id or "_default")
        try:
            target = Path(path).expanduser().resolve()
        except OSError:
            return self.invalidate_session(sid)
        removed = 0
        with self._lock:
            for key in list(self._entries.keys()):
                if key[0] != sid:
                    continue
                entry = self._entries[key]
                # Entries with no explicit path, overlapping paths, or cross-file semantic tools invalidate
                if (
                    not entry.paths
                    or _is_cross_file_semantic_tool(entry.tool_name)
                    or any(
                        p == target or target.is_relative_to(p) or p.is_relative_to(target)
                        for p in entry.paths
                    )
                ):
                    self._entries.pop(key, None)
                    removed += 1
            self._invalidations += removed
        self._bump_epoch(sid)
        return removed

    def invalidate_session(self, session_id: str) -> int:
        sid = str(session_id or "_default")
        removed = 0
        with self._lock:
            for key in list(self._entries.keys()):
                if key[0] == sid:
                    self._entries.pop(key, None)
                    removed += 1
            self._invalidations += removed
        self._bump_epoch(sid)
        return removed

    async def ainvalidate_for_tool_call(
        self,
        session_id: str | None,
        tool_name: str,
        args: Any,
        *,
        force: bool = False,
    ) -> int:
        import asyncio

        return await asyncio.to_thread(
            self.invalidate_for_tool_call,
            session_id,
            tool_name,
            args,
            force=force,
        )

    def invalidate_for_tool_call(
        self,
        session_id: str | None,
        tool_name: str,
        args: Any,
        *,
        force: bool = False,
    ) -> int:
        if not session_id:
            return 0
        if not force and not is_mutating_tool(tool_name):
            return 0
        if str(tool_name or "").strip().lower() in _SESSION_WIDE_MUTATORS:
            return self.invalidate_session(session_id)
        paths = _extract_paths(args)
        if not paths:
            return self.invalidate_session(session_id)
        total = 0
        for p in paths:
            total += self.invalidate_path(session_id, p)
        return total

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "invalidations": self._invalidations,
                "entries": len(self._entries),
            }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_CACHE_LOCK = threading.Lock()
_DEFAULT_CACHE: SessionToolResultCache | None = None


def get_session_tool_cache() -> SessionToolResultCache:
    global _DEFAULT_CACHE
    with _CACHE_LOCK:
        if _DEFAULT_CACHE is None:
            _DEFAULT_CACHE = SessionToolResultCache()
        return _DEFAULT_CACHE


def reset_session_tool_cache() -> None:
    global _DEFAULT_CACHE
    with _CACHE_LOCK:
        cache = _DEFAULT_CACHE
        _DEFAULT_CACHE = None
    if cache is not None:
        cache.clear()


__all__ = [
    "SessionToolResultCache",
    "get_session_tool_cache",
    "is_mutating_tool",
    "reset_session_tool_cache",
]
