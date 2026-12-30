"""Bounded diagnostic state for repeated tool failures, not permission policy."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from openprogram.runtime.execution.admission_input.runtime_contract import MAX_AGENT_REPEAT_FAILURES

#: Characters of a failed result kept to be shown when the call is refused.
_KEPT_ERROR_CHARS = 500
_FILE_TOOLS = frozenset({"edit", "write", "apply_patch"})
#: Tools that change files or a running command through something else: a
#: command's input, a sub-agent's own calls, a merge.
_INDIRECT_TOOLS = frozenset({"write_stdin", "agent", "worktree_merge"})


def repeat_key(name: str, args: Any) -> str:
    # Only this built-in contract declares description to be presentation-only.
    if name == "bash" and isinstance(args, dict):
        args = {key: value for key, value in args.items() if key != "description"}
    try:
        blob = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except TypeError:
        blob = repr(args)
    return f"{name}\0{blob}"


def clear_after_wait(failures: dict[str, int], name: str, args: Any) -> None:
    """Count anew after a computer_use wait: an application that was busy is
    worth asking again, and its own error says to wait and then try again."""
    if name == "computer_use" and isinstance(args, dict) and args.get("action") == "wait":
        for key in [key for key in failures if key.startswith("computer_use\0")]:
            del failures[key]


def record_failure(failures: dict[str, int], key: str, count: int) -> None:
    """Keep checkpoint-compatible state; eviction never authorizes an action."""
    failures.pop(key, None)
    failures[key] = count
    while len(failures) > MAX_AGENT_REPEAT_FAILURES:
        del failures[next(iter(failures))]


def count_failure(
    failures: dict[str, int], results: dict[str, dict[str, str]] | None, key: str, result: str, error: str,
) -> None:
    """Count a call that ran and failed; a result other than its last one starts at 1.

    ``result`` is what is compared and ``error`` what a refusal quotes.
    ``results`` holds the last result of each counted key. A count restored
    from a journal that has none also starts at 1. Without ``results`` only
    the call is compared.
    """
    digest = hashlib.sha256(result.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    count = failures.get(key, 0) + 1
    if results is not None and (results.get(key) or {}).get("digest") != digest:
        count = 1
    record_failure(failures, key, count)
    if results is not None:
        results[key] = {"digest": digest, "error": _shortened(error)}
        keep_counted(failures, results)


def _shortened(error: str) -> str:
    """The start and the end of ``error``: a command says how it exited first and why last."""
    if len(error) <= _KEPT_ERROR_CHARS:
        return error
    head = _KEPT_ERROR_CHARS // 4
    return f"{error[:head]}\n...\n{error[head - _KEPT_ERROR_CHARS:]}"


def keep_counted(failures: dict[str, int], results: dict[str, dict[str, str]]) -> None:
    """Drop the results of calls no longer counted, which bounds them as the counts are."""
    for key in [key for key in results if key not in failures]:
        del results[key]


def may_change_state(tool: Any, args: Any, *, failed: bool) -> bool:
    """Whether a call that started may have changed what another call's result depends on.

    A command that exits non-zero may still have written files; an edit
    that failed wrote none. What an MCP tool does is only known when it
    declares that it reads.
    """
    from openprogram.runtime.agent.loop.tool_cache import is_mutating_tool
    from openprogram.runtime.permissions.auto_mode.risk_tier import _annotation_flag, _mcp_annotations
    from openprogram.runtime.security.taint import is_mcp_tool
    from openprogram.runtime.tool_calls.limits import reads_only

    name = tool.name
    if name in _FILE_TOOLS:
        return not failed
    if name == "program":
        return not reads_only(tool, args)
    if is_mcp_tool(name, tool):
        return _annotation_flag(_mcp_annotations(tool), "readOnlyHint") is not True
    return name in _INDIRECT_TOOLS or is_mutating_tool(name, args)


def clear_after_change(failures: dict[str, int], own_key: str) -> None:
    """Count the other calls anew: they may now end differently."""
    for key in [key for key in failures if key != own_key]:
        del failures[key]


def refusal_text(count: int, last: dict[str, str] | None) -> str:
    """What answers a call that is not run because it failed the same way before."""
    text = (
        f"Not run: this exact call has already failed {count} times with the same result, and nothing "
        "that could change it has happened since. It can run again after an edit or another command "
        "(for example a short sleep when something is still starting). Otherwise change the approach "
        "or tell the user what is blocking the work."
    )
    error = (last or {}).get("error")
    return f"{text}\n\nLast error:\n{error}" if error else text
