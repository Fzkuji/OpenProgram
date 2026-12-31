"""One-time on-disk migrations for legacy memory workspaces.

Quarantined out of ``store.py`` so hot-path workspace resolution stays small
and readable while existing workspaces upgrade cleanly in place:

- moving pre-Markdown layout directories (``journal/``, ``wiki/``, ``.state/``,
  ``index.sqlite``) aside into a sibling ``*-superseded`` directory;
- rewriting legacy ``sources/`` footnote anchors into direct ``/s/<session>#<msg>``
  chat links;
- tightening legacy ``0644`` files and ``0755`` directories to owner-only
  ``0600`` / ``0700``.
"""
from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

# What the previous memory layer kept at the workspace root. None of it
# means anything to the current one, and left in place it would show up
# in every listing — one installation had 3934 wiki files.
_SUPERSEDED = ("journal", "wiki", ".state", "index.sqlite")


def _set_aside_superseded(base: Path) -> Path | None:
    """Move the previous layer's files out of the workspace, once.

    Moved rather than deleted, and to a sibling directory rather than a
    subdirectory: inside the workspace it would still be listed, and
    deleting someone's notes to make room for a new format is not a
    migration.
    """
    present = [name for name in _SUPERSEDED if (base / name).exists()]
    if not present:
        return None
    archive = base.parent / f"{base.name}-superseded"
    archive.mkdir(parents=True, exist_ok=True)
    for name in present:
        target = archive / name
        if target.exists():
            # A previous pass already saved a copy; leave it as the
            # record and drop the leftover rather than merging blindly.
            continue
        (base / name).rename(target)
    logger.info(
        "memory: moved the previous layout (%s) to %s",
        ", ".join(present), archive,
    )
    return archive


_OLD_SOURCE_LINK = re.compile(
    r"\]\((?:\.\./)*sources/(?P<provider>[^/)\s]+)/_v2/(?P<file>[^)#\s]+)\.md"
    r"#source-(?P<anchor>[0-9a-f]{16})\)"
)
_OLD_SOURCE_ID = re.compile(
    r'<a id="source-(?P<anchor>[0-9a-f]{16})"></a>\s*\n'
    r"<!-- source-id:(?P<ref>[^\s]+) -->"
)


def cite_chats_directly(base: Path) -> bool:
    """Point footnotes at the chat instead of the old ``sources/`` copy.

    Memory once archived every conversation it cited under ``sources/``
    and linked footnotes there. The chat history is that record, so each
    link becomes the cited message's chat link and the copy goes; Git
    keeps it. A citation whose original was never a chat here, such as an
    imported Claude Code transcript, becomes the link of a chat that does
    not exist, which shows as a deleted original.
    """
    from . import chat_references
    from .management.transaction import git_commit_state, workspace_write_lock
    from .markdown.parser import read_topic_text

    sources = base / "sources"
    if not sources.is_dir():
        return False
    with workspace_write_lock(base):
        if not sources.is_dir():
            return False
        refs: dict[str, str] = {}
        for archive in sources.rglob("*.md"):
            text = archive.read_text(encoding="utf-8", errors="replace")
            for match in _OLD_SOURCE_ID.finditer(text):
                refs[match.group("anchor")] = match.group("ref")

        def chat_link(match: re.Match[str]) -> str:
            value = refs.get(match.group("anchor"), "")
            provider, _, rest = value.partition("/")
            thread, _, message = rest.rpartition("/")
            if not (thread and message):
                thread = match.group("file")
                message = "source-" + match.group("anchor")
            if provider and provider != chat_references.PROVIDER:
                thread = f"{provider}-{thread}"
            return f"]({chat_references.link(chat_references.ref(thread, message))})"

        rewritten = 0
        candidates = [base / "MEMORY.md", base / "core.md"]
        for name in ("topics", "timeline"):
            if (base / name).is_dir():
                candidates.extend((base / name).rglob("*.md"))
        for path in candidates:
            if not path.is_file():
                continue
            text = read_topic_text(path)
            updated = _OLD_SOURCE_LINK.sub(chat_link, text)
            if updated != text:
                path.write_text(updated, encoding="utf-8")
                rewritten += 1
        shutil.rmtree(sources)
        try:
            git_commit_state(base, "memory: cite chats directly")
        except Exception as exc:  # noqa: BLE001 - history must not block memory
            logger.debug("memory: citation migration was not committed: %s", exc)
    logger.info(
        "memory: %s now cites chats directly (%d files rewritten)", base, rewritten,
    )
    return True


_MEMORY_FILE_MODE = 0o600
_MEMORY_DIR_MODE = 0o700
_permissions_migrated: set[Path] = set()


def restrict_workspace_permissions(base: Path) -> int:
    """Make an existing workspace owner-only. Returns files changed.

    A workspace created before memory files were owner-only is still full
    of 0644 transcripts, and nothing rewrites a file that is never edited
    again — so the modes have to be corrected in place rather than waiting
    for the next write to do it.

    Symlinks are skipped rather than followed: ``chmod`` through one
    changes whatever it points at, and a link planted in the workspace
    would be a way to have this walk re-mode a file outside it.
    """
    changed = 0
    for path in [base, *base.rglob("*")]:
        try:
            if path.is_symlink():
                continue
            mode = path.stat().st_mode & 0o777
            wanted = _MEMORY_DIR_MODE if path.is_dir() else _MEMORY_FILE_MODE
            if mode != wanted:
                path.chmod(wanted)
                changed += 1
        except OSError:
            # One unreadable file does not justify leaving the rest of the
            # workspace world-readable.
            continue
    return changed


def _owner_only_marker(base: Path) -> Path:
    """Left in a workspace once every path in it is owner-only."""
    return base / ".git" / "openprogram-owner-only"


def _migrate_permissions_once(base: Path) -> None:
    # Once per workspace, not per process: the walk stats every path, and
    # a worker start would pay for it every time.
    if base in _permissions_migrated:
        return
    _permissions_migrated.add(base)
    marker = _owner_only_marker(base)
    if marker.is_file():
        return
    changed = restrict_workspace_permissions(base)
    if changed:
        logger.info(
            "memory: restricted %d workspace path(s) to owner-only", changed,
        )
    try:
        if marker.parent.is_dir():
            marker.touch(mode=_MEMORY_FILE_MODE)
    except OSError:
        pass


__all__ = [
    "_MEMORY_DIR_MODE",
    "_MEMORY_FILE_MODE",
    "_SUPERSEDED",
    "_migrate_permissions_once",
    "_owner_only_marker",
    "_permissions_migrated",
    "_set_aside_superseded",
    "cite_chats_directly",
    "restrict_workspace_permissions",
]
