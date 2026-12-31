"""What a tool tells the permission decision about its own calls.

Permissions decide what a tool call may do, but only the tool knows what
its arguments mean: which capability a ``self_update`` action needs, what
screen a ``computer_use`` call operates and whether it runs a page script,
which files an ``apply_patch`` writes. Permissions sit in the runtime,
below the tools, and never import them. Each tool that has more to say
than its name declares a :class:`ToolProfile` and registers it here under
its name when its module loads; the permission code asks :func:`profile`.

A tool with no profile is judged by its name alone, as in a process where
no Program loaded. When the Programs have not loaded yet, the first lookup
of an unregistered name loads them (``host.runtime_facts.load_programs``), so
a profile is never missed because its tool had not been imported.
"""
from __future__ import annotations

import contextvars
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from openprogram.host import runtime_facts

Arguments = Mapping[str, Any]

#: Tools under the names they had: an Agent's tool list, a search and a call in an earlier conversation may use one.
FORMER_NAMES = {"cron": "scheduler", "pdf": "read"}

#: Tools that only read, whatever their arguments, unless their profile says otherwise.
READ_ONLY_TOOLS = frozenset({
    "read",
    "glob",
    "grep",
    "list",
    "repo_code_graph",
    "repo_index",
    "lsp_definition",
    "lsp_diagnostics",
    "lsp_references",
    "lsp_hover",
    "lsp_symbols",
    "lsp_call_hierarchy",
    "lsp_implementation",
    "pr_list",
    "pr_read",
    "pr_diff",
    "pr_checks",
    "dependency_docs",
    "search_knowledge",
})


@dataclass(frozen=True)
class NamedCall:
    """The call of another tool that a call runs: ``program`` runs the Program it names, and an
    outside agent's own tool is one of OpenProgram's under another name (``harnesses.permissions``)."""

    tool: Any
    arguments: dict[str, Any]
    #: The argument of the outer call that holds ``arguments``.
    held_in: str = ""
    #: The shell an outside agent runs the command in, when it may be another than OpenProgram's own.
    shell: str | None = None
    #: Whether an allow rule or allowlist entry naming the outer tool also allows this call.
    #: False for a generic proxy such as ``tool_search(call=...)`` so allowing the proxy
    #: never grants permission to run an arbitrary target tool.
    outer_allows: bool = True


@dataclass(frozen=True)
class FileChange:
    """One file a call changes, with its paths as the call writes them."""

    kind: str  # "add", "update" or "delete"
    path: str
    moved_to: str | None = None


@dataclass(frozen=True)
class ToolProfile:
    """The questions about a call that only its tool can answer; ``None`` has no answer."""

    #: The capability of the authority table a call needs (``fs.read``,
    #: ``process.exec``…), when its arguments decide it.
    capability: Callable[[Arguments | None], str] | None = None
    #: Whether a call only reads, so Auto mode lets it run without review.
    reads_only: Callable[[Arguments | None], bool] | None = None
    #: Whether a call that does more than read (it sends a request out) may
    #: still run beside others of its message: it changes nothing they use.
    #: Decides nothing about permission.
    runs_beside_others: Callable[[Arguments | None], bool] | None = None
    #: Whether a call runs code inside a signed-in page.
    page_script: Callable[[Arguments | None], bool] | None = None
    #: What a call asks the user before it operates something (an object
    #: with ``shown`` and ``rule``), or ``None`` when it asks nothing. A tool
    #: that answers it operates screens: each is granted whole, once.
    approval: Callable[[Arguments | None], Any] | None = None
    #: Whether a screen call stays inside the conversation's own Pages.
    page_surface: Callable[[Arguments], bool] | None = None
    #: Whether a screen call's target resolves now.
    resolves: Callable[[Arguments], bool] | None = None
    #: The value a permission rule for a call is written under, or ``None``.
    rule_key: Callable[[Arguments | None], str | None] | None = None
    #: The other values the same thing is known under (an application's other
    #: names). Deny and ask rules hold for each; an allow rule for none.
    rule_aliases: Callable[[Arguments | None], tuple[str, ...]] | None = None
    #: ``rule_key`` under the names the same thing had before; every rule holds for each.
    earlier_rule_keys: Callable[[Arguments | None], tuple[str, ...]] | None = None
    #: The web addresses a call opens, reads or acts on (objects with ``url``
    #: and ``form``, as ``site_rules.Site``). A tool that answers it operates
    #: pages: ``domain:`` rules for it are matched against these addresses.
    sites: Callable[[Arguments | None], tuple[Any, ...]] | None = None
    #: The card an allowed call shows the user instead of running unseen.
    interaction_manifest: Callable[[dict], dict | None] | None = None
    #: The files a call writes, whose state an approval pins.
    written_paths: Callable[[Arguments], list[str]] | None = None
    #: What a call does to each file, by the parser that runs it. Raises
    #: ``ValueError`` for a call the tool cannot read.
    file_changes: Callable[[Arguments], list[FileChange]] | None = None
    #: Whether a resolved tool is this tool's own read-only implementation
    #: (not a replacement under the same name).
    inspects: Callable[[Any], bool] | None = None
    #: The call of another tool that this one runs, or ``None`` when it runs
    #: none. What holds for a call of either tool holds for this one.
    named_call: Callable[[Arguments], NamedCall | None] | None = None
    #: The call of another tool, as (its name, its arguments), that a call
    #: amounts to without a decision of its own: one it sets up to be made
    #: later, a command it types. Deny and ask rules for that tool and its
    #: danger hold for this call; allow rules and the mode judge this tool alone.
    later_call: Callable[[Arguments], tuple[str, dict[str, Any]] | None] | None = None
    #: Why Auto asks about a call, or ``None``.
    danger: Callable[[Arguments | None], str | None] | None = None


#: The keys of a terminal that are no text. Each ends the line as far as its commands go.
_KEYS = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")

_profiles: dict[str, ToolProfile] = {}
_loading_attempted = False
_dispatch_tools: contextvars.ContextVar[tuple[Any, ...] | None] = contextvars.ContextVar(
    "_tool_profiles_dispatch_tools",
    default=None,
)


def bind_dispatch_tools(tools: Sequence[Any] | None) -> contextvars.Token[tuple[Any, ...] | None]:
    """Bind the active dispatch round's resolved tools so proxy profiles resolve in-turn tools."""
    return _dispatch_tools.set(tuple(tools) if tools is not None else None)


def reset_dispatch_tools(token: contextvars.Token[tuple[Any, ...] | None]) -> None:
    """Restore the previous dispatch-tools binding."""
    _dispatch_tools.reset(token)


def dispatch_tools() -> tuple[Any, ...] | None:
    """The active dispatch round's resolved tools, or ``None`` outside dispatch."""
    return _dispatch_tools.get()


def register(name: str, tool_profile: ToolProfile) -> None:
    """Declare what ``name``'s calls mean to the permission decision."""
    _profiles[name] = tool_profile


def profile(name: str) -> ToolProfile | None:
    """The profile registered for ``name``, or ``None``."""
    found = _profiles.get(name)
    if found is None and _load_programs_once():
        found = _profiles.get(name)
    return found


def named_call(name: str, args: Any) -> NamedCall | None:
    """The call of another tool that a call of ``name`` with ``args`` runs, or ``None``."""
    found = profile(name)
    if found is None or found.named_call is None:
        return None
    return found.named_call(args if isinstance(args, Mapping) else {})


_MAX_NAMED_DEPTH = 8


def named_call_steps(name: str, args: Any) -> list[tuple[NamedCall, dict[str, Any]]]:
    """Walk chained ``named_call`` hops iteratively with cycle and depth guards."""
    steps: list[tuple[NamedCall, dict[str, Any]]] = []
    cur_name = name
    cur_args: Any = args if isinstance(args, Mapping) else {}
    seen: set[str] = {cur_name}
    for _ in range(_MAX_NAMED_DEPTH):
        other = named_call(cur_name, cur_args)
        if other is None:
            break
        next_name = getattr(other.tool, "name", "") or ""
        if not next_name or next_name in seen:
            break
        held = cur_args.get(other.held_in) if isinstance(cur_args, Mapping) else None
        eff_args = {**other.arguments, **held} if isinstance(held, Mapping) else dict(other.arguments)
        steps.append((other, eff_args))
        seen.add(next_name)
        cur_name, cur_args = next_name, eff_args
    return steps


def unwrap_proxy(name: str, args: Any) -> tuple[Any, str, dict[str, Any], NamedCall] | None:
    """Unwrap leading ``outer_allows=False`` proxy hops (such as ``tool_search(call=...)``).

    Returns ``(target_tool, target_name, target_args, first_hop)`` when at least one
    non-escalating proxy hop was unwrapped, else ``None``.
    """
    cur_name = name
    cur_args: Any = args if isinstance(args, Mapping) else {}
    seen: set[str] = {cur_name}
    first_hop: NamedCall | None = None
    last: tuple[Any, str, dict[str, Any]] | None = None
    for _ in range(_MAX_NAMED_DEPTH):
        other = named_call(cur_name, cur_args)
        if other is None or other.outer_allows:
            break
        next_name = getattr(other.tool, "name", "") or ""
        if not next_name or next_name in seen:
            break
        held = cur_args.get(other.held_in) if isinstance(cur_args, Mapping) else None
        eff_args = {**other.arguments, **held} if isinstance(held, Mapping) else dict(other.arguments)
        if first_hop is None:
            first_hop = other
        last = (other.tool, next_name, eff_args)
        seen.add(next_name)
        cur_name, cur_args = next_name, eff_args
    if last is None or first_hop is None:
        return None
    return last[0], last[1], last[2], first_hop


def later_call(name: str, args: Any) -> tuple[str, dict[str, Any]] | None:
    """The call of another tool that a call of ``name`` amounts to (``ToolProfile.later_call``), or ``None``."""
    if not isinstance(args, Mapping):
        return None
    unwrapped = unwrap_proxy(name, args)
    if unwrapped is not None:
        name, args = unwrapped[1], unwrapped[2]
    found = profile(name)
    if found is None or found.later_call is None:
        return None
    return found.later_call(args)


def typed_command(text: Any) -> tuple[str, dict[str, Any]] | None:
    """The ``bash`` call that text typed into a terminal amounts to; ``None`` when it is keys only (Enter, Ctrl-C)."""
    typed = _KEYS.sub("\n", str(text or "")).strip()
    return ("bash", {"command": typed}) if typed else None


def file_changes(name: str, args: Any) -> list[FileChange] | None:
    """What a call does to each file, or ``None`` when its tool cannot say."""
    if not isinstance(args, Mapping):
        return None
    unwrapped = unwrap_proxy(name, args)
    if unwrapped is not None:
        name, args = unwrapped[1], unwrapped[2]
    found = profile(name)
    if found is None or found.file_changes is None:
        return None
    try:
        return found.file_changes(args)
    except ValueError:
        return None


def call_names(name: str, args: Any) -> tuple[str, ...]:
    """The names a call is known under: its tool's, then each chained tool it runs."""
    steps = named_call_steps(name, args)
    if not steps:
        return (name,)
    return (name, *(step.tool.name for step, _ in steps))


def _load_programs_once() -> bool:
    """Load the Programs unless a call here did; whether to look again.

    The Program host registers before the tools do, so while another thread
    loads them this waits for the whole package, not for the host.
    """
    global _loading_attempted
    if _loading_attempted:
        return False
    runtime_facts.load_programs()
    _loading_attempted = True
    return True


__all__ = [
    "Arguments", "FileChange", "NamedCall", "READ_ONLY_TOOLS", "ToolProfile",
    "bind_dispatch_tools", "call_names", "dispatch_tools", "file_changes",
    "later_call", "named_call", "named_call_steps", "profile", "register",
    "reset_dispatch_tools", "typed_command", "unwrap_proxy",
]
