"""Organize the Topic files that changed since the last organize pass.

Writing only adds; organizing merges, splits and relinks. It is its own
pass, never part of a write: the nightly scheduler runs it, and so does the
idle watcher once enough writes have gathered (the thresholds in
``runtime.state``). A pass reads the Git history of the memory, takes the
Topic files changed since the commit the previous pass ran up to, adds the
files those link to or are linked from, and organizes that set in chunks
small enough for one run each. Nothing changed means no model call.

The design follows Codex CLI's memories, whose consolidation phase reads
only the diff since its last run and does not start when it is empty.
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .management import load_memory_config, organize_topics
from .management.api import changed_files_from_audit, resolve_writer_agent
from .management.config import MemoryConfig
from .management.transaction import (
    TransactionError,
    git_commit_state,
    workspace_write_lock,
)
from .markdown.parser import read_topic_text
from .markdown.syntax import LINK
from .runtime.online import OnlineMemoryRuntime

logger = logging.getLogger(__name__)

#: With no pass recorded yet, the files changed by this many recent commits.
FIRST_RUN_COMMITS = 20
#: The most files one organize run is given.
CHUNK_FILES = 8
#: Linked files added to a scope, the most linked first.
MAX_LINKED = 4


def max_turns_for(files: int) -> int:
    """Steps one organize run gets for ``files`` files."""
    return min(8 + 3 * files, 60)


def _git(root: Path, *args: str) -> str | None:
    """A git command's output in ``root``, or None when it fails."""
    try:
        done = subprocess.run(
            ["git", *args], cwd=root, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def head(root: Path) -> str | None:
    value = _git(root, "rev-parse", "--verify", "-q", "HEAD")
    return value.strip() if value else None


def changed_topics(root: Path, since: str | None) -> set[str]:
    """Topic files changed between ``since`` and HEAD that still exist.

    Without a usable ``since``, the files the last
    :data:`FIRST_RUN_COMMITS` commits touching Topics changed.
    """
    root = Path(root)
    if since and _git(root, "cat-file", "-e", f"{since}^{{commit}}") is not None:
        out = _git(root, "diff", "--name-only", since, "HEAD", "--", "topics/")
    else:
        out = _git(
            root, "log", f"-n{FIRST_RUN_COMMITS}", "--name-only", "--format=",
            "--", "topics/",
        )
    return {
        line.strip() for line in (out or "").splitlines()
        if line.strip().endswith(".md") and (root / line.strip()).is_file()
    }


def topic_links(root: Path) -> dict[str, set[str]]:
    """Each Topic file's relative links to other Topic files."""
    root = Path(root)
    edges: dict[str, set[str]] = {}
    for path in sorted((root / "topics").rglob("*.md")):
        source = path.relative_to(root).as_posix()
        try:
            text = read_topic_text(path, lossy=True)
        except OSError:
            continue
        for match in LINK.finditer(text):
            target = match.group(2).strip().split("#", 1)[0]
            if not target.endswith(".md") or "://" in target or target.startswith("/"):
                continue
            joined = os.path.normpath(os.path.join(os.path.dirname(source), target))
            joined = joined.replace(os.sep, "/")
            if joined.startswith("topics/") and joined != source:
                edges.setdefault(source, set()).add(joined)
    return edges


def rank_organize_scope(
    root: Path,
    paths: Iterable[str],
    *,
    now: datetime | None = None,
) -> list[str]:
    """Order organize scope paths by recall/citation utility and cleanup priority.

    Topics with frequently recalled blocks or stale never-cited cleanup
    candidates come first so budget-capped passes prioritize high-impact work.
    When no usage data exists, ties break alphabetically (exact legacy order).
    """
    unique = sorted(set(paths))
    if len(unique) <= 1:
        return unique
    try:
        from .runtime import recall_usage

        usage = recall_usage.classify_usage(root, unique, now=now)
        scores = dict(usage.get("topic_scores") or {})
        for topic, score in recall_usage.topic_utilities(root, now=now).items():
            if topic in unique:
                scores[topic] = scores.get(topic, 0.0) + score
    except Exception:  # noqa: BLE001 - ranking falls back cleanly to path order
        return unique
    if not any(scores.get(path, 0.0) > 0.0 for path in unique):
        return unique
    return sorted(unique, key=lambda path: (-scores.get(path, 0.0), path))


def _core_exceeds_budget(root: Path, budget_tokens: int) -> bool:
    """Whether ``topics/core.md`` stripped text exceeds ``budget_tokens``."""
    master = root / "topics" / "core.md"
    if not master.is_file() or budget_tokens <= 0:
        return False
    try:
        from openprogram.state.tokenizer import o200k
        from .runtime import memory_guide

        stripped = memory_guide.without_evidence(read_topic_text(master, lossy=True))
        return len(o200k().encode(stripped, disallowed_special=())) > budget_tokens
    except Exception:  # noqa: BLE001
        return False


def _layer_context_for(root: Path) -> str:
    """Identify whether ``root`` is the personal workspace or a project workspace."""
    try:
        from . import project_layer, store

        resolved = Path(root).resolve()
        if project_layer.active_root() is not None and project_layer.active_root() == resolved:
            project_name = resolved.parent.name if resolved.name == "memory" else resolved.name
            return (
                f"Workspace scope: PROJECT memory (`{project_name}`). Keep only "
                "project-specific knowledge and project-wide standing rules here; "
                "do not store personal cross-project preferences in `topics/core.md`."
            )
        personal = store.root().resolve()
        if resolved != personal and resolved.name == "memory" and resolved.parent.parent.name == "projects":
            return (
                f"Workspace scope: PROJECT memory (`{resolved.parent.name}`). Keep only "
                "project-specific knowledge and project-wide standing rules here; "
                "do not store personal cross-project preferences in `topics/core.md`."
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory organize: failed to infer project layer context for %s: %s", root, exc)
    return (
        "Workspace scope: PERSONAL memory (shared across all projects). Keep owner "
        "identity, cross-project preferences, personal notes, and global standing rules here."
    )


def organize_scope(
    root: Path,
    since: str | None,
    pending: Iterable[str] = (),
    *,
    now: datetime | None = None,
    core_max_tokens: int | None = None,
) -> list[str]:
    """What a pass organizes: the changed files, the files a previous pass
    left, up to :data:`MAX_LINKED` files linked to or from them, and
    ``topics/core.md`` only when a non-core hot block qualifies for promotion
    or ``topics/core.md`` exceeds ``core_max_tokens``."""
    root = Path(root)
    changed = changed_topics(root, since) | {
        path for path in pending if (root / path).is_file()
    }
    if not changed:
        return []
    linked: Counter[str] = Counter()
    for source, targets in topic_links(root).items():
        for target in targets:
            if source in changed and target not in changed and (root / target).is_file():
                linked[target] += 1
            if target in changed and source not in changed:
                linked[source] += 1
    extra = [
        path for path, _ in sorted(linked.items(), key=lambda kv: (-kv[1], kv[0]))
    ][:MAX_LINKED]
    scope = set(changed) | set(extra)
    if "topics/core.md" not in scope and (root / "topics" / "core.md").is_file():
        budget = (
            load_memory_config().core_max_tokens
            if core_max_tokens is None else core_max_tokens
        )
        over_budget = _core_exceeds_budget(root, budget)
        has_promotion = False
        if not over_budget:
            try:
                from .runtime import recall_usage

                usage = recall_usage.classify_usage(
                    root, [*scope, "topics/core.md"], now=now,
                )
                has_promotion = any(
                    not item["in_core"] and item["topic"] in scope
                    for item in usage.get("hot_blocks") or ()
                )
            except Exception:  # noqa: BLE001
                logger.debug("memory: usage scope check skipped", exc_info=True)
        if has_promotion or over_budget:
            scope.add("topics/core.md")
    return rank_organize_scope(root, scope, now=now)


def chunks(paths: list[str], size: int = CHUNK_FILES) -> list[list[str]]:
    return [paths[index:index + size] for index in range(0, len(paths), size)]


def organize_changed(
    root: Path,
    *,
    agent: Any = None,
    model: str | None = None,
    force: bool = False,
    now: datetime | None = None,
    config: MemoryConfig | None = None,
) -> dict[str, Any]:
    """Organize what changed since the last pass. The caller holds the
    workspace write lock.

    Unforced, it does nothing until the write counters say a pass is due.
    The counters, the commit the pass reached and the files it did not
    finish are saved however the pass ends, so a failed pass waits for the
    next trigger instead of running again on every write. A run that stops
    at its step cap keeps its edits and counts as done.
    """
    root = Path(root)
    now = now or datetime.now(timezone.utc)
    runtime = OnlineMemoryRuntime(root, token_counter=len)
    if not force and not runtime.organize_due(now):
        return {"status": "not_due", "topics": 0, "changed_files": []}
    from .budget import organize_capped

    if organize_capped(root):
        # This memory used today's organizing budget. Nothing is reset, so
        # the pass is still due tomorrow and starts where it would have.
        return {"status": "capped", "topics": 0, "changed_files": []}
    state = runtime.store.load()
    base = config or load_memory_config()
    scope = organize_scope(
        root, state.last_organized_commit, state.organize_pending,
        now=now, core_max_tokens=base.core_max_tokens,
    )
    audit: list[dict[str, Any]] = []
    left: list[str] = []
    failure: BaseException | None = None
    parts = chunks(scope)
    done = 0
    layer_context = _layer_context_for(root)
    for index, part in enumerate(parts):
        if index and organize_capped(root):
            # The budget ran out mid-pass: the rest waits for tomorrow,
            # first in line.
            left = [path for rest in parts[index:] for path in rest]
            break
        try:
            if agent is None:
                agent = resolve_writer_agent(model)
            part_config = replace(base, max_turns=max_turns_for(len(part)))
            try:
                audit += organize_topics(
                    root, agent=agent, touched=set(part),
                    config=part_config,
                    layer_context=layer_context,
                )
            except TypeError as exc:
                if "layer_context" not in str(exc):
                    raise
                audit += organize_topics(
                    root, agent=agent, touched=set(part),
                    config=part_config,
                )
            git_commit_state(root, f"memory: organize {len(part)} topics")
            done += 1
        except Exception as exc:  # noqa: BLE001 - recorded below, retried next trigger
            failure = exc
            left = [path for rest in parts[index:] for path in rest]
            logger.warning(
                "memory: organizing %d topics failed, %d left for the next pass: %s",
                len(part), len(left), exc,
            )
            break
    state = runtime.store.load()
    state.local_batches = 0
    state.local_tokens = 0
    state.write_commits_since_global = 0
    state.last_global_at = now.isoformat()
    state.last_organized_commit = head(root) or state.last_organized_commit
    state.organize_pending = left
    runtime.store.save(state)
    if isinstance(failure, TransactionError) and failure.code == "CONCURRENT_UPDATE":
        raise failure
    changed = changed_files_from_audit(audit)

    usage_pruned = 0
    try:
        from .runtime import recall_usage

        usage_pruned = recall_usage.prune_missing(root)
    except Exception:
        logger.debug("memory recall usage prune skipped", exc_info=True)

    return {
        "status": "failed" if failure is not None else "ok",
        "topics": len(scope),
        "runs": done,
        "changed_files": changed,
        "usage_pruned": usage_pruned,
        **({"error": str(failure)} if failure is not None else {}),
    }


def organize_if_due(*, model: str | None = None) -> dict[str, Any]:
    """The threshold trigger: organize the current memory when enough writes
    have gathered. Reads one state file and returns when none have."""
    from . import is_enabled, store

    if not is_enabled():
        return {"status": "disabled"}
    root = store.ensure()
    if not OnlineMemoryRuntime(root, token_counter=len).organize_due():
        return {"status": "not_due"}
    from .budget import organize_capped

    if organize_capped(root):
        return {"status": "capped"}
    try:
        with workspace_write_lock(root, timeout_s=5.0):
            return organize_changed(root, model=model)
    except TransactionError as exc:
        if exc.code == "CONCURRENT_UPDATE":
            return {"status": "busy"}
        raise
