"""lsp_code_actions — list, preview, or transactionally apply LSP quick-fixes and refactorings."""
from __future__ import annotations

from collections.abc import Mapping
import os
from typing import Any

from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import (
    _line,
    _utf16_units,
    position,
    prepare,
    resolve_position,
    truncate,
)
from openprogram.runtime.permissions import tool_profiles

MAX_CODE_ACTIONS = 30


def _is_apply_call(args: Mapping[str, Any] | None) -> bool:
    return bool((args or {}).get("apply"))


def _requires_approval(**args: Any) -> bool:
    return bool(args.get("apply"))


def _written_paths(args: Mapping[str, Any]) -> list[str]:
    if not _is_apply_call(args):
        return []
    raw = args.get("file")
    if isinstance(raw, str) and raw.strip():
        from openprogram.state.worktree.path_resolve import resolve_path

        resolved = resolve_path(raw.strip())[0]
        return [os.path.abspath(resolved)]
    return []


def _range_for_request(
    file_path: str,
    start_pos: dict[str, int],
    *,
    line: int,
    resolved_col: int,
    symbol: str,
    end_line: int | None,
    end_column: int | None,
) -> dict[str, dict[str, int]]:
    if end_line is not None or end_column is not None:
        end_pos = position(file_path, end_line if end_line is not None else line, end_column or resolved_col)
        if (end_pos["line"], end_pos["character"]) < (start_pos["line"], start_pos["character"]):
            end_pos = dict(start_pos)
        return {"start": start_pos, "end": end_pos}

    sym = str(symbol or "").strip()
    if sym:
        leaf = sym.rsplit(".", 1)[-1].rsplit("::", 1)[-1].strip() or sym
        raw_line = _line(file_path, start_pos["line"]).rstrip("\r\n")
        start_idx = max(0, resolved_col - 1)
        if raw_line[start_idx : start_idx + len(leaf)] == leaf:
            end_char = start_pos["character"] + _utf16_units(leaf)
            return {"start": start_pos, "end": {"line": start_pos["line"], "character": end_char}}

    return {"start": start_pos, "end": dict(start_pos)}


def _overlapping_diagnostics(server: Any, uri: str, range_dict: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
    """Collect cached diagnostics overlapping ``range_dict`` so servers offer diagnostic quick-fixes."""
    raw = getattr(server, "_diagnostics", None)
    diags = list(raw.get(uri) or ()) if isinstance(raw, Mapping) else []
    if not diags:
        return []
    start_line = int((range_dict.get("start") or {}).get("line", 0))
    end_line = int((range_dict.get("end") or {}).get("line", start_line))
    matched: list[dict[str, Any]] = []
    for diag in diags:
        if not isinstance(diag, dict):
            continue
        rng = diag.get("range")
        if not isinstance(rng, Mapping):
            continue
        d_start = int((rng.get("start") or {}).get("line", 0))
        d_end = int((rng.get("end") or {}).get("line", d_start))
        if d_start <= end_line and d_end >= start_line:
            matched.append(diag)
    return matched


def _normalize_actions(raw_actions: list[Any]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for item in raw_actions:
        if isinstance(item, dict) and str(item.get("title") or "").strip():
            actions.append(item)
    return actions


def _select_action(
    actions: list[dict[str, Any]],
    *,
    action_index: int | None,
    action_title: str,
) -> tuple[dict[str, Any] | None, str]:
    if action_index is not None:
        idx = int(action_index)
        if idx < 1 or idx > len(actions):
            return None, f"Error: action_index {idx} is out of range (1..{len(actions)})"
        return actions[idx - 1], ""

    needle = str(action_title or "").strip()
    if not needle:
        return None, "Error: pass action_index (1-based) or action_title to select a code action"

    folded = needle.casefold()
    exact = [a for a in actions if str(a.get("title") or "").strip().casefold() == folded]
    if len(exact) == 1:
        return exact[0], ""
    if len(exact) > 1:
        return None, f"Error: multiple code actions share exact title {needle!r}; pass action_index instead"

    partial = [a for a in actions if folded in str(a.get("title") or "").casefold()]
    if len(partial) == 1:
        return partial[0], ""
    if len(partial) > 1:
        titles = ", ".join(repr(str(a.get("title") or "")) for a in partial[:5])
        return None, f"Error: action_title {needle!r} matched multiple actions ({titles}); pass action_index"
    return None, f"Error: no code action matched {needle!r}"


def _resolve_action_edit(server: Any, action: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    edit = action.get("edit")
    if isinstance(edit, dict) and (edit.get("changes") or edit.get("documentChanges")):
        return edit, ""

    can_resolve = callable(getattr(server, "resolve_code_action", None)) and (
        bool(getattr(server, "supports_code_action_resolve", lambda: False)())
        or "data" in action
    )
    if can_resolve:
        try:
            resolved = server.resolve_code_action(action)
        except Exception as exc:
            return None, f"Error resolving code action {action.get('title')!r}: {type(exc).__name__}: {exc}"
        if isinstance(resolved, dict):
            edit = resolved.get("edit")
            if isinstance(edit, dict) and (edit.get("changes") or edit.get("documentChanges")):
                return edit, ""

    return None, (
        f"Error: code action {action.get('title')!r} does not carry a WorkspaceEdit "
        "(server-side command actions cannot be applied transactionally)"
    )


def _code_actions_impl(
    file: str,
    line: int,
    column: int | None = None,
    end_line: int | None = None,
    end_column: int | None = None,
    symbol: str = "",
    kind: str = "",
    apply: bool = False,
    action_index: int | None = None,
    action_title: str = "",
) -> str:
    """List, preview, or transactionally apply LSP code actions at ``file:line``."""
    if apply:
        from openprogram.runtime.agent.turns.request import get_turn_request

        req = get_turn_request()
        if req is not None and getattr(req, "permission_mode", None) == "plan":
            from openprogram.runtime.permissions import refusal

            raise refusal.plan_write("lsp_code_actions", {"file": file, "line": line, "apply": True})

    file = drive_path(file)
    server, uri, error = prepare(file)
    if error:
        return error
    assert server is not None

    pos, resolved_col, pos_err = resolve_position(file, line, column=column, symbol=symbol)
    if pos_err or pos is None:
        return pos_err

    range_dict = _range_for_request(
        file,
        pos,
        line=line,
        resolved_col=resolved_col,
        symbol=symbol,
        end_line=end_line,
        end_column=end_column,
    )
    diagnostics = _overlapping_diagnostics(server, uri, range_dict)
    only = [kind.strip()] if str(kind or "").strip() else None

    try:
        raw_actions = server.code_actions(uri, range_dict, diagnostics=diagnostics, only=only)
    except TypeError:
        # Stub servers in tests may implement the 3-argument signature without ``only``.
        raw_actions = server.code_actions(uri, range_dict, diagnostics=diagnostics)
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"

    actions = _normalize_actions(raw_actions)
    if not actions:
        kind_note = f" (kind={kind!r})" if str(kind or "").strip() else ""
        return f"No code actions available at {file}:{line}:{resolved_col}{kind_note}"

    wants_specific = apply or action_index is not None or bool(str(action_title or "").strip())
    if not wants_specific:
        rows: list[str] = []
        for idx, act in enumerate(actions, start=1):
            title = " ".join(str(act.get("title") or "").split())
            act_kind = str(act.get("kind") or "").strip()
            prefix = f"[{act_kind}] " if act_kind else ""
            flags: list[str] = []
            if act.get("isPreferred"):
                flags.append("preferred")
            if isinstance(act.get("edit"), dict):
                flags.append("edit")
            elif "data" in act:
                flags.append("resolvable")
            elif "command" in act:
                flags.append("command-only")
            if isinstance(act.get("disabled"), dict):
                reason = str(act["disabled"].get("reason") or "disabled")
                flags.append(f"disabled: {reason}")
            meta = f" ({', '.join(flags)})" if flags else ""
            rows.append(f"{idx}. {prefix}{title}{meta}")
        header = f"{len(actions)} code action{'s' if len(actions) != 1 else ''} at {file}:{line}:{resolved_col}"
        footer = "Preview an action with action_index=<N> (apply=false) or apply with apply=true."
        return header + "\n" + truncate(rows, MAX_CODE_ACTIONS, "code actions") + "\n" + footer

    chosen, sel_err = _select_action(actions, action_index=action_index, action_title=action_title)
    if sel_err or chosen is None:
        return sel_err
    if isinstance(chosen.get("disabled"), dict):
        reason = str(chosen["disabled"].get("reason") or "action is disabled")
        return f"Error: code action {chosen.get('title')!r} is disabled: {reason}"

    edit, edit_err = _resolve_action_edit(server, chosen)
    if edit_err or edit is None:
        return edit_err

    from openprogram.programs.tools.code.lsp._workspace_edit import (
        WorkspaceEditError,
        apply_workspace_edit,
    )

    try:
        outcome = apply_workspace_edit(
            edit,
            workspace=server.workspace,
            tool_name="lsp_code_actions",
            dry_run=not bool(apply),
        )
    except WorkspaceEditError as exc:
        return f"Error: {exc}"

    title = str(chosen.get("title") or "")
    verb = "Applied" if apply else "Preview"
    return f"{verb} code action {title!r}:\n{outcome.summary}"


tool_profiles.register(
    "lsp_code_actions",
    tool_profiles.ToolProfile(
        capability=lambda args: "fs.write" if _is_apply_call(args) else "fs.read",
        reads_only=lambda args: not _is_apply_call(args),
        written_paths=_written_paths,
    ),
)


@function(
    name="lsp_code_actions",
    defer=True,
    accept_edits_safe=False,
    requires_approval=_requires_approval,
    search_hint="lsp code action quick fix refactor organize imports auto fix workspace edit",
    description=(
        "LSP code actions.\n"
        "Read-only list/preview (`apply=false`) or transactional apply (`apply=true`) of quick-fixes "
        "and refactorings at `file:line` with atomic rollback and Undo/Rewind checkpoints."
    ),
    toolset=["core"],
    path_params={"file": "read"},
)
def lsp_code_actions(
    file: str,
    line: int,
    column: int | None = None,
    end_line: int | None = None,
    end_column: int | None = None,
    symbol: str = "",
    kind: str = "",
    apply: bool = False,
    action_index: int | None = None,
    action_title: str = "",
) -> str:
    """List, preview, or apply LSP code actions and quick-fixes.

    Args:
        file: Absolute file path.
        line: 1-based start line.
        column: Optional 1-based start column.
        end_line: Optional 1-based end line.
        end_column: Optional 1-based end column.
        symbol: Optional symbol name on `line` for automatic column snap.
        kind: Optional LSP kind filter (e.g. 'quickfix', 'refactor', 'source.organizeImports').
        apply: False (read-only list/preview) or true (transactional apply).
        action_index: 1-based index of action to preview or apply.
        action_title: Exact or unique title substring to preview or apply.
    """
    return _code_actions_impl(
        file,
        line,
        column=column,
        end_line=end_line,
        end_column=end_column,
        symbol=symbol,
        kind=kind,
        apply=apply,
        action_index=action_index,
        action_title=action_title,
    )


__all__ = ["_code_actions_impl", "lsp_code_actions"]
