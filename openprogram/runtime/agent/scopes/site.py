"""Which Program function made a role call.

A role call (``role(prompt)``, ``role.choose(...)``) reads the Python call
stack once, before it runs. The frames whose code lives under a Program
root form the call site: the nearest one supplies the docstring for that
single request, and the whole list backs the ``call_path`` provider.
Nothing is recorded; plain functions stay plain Python.

The stack breaks at a thread pool, ``create_task`` or ``gather``. The
running Program entry is also kept in a contextvar, which asyncio tasks and
``asyncio.to_thread`` inherit, so the entry level survives such a break.
"""
from __future__ import annotations

import inspect
import os
import sys
from pathlib import Path
from typing import Any

# The site and entry state lives in ``context.scope`` so Context renderers
# can read it without importing the call core; these are the same objects.
from openprogram.runtime.context.scope import (
    CallSite,
    SiteFrame,
    ProgramEntry,
    _current_entry,
    _current_site,
)
import logging

_log = logging.getLogger(__name__)

_extra_roots: list[str] = []
_file_cache: dict[str, bool] = {}


# Built-in Program sources written with role calls, relative to
# ``openprogram/programs``: the Goal tool package, ``ask_user`` and the
# authoring helpers.
_BUILTIN_PROGRAM_SOURCES = (
    "tools/planning/goal",
    "tools/interaction/ask_user.py",
    "_authoring",
)


def builtin_program_roots() -> tuple[str, ...]:
    programs = Path(__file__).resolve().parents[2] / "programs"
    return tuple(os.path.realpath(programs / source) for source in _BUILTIN_PROGRAM_SOURCES)


def user_program_root() -> str:
    """The user's Programs directory, ``~/.openprogram/programs``."""
    from openprogram.state.program_directory import programs_root
    return os.path.realpath(programs_root())


def _runtime_file(real: str) -> bool:
    """A file the application runtime keeps beside the user's Programs.

    ``.runtime/`` holds application environments (whole site-packages) and
    ``.removed/`` holds set-aside directories; neither is Program source.
    """
    from openprogram.state.program_directory import REMOVED_DIR, RUNTIME_DIR
    from openprogram.state.standalone import profile_closed
    if profile_closed():
        return False
    root = user_program_root()
    return any(real.startswith(os.path.join(root, name) + os.sep) for name in (RUNTIME_DIR, REMOVED_DIR))


def add_program_root(path: str | os.PathLike) -> None:
    """Treat functions defined under ``path`` as Program functions."""
    root = os.path.realpath(path)
    if root not in _extra_roots:
        _extra_roots.append(root)
        _file_cache.clear()


def program_roots() -> tuple[str, ...]:
    from openprogram.state.standalone import profile_closed
    # A run that has not opened the profile does not look up its folder.
    user = [] if profile_closed() else [user_program_root()]
    roots = [*builtin_program_roots(), *user, *_extra_roots]
    return tuple(dict.fromkeys(roots))


def is_program_file(filename: str) -> bool:
    from openprogram.state.standalone import profile_closed
    if profile_closed():
        return _is_program_file_without_profile(filename)
    cached = _file_cache.get(filename)
    if cached is not None:
        return cached
    if not filename or filename.startswith("<"):
        result = False
    else:
        real = os.path.realpath(filename)
        result = not _runtime_file(real) and any(
            real == root or real.startswith(root + os.sep) for root in program_roots()
        )
    _file_cache[filename] = result
    return result


def _is_program_file_without_profile(filename: str) -> bool:
    """:func:`is_program_file` for a run that has not opened the profile; not cached."""
    if not filename or filename.startswith("<"):
        return False
    real = os.path.realpath(filename)
    return any(real == root or real.startswith(root + os.sep) for root in program_roots())


def _frame_function(frame) -> Any:
    code = frame.f_code
    qualname = getattr(code, "co_qualname", code.co_name)
    if "<locals>" in qualname or "<lambda>" in qualname:
        return None
    value: Any = frame.f_globals
    for index, part in enumerate(qualname.split(".")):
        value = value.get(part) if index == 0 else getattr(value, part, None)
        if value is None:
            return None
    if isinstance(value, (staticmethod, classmethod)):
        value = value.__func__
    source = inspect.unwrap(value) if callable(value) else None
    return source if getattr(source, "__code__", None) is code else None


def capture_frames(start=None) -> tuple[SiteFrame, ...]:
    """Program frames on the current stack, outermost first."""
    frame = start if start is not None else sys._getframe(1)
    found: list[SiteFrame] = []
    while frame is not None:
        if is_program_file(frame.f_code.co_filename):
            function = _frame_function(frame)
            code = frame.f_code
            found.append(SiteFrame(
                name=getattr(code, "co_qualname", code.co_name),
                doc=(inspect.getdoc(function) or "") if function is not None else "",
                module=frame.f_globals.get("__name__", ""),
                function=function,
            ))
        frame = frame.f_back
    found.reverse()
    return tuple(found)


def capture_site(start=None, *, contexts=()) -> CallSite | None:
    """The call site of a role call made by the frame ``start`` (default: caller)."""
    frames = capture_frames(start if start is not None else sys._getframe(1))
    entry = _current_entry.get()
    if not frames and entry is None:
        return None
    if entry is not None:
        # The role may open a child graph. Keep restrictions on the invoking
        # chat here, separate from the child's node IDs.
        from dataclasses import replace
        from openprogram.runtime.context.model import Context
        excluded = entry.excluded_call_ids.union(
            *(ctx.excluded_call_ids for ctx in contexts if isinstance(ctx, Context))
        )
        entry = replace(entry, excluded_call_ids=excluded)
    return CallSite(frames=frames, entry=entry)


class bind_site:
    """Make ``site`` the role-call site for the code inside the block."""

    def __init__(self, site: CallSite | None):
        self.site = site
        self.token = None
        self._tool_default_token = None

    def __enter__(self):
        from openprogram.runtime.agent.tool_defaults import _host_default_toolset
        from .state import current_call_id

        site = self.site
        if site is not None:
            site = CallSite(site.frames, site.entry, current_call_id() or None)
            if _host_default_toolset.get() is None:
                self._tool_default_token = _host_default_toolset.set("full")
        self.token = _current_site.set(site)
        return site

    def __exit__(self, *exc):
        if self._tool_default_token is not None:
            from openprogram.runtime.agent.tool_defaults import _host_default_toolset

            _host_default_toolset.reset(self._tool_default_token)
            self._tool_default_token = None
        _current_site.reset(self.token)
        return False


class bind_entry:
    """Mark ``function`` as the running Program entry."""

    def __init__(self, function):
        self.function = function
        self.token = None
        self._tool_default_token = None

    def __enter__(self):
        from openprogram.runtime.agent.tool_defaults import _host_default_toolset
        from openprogram.state.store import _store
        from openprogram.runtime.context.model import Context
        from .state import current_call_id

        context = Context.current()
        entry = ProgramEntry(self.function, _store.get(), current_call_id() or "",
                             context.excluded_call_ids if context is not None else frozenset())
        self.token = _current_entry.set(entry)
        if _host_default_toolset.get() is None:
            self._tool_default_token = _host_default_toolset.set("full")
        return entry

    def __exit__(self, *exc):
        if self._tool_default_token is not None:
            from openprogram.runtime.agent.tool_defaults import _host_default_toolset

            _host_default_toolset.reset(self._tool_default_token)
            self._tool_default_token = None
        _current_entry.reset(self.token)
        return False


def in_role_call() -> CallSite | None:
    """The call site when the current frame is a Program role call."""
    return _in_role_call()


def _in_role_call() -> CallSite | None:
    from .state import current_call_id
    site = _current_site.get()
    if site is not None and site.frame_call_id == (current_call_id() or None):
        return site
    return None


def request_doc() -> str:
    """The docstring for the request about to be sent.

    A role call made in the current frame supplies its caller's docstring.
    A deeper frame entered since then (a tool body, a function registered as
    a tool) supplies its own recorded docstring instead.
    """
    site = _in_role_call()
    if site is not None:
        return site.doc
    from .state import current_call_id
    from openprogram.state.store import _store
    frame_id = current_call_id()
    writer = _store.get()
    if not frame_id or writer is None:
        return ""
    try:
        node = writer.load().nodes.get(frame_id)
    except Exception:
        return ""
    return str(((node.metadata or {}).get("doc") if node is not None else "") or "")


def request_history(context, graph_history: list) -> list:
    """The history messages for one request, following ``context.history``.

    A Program role call without an explicit setting sees no history.
    """
    site = _in_role_call()
    mode = context.history
    if site is not None and not context._history_explicit:
        mode = None
    if mode is None:
        return []
    if mode == "thread":
        return thread_messages(context.thread)
    if site is not None and site.entry is not None:
        return entry_chat_messages(site.entry, context)
    return list(graph_history)


def thread_messages(thread: list[dict]) -> list:
    from openprogram.models.providers.types import AssistantMessage, TextContent, UserMessage
    import time
    messages = []
    now = int(time.time() * 1000)
    for turn in thread:
        text = str(turn.get("text") or "")
        if turn.get("role") == "assistant":
            messages.append(AssistantMessage(
                role="assistant", content=[TextContent(text=text)], api="messages",
                provider="anthropic", model="history", timestamp=now))
        else:
            messages.append(UserMessage(role="user", content=[TextContent(text=text)], timestamp=now))
    return messages


def entry_chat_messages(entry: ProgramEntry, context) -> list:
    """The conversation before the Program entry was called."""
    from openprogram.runtime.context.content import select_history, validate_history_selector
    from openprogram.state.store.session.reading.visibility import render_context
    from openprogram.runtime.context.session_dag.render import render_dag_messages
    graph = entry.writer.load() if entry.writer is not None and entry.call_id else None
    node = graph.nodes.get(entry.call_id) if graph is not None else None
    if node is None:
        validate_history_selector(context.history)
        return []
    head, seen = node, set()
    while head.caller and head.caller != "ROOT" and head.caller in graph.nodes and head.id not in seen:
        seen.add(head.id)
        head = graph.nodes[head.caller]
    read_ids = render_context(
        graph, head_id=head.id, head_seq=node.seq - 1, frame_entry_seq=node.seq,
        render_range=(node.metadata or {}).get("render_range"),
    )
    # Only the visible node crosses from the invoking chat. A role's private
    # store can have unrelated nodes with the same IDs. Keep the entry ID
    # internal to task filtering and leave the active role binding alone.
    selection = context.derive(
        store=None, head_id=None, call_id=None,
        excluded_call_ids=entry.excluded_call_ids | context.excluded_call_ids,
    )
    read_ids = select_history(selection, graph, read_ids, call_id=entry.call_id)
    return render_dag_messages(graph, read_ids, None)


def role_name(instance, site: CallSite | None = None) -> str:
    """The module-level name a role instance is bound to, if any."""
    cached = getattr(instance, "_role_name", None)
    if cached is not None:
        return cached
    site = site if site is not None else _current_site.get()
    modules = [frame.module for frame in reversed(site.frames)] if site is not None else []
    for module_name in dict.fromkeys(modules):
        module = sys.modules.get(module_name)
        for key, value in list(vars(module).items()) if module is not None else ():
            if value is instance and not key.startswith("_"):
                try:
                    object.__setattr__(instance, "_role_name", key)
                except (AttributeError, TypeError):
                    # Slotted or builtin instances refuse the cache attribute; the name is
                    # simply re-resolved next time.
                    _log.debug("role name not cached on %r", type(instance).__name__, exc_info=True)
                return key
    return ""


__all__ = [
    "add_program_root",
    "bind_entry",
    "bind_site",
    "builtin_program_roots",
    "in_role_call",
    "capture_frames",
    "capture_site",
    "entry_chat_messages",
    "is_program_file",
    "request_doc",
    "request_history",
    "thread_messages",
    "role_name",
    "user_program_root",
    "program_roots",
]
