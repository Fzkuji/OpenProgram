"""The writer's tools for transactional memory edits."""

from __future__ import annotations

import glob as _glob
import json
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..markdown.parser import read_topic_text
from . import filing
from .guidance import repair_guidance
from .patching import apply_memory_changes
from .workspace import MemoryWorkspace

@dataclass(frozen=True)
class ManagedTool:
    """One tool the writer may call: its JSON Schema and its handler.

    The handler takes the call's arguments and returns
    ``{"content": [{"type": "text", "text": ...}], "is_error": bool}``.
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def tool(name: str, description: str, input_schema: dict[str, Any]):
    """Declare the function below as the handler of a :class:`ManagedTool`."""

    def declare(handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]) -> ManagedTool:
        return ManagedTool(name, description, input_schema, handler)

    return declare


MOVE_DESCRIPTION = (
    "File Topic notes into folders: move each `from` path to its `to` path, "
    "all in one call. Paths are workspace-relative and under topics/, such "
    "as topics/career/acme-interview.md to "
    "topics/career/companies/acme/interview.md. Missing folders are created "
    "and emptied ones removed. No byte of a moved file changes; the Runtime "
    "rewrites the links and the MEMORY.md paths that pointed at the old "
    "location. This is the way to regroup notes; it also works on files "
    "marked read-only."
)
MOVE_SCHEMA = {
    "type": "object",
    "properties": {
        "moves": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                },
                "required": ["from", "to"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["moves"],
    "additionalProperties": False,
}


APPLY_RECORDS_DESCRIPTION = (
    "Apply structured memory record changes under topics/**/*.md in one atomic "
    "batch: create_record, update_record, delete_record, or move_records. The "
    "Runtime formats paragraphs, evidence footnotes, and stable ^block-ids "
    "deterministically, eliminating manual Markdown/footnote syntax errors. "
    "Prefer this over Write/Edit for all Topic file updates."
)
APPLY_RECORDS_SCHEMA = {
    "type": "object",
    "properties": {
        "memory_changes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": [
                            "create_record",
                            "update_record",
                            "delete_record",
                            "move_records",
                        ],
                    },
                    "memory_id": {"type": "string"},
                    "memory_ids": {"type": "array", "items": {"type": "string"}},
                    "destination": {
                        "type": "object",
                        "properties": {
                            "topic_path": {"type": "string"},
                            "headings": {"type": "array", "items": {"type": "string"}},
                            "position": {
                                "type": "string",
                                "enum": ["start", "end", "before", "after"],
                            },
                            "anchor_memory_id": {"type": "string"},
                        },
                        "required": ["topic_path", "headings", "position"],
                        "additionalProperties": False,
                    },
                    "content": {"type": "string"},
                    "time": {
                        "type": "string",
                        "description": "YYYY, YYYY-MM, YYYY-MM-DD, or undated",
                    },
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "source": {"type": "string"},
                                "label": {"type": "string"},
                            },
                            "required": ["source", "label"],
                            "additionalProperties": False,
                        },
                    },
                    "source_refs": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": ["op"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["memory_changes"],
    "additionalProperties": False,
}

#: The most files one Read, or edits one Edit, takes.
MAX_BATCH = 20

READ_DESCRIPTION = (
    "Read UTF-8 text files in the memory workspace. Pass `file_paths` to "
    "read every file you need in one call (each is returned under a "
    "`===== path =====` line), or `file_path` for a single file."
)
READ_SCHEMA = {
    "type": "object",
    "properties": {
        "file_path": {"type": "string"},
        "file_paths": {"type": "array", "items": {"type": "string"}},
    },
    "additionalProperties": False,
}
EDIT_DESCRIPTION = (
    "Replace exact text in files of the memory workspace. Pass `edits`, a "
    "list of {file_path, old_string, new_string, replace_all?}, to make "
    "every change you have decided on in one call, across files; they "
    "apply in order, and if one does not apply none is saved. Or pass "
    "file_path, old_string and new_string for a single change."
)
_ONE_EDIT = {
    "file_path": {"type": "string"},
    "old_string": {"type": "string"},
    "new_string": {"type": "string"},
    "replace_all": {"type": "boolean"},
}
EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        **_ONE_EDIT,
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": _ONE_EDIT,
                "required": ["file_path", "old_string", "new_string"],
                "additionalProperties": False,
            },
        },
    },
    "additionalProperties": False,
}


def management_tools(
    workspace: MemoryWorkspace,
    audit: list[dict[str, Any]],
) -> list[Any]:
    def _result(tool_name: str, arguments: dict[str, Any], operation) -> dict[str, Any]:
        record: dict[str, Any] = {
            "round": len(audit), "tool": tool_name, "arguments": arguments,
        }
        try:
            output = str(operation())
            record.update({"status": "ok", "output": output[:1000]})
        except Exception as exc:
            output = f"{type(exc).__name__}: {exc}"
            record.update({"status": "error", "output": output})
        audit.append(record)
        return {
            "content": [{"type": "text", "text": output or "(no output)"}],
            "is_error": record["status"] == "error",
        }

    def _checked(relative: Path, output: str) -> str:
        """Append what the memory checks say about the edit just made.

        The turn is checked as a whole when it ends, and one broken rule
        discards all of it. Checking here, while the writer still holds the
        file, turns that into a fix in the next call.
        """
        if not relative.parts or relative.parts[0] != "topics":
            return output
        problem = workspace.check_edits(getattr(workspace, "turn_baseline", None))
        if problem is None:
            misfiled = filing.advice(
                workspace.stage_dir / "topics",
                Path(*relative.parts[1:]).as_posix(),
            ) if len(relative.parts) > 1 else ""
            return f"{output}\n\n{misfiled}" if misfiled else output
        advice = repair_guidance(problem)
        return (
            f"{output}\n\nThe edit is saved, but the topic files fail the "
            f"memory checks as they stand:\n{problem}"
            + (f"\n\n{advice}" if advice else "")
            + "\n\nFix it before you finish: when the turn ends, every edit "
            "in it is discarded if this is still wrong."
        )

    def _writable(relative: Path) -> bool:
        """The files the writer authors: Topic Markdown and the map."""
        parts = relative.parts
        if parts == ("MEMORY.md",):
            return True
        return len(parts) > 1 and parts[0] == "topics" and relative.suffix == ".md"

    def _path(raw: Any, *, writable: bool = False) -> tuple[Path, Path]:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("file_path is required")
        stage_root = workspace.stage_dir.resolve()
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = stage_root / candidate
        resolved = candidate.resolve()
        try:
            relative = resolved.relative_to(stage_root)
        except ValueError as exc:
            raise ValueError("path is outside the managed memory workspace") from exc
        if writable and not _writable(relative):
            raise ValueError(
                f"{relative.as_posix()} is not a file memory writes: write Topic "
                "files under topics/ and the map MEMORY.md; everything else here "
                "the Runtime derives"
            )
        return resolved, relative

    # IDs minted by ApplyRecords within this turn so subsequent calls,
    # check_edits(), and commit_edits() preserve them instead of hash-bumping.
    minted_block_ids: set[str] = set()

    @tool(
        "ApplyRecords",
        APPLY_RECORDS_DESCRIPTION,
        APPLY_RECORDS_SCHEMA,
    )
    async def apply_records(arguments: dict[str, Any]) -> dict[str, Any]:
        def operation() -> str:
            changes = arguments.get("memory_changes")
            topics_dir = workspace.stage_dir / "topics"
            topics_dir.mkdir(parents=True, exist_ok=True)
            backup_dir = Path(tempfile.mkdtemp(prefix="op-apply-records-"))
            try:
                shutil.copytree(topics_dir, backup_dir / "topics")
                changed = apply_memory_changes(workspace, changes)
                baseline = getattr(workspace, "turn_baseline", None)
                if baseline is not None:
                    before_units, before_block_ids, _before_topics = baseline
                    known_ids = before_block_ids | minted_block_ids
                else:
                    before_units = []
                    before_block_ids = None
                    known_ids = set(minted_block_ids)
                workspace._normalize_topic_edits(known_ids, before_units)
                assigned = dict(getattr(workspace, "last_block_id_map", {}) or {})
                if assigned:
                    minted_block_ids.update(assigned.values())
                    if before_block_ids is not None:
                        before_block_ids.update(assigned.values())
                summary: dict[str, Any] = {
                    "changed_files": changed,
                    "block_ids": assigned,
                }
                base_output = json.dumps(summary, ensure_ascii=False)
                if changed:
                    return _checked(Path(changed[0]), base_output)
                return base_output
            except Exception:
                # Roll back staged topics so a failed batch leaves stage clean.
                if (backup_dir / "topics").exists():
                    shutil.rmtree(topics_dir, ignore_errors=True)
                    shutil.copytree(backup_dir / "topics", topics_dir)
                raise
            finally:
                shutil.rmtree(backup_dir, ignore_errors=True)

        return _result("ApplyRecords", arguments, operation)

    @tool(
        "Read",
        READ_DESCRIPTION,
        READ_SCHEMA,
    )
    async def read_file(arguments: dict[str, Any]) -> dict[str, Any]:
        def one(raw: Any) -> str:
            path, _ = _path(raw)
            if not path.is_file():
                raise ValueError(f"file does not exist: {path}")
            text = read_topic_text(path, lossy=True)
            return text[:200_000] + ("\n[truncated]" if len(text) > 200_000 else "")

        def operation() -> str:
            several = arguments.get("file_paths")
            if several is None:
                return one(arguments.get("file_path"))
            if not isinstance(several, list) or not several:
                raise ValueError("file_paths must be a non-empty list of paths")
            if len(several) > MAX_BATCH:
                raise ValueError(f"file_paths holds at most {MAX_BATCH} paths")
            parts = []
            for raw in several:
                # One missing file does not cost the others their read.
                try:
                    body = one(raw)
                except (OSError, ValueError) as exc:
                    body = f"[not read: {exc}]"
                parts.append(f"===== {raw} =====\n{body}")
            return "\n\n".join(parts)

        return _result("Read", arguments, operation)

    @tool(
        "Write",
        "Create or replace a UTF-8 file through OpenProgram's managed workspace boundary.",
        {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["file_path", "content"],
            "additionalProperties": False,
        },
    )
    async def write_file(arguments: dict[str, Any]) -> dict[str, Any]:
        def operation() -> str:
            path, relative = _path(arguments.get("file_path"), writable=True)
            content = arguments.get("content")
            if not isinstance(content, str):
                raise ValueError("content must be a string")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            return _checked(
                relative, f"Wrote {len(content)} bytes to {relative.as_posix()}"
            )

        return _result("Write", arguments, operation)

    @tool(
        "Edit",
        EDIT_DESCRIPTION,
        EDIT_SCHEMA,
    )
    async def edit_file(arguments: dict[str, Any]) -> dict[str, Any]:
        def replaced(text: str, edit: dict[str, Any], label: str) -> str:
            old, new = edit.get("old_string"), edit.get("new_string")
            if not isinstance(old, str) or not isinstance(new, str):
                raise ValueError(f"{label}old_string and new_string must be strings")
            count = text.count(old) if old else 0
            if count == 0:
                raise ValueError(f"{label}old_string was not found")
            replace_all = bool(edit.get("replace_all", False))
            if count > 1 and not replace_all:
                raise ValueError(f"{label}old_string occurs {count} times")
            return text.replace(old, new) if replace_all else text.replace(old, new, 1)

        def operation() -> str:
            several = arguments.get("edits")
            if several is None:
                path, relative = _path(arguments.get("file_path"), writable=True)
                path.write_text(
                    replaced(read_topic_text(path), arguments, ""),
                    encoding="utf-8",
                )
                return _checked(relative, f"Edited {relative.as_posix()}")
            if not isinstance(several, list) or not several:
                raise ValueError("edits must be a non-empty list")
            if len(several) > MAX_BATCH:
                raise ValueError(f"edits holds at most {MAX_BATCH} edits")
            # Every edit is worked out first, in order, so a later edit to
            # a file sees the earlier ones, and one that does not apply
            # leaves every file as it was.
            texts: dict[Path, str] = {}
            names: dict[Path, Path] = {}
            for number, edit in enumerate(several, 1):
                if not isinstance(edit, dict):
                    raise ValueError(f"edit {number}: must be an object")
                raw = edit.get("file_path") or arguments.get("file_path")
                path, relative = _path(raw, writable=True)
                if path not in texts:
                    texts[path] = read_topic_text(path)
                    names[path] = relative
                texts[path] = replaced(texts[path], edit, f"edit {number} ({relative.as_posix()}): ")
            for path, text in texts.items():
                path.write_text(text, encoding="utf-8")
            listed = ", ".join(sorted(name.as_posix() for name in names.values()))
            return _checked(
                next(iter(names.values())),
                f"Applied {len(several)} edits to {listed}",
            )

        return _result("Edit", arguments, operation)

    @tool("Move", MOVE_DESCRIPTION, MOVE_SCHEMA)
    async def move_files(arguments: dict[str, Any]) -> dict[str, Any]:
        def operation() -> str:
            moved = filing.stage_moves(
                workspace.stage_dir / "topics", arguments.get("moves"),
            )
            if not moved:
                return "Nothing to move."
            output = "Moved:\n" + "\n".join(
                f"{source} -> {target}" for source, target in moved
            )
            problem = workspace.check_edits(
                getattr(workspace, "turn_baseline", None)
            )
            if problem is not None:
                advice = repair_guidance(problem)
                output += (
                    "\n\nThe files are moved, but the topic files fail the "
                    f"memory checks as they stand:\n{problem}"
                    + (f"\n\n{advice}" if advice else "")
                )
            left = filing.problems(
                workspace.stage_dir / "topics", workspace.outside,
            )
            if left:
                output += "\n\nFiling problems still open:\n" + "\n".join(
                    f"- {line}" for line in left
                )
            return output

        return _result("Move", arguments, operation)

    @tool(
        "Delete",
        (
            "Delete one Topic file, or an empty folder, under topics/. Folders "
            "it leaves empty are removed. Git keeps what was deleted. Files "
            "marked read-only cannot be deleted."
        ),
        {
            "type": "object",
            "properties": {"file_path": {"type": "string"}},
            "required": ["file_path"],
            "additionalProperties": False,
        },
    )
    async def delete_file(arguments: dict[str, Any]) -> dict[str, Any]:
        def operation() -> str:
            path, relative = _path(arguments.get("file_path"))
            shown = relative.as_posix()
            if len(relative.parts) < 2 or relative.parts[0] != "topics":
                raise ValueError(
                    f"{shown} is not under topics/: only Topic files and "
                    "folders can be deleted; the Runtime keeps the rest"
                )
            topics = workspace.stage_dir.resolve() / "topics"
            inner = Path(*relative.parts[1:]).as_posix()
            if path.is_dir():
                if any(path.iterdir()):
                    raise ValueError(
                        f"{shown} is a folder that still holds files: "
                        "delete or Move them first"
                    )
                path.rmdir()
            elif path.is_file():
                if workspace.is_outside(inner):
                    raise ValueError(
                        f"{shown} was written outside OpenProgram and is "
                        "read-only: leave it, or file it elsewhere with Move"
                    )
                path.unlink()
            else:
                raise ValueError(f"{shown} does not exist")
            for parent in path.parents:
                if parent == topics or topics not in parent.parents:
                    break
                try:
                    parent.rmdir()
                except OSError:
                    break
            return _checked(relative, f"Deleted {shown}")

        return _result("Delete", arguments, operation)

    @tool(
        "Glob",
        (
            "List files and folders matching a glob in the memory workspace; "
            "folders end in `/`. `topics/*` lists a folder's direct children, "
            "`topics/**/*.md` every Topic file."
        ),
        {
            "type": "object",
            "properties": {"pattern": {"type": "string"}},
            "required": ["pattern"],
            "additionalProperties": False,
        },
    )
    async def glob_files(arguments: dict[str, Any]) -> dict[str, Any]:
        def operation() -> str:
            pattern = arguments.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                raise ValueError("pattern is required")
            root = workspace.stage_dir.resolve()
            raw = pattern if Path(pattern).is_absolute() else str(root / pattern)
            if not _glob.has_magic(raw) and Path(raw).is_dir():
                # A bare folder lists what it holds, as `ls` would.
                raw = str(Path(raw) / "*")
            matches: list[str] = []
            for item in _glob.glob(raw, recursive=True):
                resolved = Path(item).resolve()
                try:
                    relative = resolved.relative_to(root)
                except ValueError:
                    continue
                if not relative.parts:
                    continue
                matches.append(
                    relative.as_posix() + ("/" if resolved.is_dir() else "")
                )
                if len(matches) >= 500:
                    break
            return "\n".join(sorted(set(matches))) or "(no matches)"

        return _result("Glob", arguments, operation)

    @tool(
        "Grep",
        "Search UTF-8 files with a regular expression inside the managed workspace.",
        {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string"},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    )
    async def grep_files(arguments: dict[str, Any]) -> dict[str, Any]:
        def operation() -> str:
            pattern = arguments.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                raise ValueError("pattern is required")
            regex = re.compile(pattern)
            root, _ = _path(arguments.get("path") or ".")
            files = [root] if root.is_file() else root.rglob("*")
            matches: list[str] = []
            for path in files:
                if not path.is_file():
                    continue
                try:
                    relative = path.resolve().relative_to(workspace.stage_dir.resolve())
                    lines = read_topic_text(path, lossy=True).splitlines()
                except (OSError, ValueError):
                    continue
                for number, line in enumerate(lines, 1):
                    if regex.search(line):
                        matches.append(
                            f"{relative.as_posix()}:{number}:{line[:500]}"
                        )
                        if len(matches) >= 500:
                            return "\n".join(matches)
            return "\n".join(matches) or "(no matches)"

        return _result("Grep", arguments, operation)

    return [
        apply_records,
        read_file,
        write_file,
        edit_file,
        move_files,
        delete_file,
        grep_files,
        glob_files,
    ]


# The writer protocol hash covers the tool surface as well as the prompts, so
# a change to either invalidates a capacity calibration measured against it.
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "ApplyRecords",
            "description": APPLY_RECORDS_DESCRIPTION,
            "parameters": APPLY_RECORDS_SCHEMA,
        },
    },
    {
        "type": "function",
        "function": {
            "name": "Move",
            "description": MOVE_DESCRIPTION,
            "parameters": MOVE_SCHEMA,
        },
    },
    {
        "type": "function",
        "function": {
            "name": "Read", "description": READ_DESCRIPTION,
            "parameters": READ_SCHEMA,
        },
    },
    {
        "type": "function",
        "function": {
            "name": "Edit", "description": EDIT_DESCRIPTION,
            "parameters": EDIT_SCHEMA,
        },
    },
    *[
        {"type": "function", "function": {"name": name}}
        for name in ("Write", "Delete", "Grep", "Glob")
    ],
]
