"""lsp_rename — semantic workspace-wide symbol rename routed transactionally through ``changing.py``."""
from __future__ import annotations

from collections.abc import Mapping
import os
from typing import Any

from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import (
    prepare,
    resolve_position,
)
from openprogram.runtime.permissions import tool_profiles


def _is_dry_run(args: Mapping[str, Any] | None) -> bool:
    return bool((args or {}).get("dry_run"))


def _requires_approval(**args: Any) -> bool:
    return not bool(args.get("dry_run"))


def _written_paths(args: Mapping[str, Any]) -> list[str]:
    if _is_dry_run(args):
        return []
    raw = args.get("file")
    if isinstance(raw, str) and raw.strip():
        from openprogram.state.worktree.path_resolve import resolve_path

        resolved = resolve_path(raw.strip())[0]
        return [os.path.abspath(resolved)]
    return []


def _validate_new_name(new_name: str) -> tuple[str, str]:
    cleaned = str(new_name or "").strip()
    if not cleaned:
        return "", "Error: new_name must be a non-empty identifier"
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return "", f"Error: new_name must not contain whitespace or control characters: {new_name!r}"
    return cleaned, ""


def _rename_impl(
    file: str,
    line: int,
    new_name: str,
    column: int | None = None,
    symbol: str = "",
    dry_run: bool = False,
) -> str:
    """Semantically rename the symbol at ``file:line`` across the workspace."""
    cleaned_name, name_err = _validate_new_name(new_name)
    if name_err:
        return name_err

    file = drive_path(file)
    server, uri, error = prepare(file)
    if error:
        return error
    assert server is not None

    pos, resolved_col, pos_err = resolve_position(file, line, column=column, symbol=symbol)
    if pos_err or pos is None:
        return pos_err

    # Honor LSP textDocument/prepareRename when supported by the server.
    supports_prepare = bool(getattr(server, "supports_prepare_rename", lambda: False)())
    prepare_fn = getattr(server, "prepare_rename", None)
    if supports_prepare and callable(prepare_fn):
        try:
            prep = prepare_fn(uri, pos)
        except Exception as exc:
            return f"Error: symbol at {file}:{line}:{resolved_col} cannot be renamed: {exc}"
        if prep is None:
            return f"Error: symbol at {file}:{line}:{resolved_col} cannot be renamed (prepareRename returned null)"

    try:
        workspace_edit = server.rename(uri, pos, cleaned_name)
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"

    if not workspace_edit:
        return f"No rename edits returned for symbol at {file}:{line}:{resolved_col}"

    from openprogram.programs.tools.code.lsp._workspace_edit import (
        WorkspaceEditError,
        apply_workspace_edit,
    )

    try:
        outcome = apply_workspace_edit(
            workspace_edit,
            workspace=server.workspace,
            tool_name="lsp_rename",
            dry_run=bool(dry_run),
        )
    except WorkspaceEditError as exc:
        return f"Error: {exc}"

    if outcome.files_changed == 0:
        return f"No changes required to rename symbol at {file}:{line}:{resolved_col} to {cleaned_name!r}"

    label = f"Rename to {cleaned_name!r} ({'dry run' if dry_run else 'committed'}):"
    return f"{label}\n{outcome.summary}"


tool_profiles.register(
    "lsp_rename",
    tool_profiles.ToolProfile(
        capability=lambda args: "fs.read" if _is_dry_run(args) else "fs.write",
        reads_only=_is_dry_run,
        written_paths=_written_paths,
    ),
)


@function(
    name="lsp_rename",
    defer=True,
    accept_edits_safe=True,
    unsafe_in=["plan"],
    requires_approval=_requires_approval,
    search_hint="lsp rename symbol refactor across files workspace edit",
    description=(
        "LSP symbol rename.\n"
        "Runs `prepareRename` + `rename`, validates all workspace target paths, and applies edits "
        "transactionally with atomic rollback and Undo/Rewind checkpoints. Set `dry_run=true` to preview."
    ),
    toolset=["core"],
    path_params={"file": "read"},
)
def lsp_rename(
    file: str,
    line: int,
    new_name: str,
    column: int | None = None,
    symbol: str = "",
    dry_run: bool = False,
) -> str:
    """Semantically rename a symbol across workspace files via LSP.

    Args:
        file: Absolute file path containing the symbol.
        line: 1-based line number.
        new_name: New identifier name.
        column: Optional 1-based column.
        symbol: Optional symbol name on `line` for automatic UTF-16 column snap.
        dry_run: Preview unified diff without writing files.
    """
    return _rename_impl(
        file,
        line,
        new_name,
        column=column,
        symbol=symbol,
        dry_run=dry_run,
    )


__all__ = ["_rename_impl", "lsp_rename"]
