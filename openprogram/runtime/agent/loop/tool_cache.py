"""Session-scoped LRU cache for pure read-only tool calls with stat fingerprinting & write invalidation."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.models.providers.types import AgentToolResult
from openprogram.runtime.tool_calls.resources import local_path, remote_path, write_epoch
from openprogram.runtime.tool_calls.threads import run_in_thread
from openprogram.state.worktree.context import current_worktree_path

_PATH_ARG_KEYS = ("path", "file_path", "target", "directory", "root", "file", "cwd", "workdir")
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


def _proxy_target(name: str, args: Any) -> tuple[str, Any] | None:
    """Resolve a generic proxy call (e.g. ``tool_search(call=..., arguments=...)``) to its target."""
    if not isinstance(args, Mapping):
        return None
    from openprogram.runtime.permissions import tool_profiles

    unwrapped = tool_profiles.unwrap_proxy(name, args)
    if unwrapped is None:
        return None
    return unwrapped[1], unwrapped[2]


def _is_direct_mutating(name: str, args: Any = None) -> bool:
    norm = str(name or "").strip().lower()
    if norm not in _MUTATING_TOOLS:
        return False
    if norm == "bash" and isinstance(args, Mapping):
        from openprogram.runtime.permissions.rule import bash_reads_only

        return not bash_reads_only(args)
    return True


def is_mutating_tool(name: str, args: Any = None) -> bool:
    if _is_direct_mutating(name, args):
        return True
    if not isinstance(args, Mapping):
        return False
    from openprogram.runtime.permissions import tool_profiles

    for step, step_args in tool_profiles.named_call_steps(name, args):
        if _is_direct_mutating(step.tool.name, step_args):
            return True
    return False


def _canonical_args(args: Any) -> str:
    scoped = (current_worktree_path(), args or {})
    try:
        return json.dumps(scoped, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        return repr(scoped)


def _path_arguments(args: Any) -> tuple[str, ...]:
    if not isinstance(args, dict):
        return ()
    values = [args.get(key) for key in _PATH_ARG_KEYS]
    if isinstance(args.get("paths"), (tuple, list)):
        values.extend(args["paths"])
    return tuple(value for value in values if isinstance(value, str) and value.strip())


def local_files(args: Any) -> bool:
    from openprogram.host.machines.remote import remote_fs

    return remote_fs() is None and not any(remote_path(value) for value in _path_arguments(args))


def _local_input(tool_name: str, args: Any) -> bool:
    return tool_name.strip().lower() not in {"glob", "grep", "list"} and local_files(args)


def _extract_paths(args: Any) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(local_path(value) for value in _path_arguments(args)))


#: Text and media that all kept results hold together, in characters.
MOST_CHARACTERS = 16_000_000

_Fingerprint = tuple[tuple[str, int, int, int, int, int], ...]


def _stat_fingerprint(paths: tuple[Path, ...]) -> _Fingerprint:
    out = []
    for path in paths:
        try:
            st = os.stat(filesystem_path(path))
            out.append((str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        except OSError:
            out.append((str(path), -1, -1, -1, -1, -1))
    return tuple(out)


def read_stamp(args: Any) -> tuple[int, _Fingerprint]:
    """For a read started ahead of its turn, include local writers and external replacements."""
    return write_epoch(), _stat_fingerprint(_extract_paths(args))


@dataclass
class _CacheEntry:
    session_id: str
    tool_name: str
    args_key: str
    paths: tuple[Path, ...]
    fingerprint: _Fingerprint
    result: Any
    write_epoch: int
    characters: int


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
                if doc.get("kind") == "tool_result":
                    return AgentToolResult.model_validate(doc["result"])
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
            typed = isinstance(result, AgentToolResult)
            encoded_res = json.dumps(
                {
                    "epoch": epoch,
                    "fp": fp,
                    "kind": "tool_result" if typed else "value",
                    "result": result.model_dump(mode="json") if typed else result,
                },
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

    def _get_l1(self, sid: str, tname: str, akey: str, paths: tuple[Path, ...]) -> tuple[bool, Any]:
        key = (sid, tname, akey)
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            return False, None
        current_fp = _stat_fingerprint(paths)
        with self._lock:
            entry2 = self._entries.get(key)
            if entry2 is not entry:
                self._misses += 1
                return True, None
            if current_fp != entry2.fingerprint or (
                _is_cross_file_semantic_tool(tname) and entry2.write_epoch != write_epoch()
            ):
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
        if not _local_input(tname, args):
            return None
        akey = _canonical_args(args)
        paths = _extract_paths(args)
        found, l1_val = self._get_l1(sid, tname, akey, paths)
        if found:
            return l1_val
        fp = _stat_fingerprint(paths)
        l2_val = self._l2_get(sid, tname, akey, paths, fp)
        if l2_val is not None:
            self._keep(sid, tname, akey, paths, fp, l2_val)
            with self._lock:
                self._hits += 1
            return l2_val
        with self._lock:
            self._misses += 1
        return None

    async def aget(self, session_id: str | None, tool_name: str, args: Any) -> Any | None:
        return await asyncio.to_thread(self.get, session_id, tool_name, args)

    def _keep(self, sid: str, tname: str, akey: str, paths: tuple[Path, ...], fp: _Fingerprint, result: Any) -> None:
        """Keep ``result`` as the one used last, and let those unused longest go beyond either limit."""
        key = (sid, tname, akey)
        entry = _CacheEntry(
            session_id=sid,
            tool_name=tname,
            args_key=akey,
            paths=paths,
            fingerprint=fp,
            result=result,
            write_epoch=write_epoch(),
            characters=len(repr(result)),
        )
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            held = sum(kept.characters for kept in self._entries.values())
            while len(self._entries) > self.max_entries or held > MOST_CHARACTERS:
                held -= self._entries.popitem(last=False)[1].characters

    def put(self, session_id: str | None, tool_name: str, args: Any, result: Any) -> None:
        if not session_id:
            return
        tname = str(tool_name or "")
        if not _local_input(tname, args):
            return
        sid = str(session_id)
        akey = _canonical_args(args)
        paths = _extract_paths(args)
        fp = _stat_fingerprint(paths)
        self._keep(sid, tname, akey, paths, fp, result)
        self._l2_put(sid, tname, akey, paths, fp, result)

    async def aput(self, session_id: str | None, tool_name: str, args: Any, result: Any) -> None:
        # A cancelled publication can still be statting the file in its thread.
        await run_in_thread(lambda: self.put(session_id, tool_name, args, result))

    def invalidate_path(self, session_id: str, path: Path | str) -> int:
        sid = str(session_id or "_default")
        try:
            target = local_path(str(path))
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
        target = _proxy_target(tool_name, args)
        if target is not None:
            tool_name, args = target
        if not force and not is_mutating_tool(tool_name, args):
            return 0
        if str(tool_name or "").strip().lower() in _SESSION_WIDE_MUTATORS:
            return self.invalidate_session(session_id)
        if isinstance(args, Mapping):
            from openprogram.runtime.permissions import tool_profiles

            steps = tool_profiles.named_call_steps(tool_name, args)
            for step, step_args in steps:
                if _is_direct_mutating(step.tool.name, step_args):
                    if str(step.tool.name or "").strip().lower() in _SESSION_WIDE_MUTATORS:
                        return self.invalidate_session(session_id)
                    tool_name, args = step.tool.name, step_args
                    break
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
