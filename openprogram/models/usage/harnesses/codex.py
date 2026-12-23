"""Codex's session files: ``<home>/sessions`` and ``<home>/archived_sessions``,
``rollout-*.jsonl`` and the zstd archives ``rollout-*.jsonl.zst``.

One call is a ``token_usage_record``, keyed by its ``response_id``. A file
written before Codex had those records counts each ``token_count`` event's
``last_token_usage`` instead, skipping a snapshot whose running total did
not move. In newer files each record comes before its ``token_count``, so
once a file has shown a record its counts are not billed. ``token_count``
also carries the plan windows (``rate_limits``) at the time it was written;
the app-server's live reading (``runtime/harnesses/codex/rate_limits.py``)
is the other source, and the store keeps the newer. Only the plan's own
limit family (``limit_id`` ``codex``, or none) counts.

After yetone/magpie ``internal/sessions/codex_usage.go``, ``codex_fork.go``,
``codex.go`` and ``codex_resume.go`` (MIT License, Copyright (c) yetone):

* A fork (``forked_from_id`` in its ``session_meta``) begins with every line
  of its parent's, stamped when the fork wrote them: a ``token_count`` whose
  two counters the parent's rollout holds is a copy and not counted again,
  until the fork's first turn the parent never had.
* A ``compacted`` line's ``latest_token_usage_record`` is its compaction's
  call, counted once with the record it repeats.
* Each call is the model of the turn it was made in (``turn_context``).
* A subagent's rollout (``source.subagent.thread_spawn``) counts under its
  parent thread.
* The resume command names the provider the thread was saved on when that
  isn't the one Codex uses now and Codex knows it (``-c model_provider=``).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Iterable, Iterator, Optional

from .common import cut_prompt, in_folder, parse_ts, real_homes, started_by
from .store import Batch, Call


def _plan_family(limit_id: object) -> bool:
    """Whether a ``rate_limits`` reading is the plan's own family (none named counts)."""
    return not limit_id or str(limit_id).strip().lower().replace("-", "_") == "codex"


AGENT = "codex"
LABEL = "Codex"
PROVIDER = "openai"

_PREAMBLES = ("<", "# AGENTS.md")


def homes() -> list[Path]:
    configured = os.environ.get("CODEX_HOME")
    return real_homes([Path(configured).expanduser()] if configured else [Path.home() / ".codex"])


def files(home: Path) -> Iterator[tuple[str, bool]]:
    """Every rollout under ``home``; of a plain file and its zstd twin, the plain one."""
    for top in ("sessions", "archived_sessions"):
        root = home / top
        if not root.is_dir():
            continue
        for dirpath, _dirnames, names in os.walk(root, followlinks=True):
            plain = {n for n in names if n.endswith(".jsonl")}
            for name in names:
                if not name.startswith("rollout-"):
                    continue
                if name.endswith(".jsonl") or (name.endswith(".jsonl.zst") and name[:-4] not in plain):
                    yield os.path.join(dirpath, name), True


def titles(home: Path) -> dict[str, str]:
    """Session names from ``session_index.jsonl``; the newest line wins."""
    names: dict[str, str] = {}
    try:
        with open(home / "session_index.jsonl", "rb") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("id") and isinstance(d.get("thread_name"), str) and d["thread_name"].strip():
                    names[d["id"]] = d["thread_name"].strip()
    except OSError:
        pass
    return names


_MARKERS = (b'"session_meta"', b'"turn_context"', b'"thread_settings_applied"',
            b'"token_usage_record"', b'"token_count"', b'"compacted"', b'"task_started"')

#: Providers every Codex has (magpie ``codexBuiltinProviders``).
BUILTIN_PROVIDERS = ("openai", "amazon-bedrock", "amazon-bedrock-runtime", "gcp", "ollama", "lmstudio")


def _config(home: Path) -> dict:
    try:
        import tomllib
        return tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 - no config: Codex's defaults
        return {}


def resume_command(session_id: str, cwd: str | None) -> str:
    """``codex resume <id>``, on the provider the thread was saved on when that
    isn't the one Codex uses now and Codex knows it (magpie ``ResumeNow``)."""
    from openprogram.state.store.session.external_import.codex_threads import saved_provider
    run = f"codex resume {shlex.quote(session_id)}"
    home = next(iter(homes()), None)
    was = saved_provider(home, session_id) if home is not None else None
    if was:
        config = _config(home)
        known = was in BUILTIN_PROVIDERS or was in (config.get("model_providers") or {})
        if was != (config.get("model_provider") or "openai") and known and re.fullmatch(r"[A-Za-z0-9_.-]+", was):
            run = f"codex resume -c model_provider={was} {shlex.quote(session_id)}"
    return in_folder(cwd, run, started_by(AGENT))


# Forks (magpie codex_fork.go)

#: How many parents' checkpoints are kept read (magpie ``codexForksKept``).
FORKS_KEPT = 8
_forks: dict[tuple[str, int, int], tuple[set, set]] = {}


def _checkpoint(info: dict) -> Optional[str]:
    total, last = info.get("total_token_usage"), info.get("last_token_usage")
    if not isinstance(total, dict) or not isinstance(last, dict):
        return None
    return json.dumps([total, last], sort_keys=True)


def _parent_rollout(path: str, parent: str) -> Optional[str]:
    if not parent or any(c in parent for c in "/\\*?["):
        return None
    home = Path(path)
    while home.name not in ("sessions", "archived_sessions") and home != home.parent:
        home = home.parent
    for top in ("sessions", "archived_sessions"):
        for found in sorted((home.parent / top).glob(f"**/rollout-*{parent}*.jsonl*")):
            if str(found) != path:
                return str(found)
    return None


def _parent_marks(path: str) -> tuple[set, set]:
    """A parent rollout's checkpoints and turn ids."""
    try:
        stat = os.stat(path)
    except OSError:
        return set(), set()
    key = (path, stat.st_size, stat.st_mtime_ns)
    if key in _forks:
        return _forks[key]
    marks, turns = set(), set()
    try:
        from openprogram.state.store.session.external_import.codex import open_rollout
        with open_rollout(Path(path)) as fh:
            for line in fh:
                if '"token_count"' not in line and '"turn_id"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                p = d.get("payload") if isinstance(d, dict) else None
                if not isinstance(p, dict):
                    continue
                if (d.get("type") == "turn_context" or p.get("type") == "task_started") and p.get("turn_id"):
                    turns.add(p["turn_id"])
                elif p.get("type") == "token_count" and isinstance(p.get("info"), dict):
                    mark = _checkpoint(p["info"])
                    if mark:
                        marks.add(mark)
    except OSError:
        return set(), set()
    _forks[key] = (marks, turns)
    while len(_forks) > FORKS_KEPT:
        _forks.pop(next(iter(_forks)))
    return marks, turns


def _copied(state: dict, info: dict) -> bool:
    """A token_count a fork copied from its parent."""
    if not state.get("copying"):
        return False
    mark = _checkpoint(info)
    return bool(mark) and mark in _parent_marks(state["copying"])[0]


def _own_turn(state: dict, turn: object) -> None:
    """A turn the parent never had ends the fork's copies."""
    if state.get("copying") and isinstance(turn, str) and turn and turn not in _parent_marks(state["copying"])[1]:
        state.pop("copying", None)


def _parent_thread(source: object) -> Optional[str]:
    """The thread a subagent's rollout was spawned from (magpie ``codexSource``)."""
    spawn = ((source.get("subagent") or {}) if isinstance(source, dict) else {})
    spawn = spawn.get("thread_spawn") if isinstance(spawn, dict) else None
    parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    return parent if isinstance(parent, str) and parent else None


def parse(path: str, lines: Iterable[bytes], state: dict, batch: Batch, main: bool) -> None:
    for idx, line in enumerate(lines, 1):
        if (idx & 255) == 0:
            time.sleep(0)
        if not any(m in line for m in _MARKERS):
            if state.get("prompt") or b'"user"' not in line:
                continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        p = d.get("payload")
        if not isinstance(p, dict):
            continue
        kind = d.get("type")
        sub = p.get("type")
        if kind == "session_meta":
            if state.get("thread"):
                continue  # a fork repeats its parent's meta after its own
            state["thread"] = p.get("id") or p.get("session_id")
            state["client"] = p.get("originator")
            parent = _parent_thread(p.get("source"))
            if parent:
                # a subagent's calls are its lead's
                state["thread"], state["subagent"] = parent, True
            else:
                git = p.get("git") if isinstance(p.get("git"), dict) else {}
                batch.session(state["thread"], path=path, cwd=p.get("cwd"), client=p.get("originator"),
                              branch=git.get("branch"))
            if p.get("forked_from_id"):
                state["copying"] = _parent_rollout(path, str(p["forked_from_id"]))
        elif kind == "turn_context":
            _own_turn(state, p.get("turn_id"))
            if p.get("model"):
                state["model"] = p["model"]
        elif kind == "event_msg" and sub == "task_started":
            _own_turn(state, p.get("turn_id"))
        elif kind == "compacted":
            record = p.get("latest_token_usage_record")
            if isinstance(record, dict) and record.get("response_id") \
                    and record["response_id"] == p.get("compaction_response_id"):
                _call(batch, state, f"r:{record['response_id']}", d.get("timestamp"), record.get("usage"))
        elif kind == "event_msg" and sub == "thread_settings_applied":
            settings = p.get("thread_settings") if isinstance(p.get("thread_settings"), dict) else {}
            if settings.get("model"):
                state["model"] = settings["model"]
            if "service_tier" in settings:
                state["speed"] = "fast" if settings.get("service_tier") in ("priority", "fast") else ""
        elif kind == "token_usage_record":
            state["records"] = True
            usage = p.get("usage")
            key = p.get("response_id") or f"{p.get('thread_id')}:{p.get('turn_id')}:{d.get('ordinal')}"
            _call(batch, state, f"r:{key}", d.get("timestamp"), usage)
        elif kind == "event_msg" and sub == "token_count":
            ts = parse_ts(d.get("timestamp"))
            limits = p.get("rate_limits")
            if isinstance(limits, dict) and ts is not None and _plan_family(limits.get("limit_id")):
                batch.observe_quota(ts, limits)
            info = p.get("info")
            if state.get("records") or not isinstance(info, dict):
                continue
            last = info.get("last_token_usage")
            total = (info.get("total_token_usage") or {}).get("total_tokens")
            if total is not None and total == state.get("total"):
                continue
            state["total"] = total
            if _copied(state, info):
                continue  # the parent's call, copied into this fork
            if isinstance(last, dict) and last.get("total_tokens"):
                _call(batch, state, f"c:{d.get('timestamp')}:{last.get('total_tokens')}", d.get("timestamp"), last)
        elif kind == "response_item" and sub == "message" and p.get("role") == "user" and not state.get("prompt"):
            text = "\n".join(
                part.get("text", "") for part in p.get("content") or []
                if isinstance(part, dict) and part.get("type") in ("input_text", "text")
            ).strip()
            if text and not text.startswith(_PREAMBLES) and state.get("thread") and not state.get("subagent"):
                state["prompt"] = True
                batch.session(state["thread"], first_prompt=cut_prompt(text))


def _call(batch: Batch, state: dict, key: str, timestamp, usage) -> None:
    ts = parse_ts(timestamp)
    if ts is None or not isinstance(usage, dict) or not state.get("model"):
        return
    cached = int(usage.get("cached_input_tokens") or 0)
    written = int(usage.get("cache_write_input_tokens") or 0)
    total_input = int(usage.get("input_tokens") or 0)
    batch.calls.append(Call(
        key=key, session=state.get("thread"), ts=ts, model=state["model"],
        speed=state.get("speed") or "", client=state.get("client"),
        input=max(0, total_input - cached - written),
        cache_read=cached, cache_write=written,
        output=int(usage.get("output_tokens") or 0),
    ))
