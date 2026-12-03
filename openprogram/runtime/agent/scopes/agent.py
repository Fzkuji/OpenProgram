"""Agent-graph ownership scopes separated from execution runtime setup."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import uuid

from openprogram.runtime.context.scope import _call_id, _forced_predecessor

_agent_owner = ContextVar("dag_agent_owner", default=None)
# A tool implementation owns its methods, but not the dispatching Agent's graph.
_agent_graph_owner = ContextVar("dag_graph_owner", default=None)
_parent_agent_writer = ContextVar("parent_agent_writer", default=None)
_record_agent_method = ContextVar("record_agent_method", default=True)


@contextmanager
def agent_scope(owner, *, request=False):
    """Give a nested Agent a graph without inheriting parent graph identities.

    Authority, runtime options and cancellation remain bound by the caller.
    A freshly dispatched tool belongs to the dispatching graph; its ordinary
    helpers do not. A different Agent invoked from its body owns a child graph.
    """
    from . import state as state
    from .call import CallScope
    from openprogram.runtime.context import Context
    from openprogram.state.store import SessionNodeWriter, _store
    from openprogram.runtime.agent.scopes.state import (
        _current_tool_call_id,
        _current_tool_call_occurrence_id,
        _tool_call_identity_consumed,
    )

    current = _agent_owner.get()
    direct_tool = bool(state.current_tool_call_occurrence_id() or (
        state.current_tool_call_id() and not state.tool_call_identity_consumed()))
    new_owner = owner is not current and not (
        isinstance(owner, type) and isinstance(current, owner))
    parent_writer = _store.get()
    needs_graph = new_owner or (request and _agent_graph_owner.get() is not owner)
    isolate = needs_graph and not direct_tool and bool(state.current_call_id())
    with ExitStack() as stack:
        link = None
        if isolate and isinstance(parent_writer, SessionNodeWriter):
            owner_type = owner if isinstance(owner, type) else type(owner)
            role = getattr(owner, "_role_name", "") if not isinstance(owner, type) else ""
            label = role or f"agent/{owner_type.__module__}.{owner_type.__qualname__}"
            link = stack.enter_context(CallScope(label, capture_io=True))
            child_id = uuid.uuid4().hex
            parent_writer.store.create_session(
                child_id,
                getattr(getattr(owner, "_spec", None), "id", None) or "agent",
                source="agent",
                parent_session_id=parent_writer.session_id,
                parent_call_id=link.id,
            )
            parent_writer.update(link.id, metadata={"child_session_id": child_id})
            # The child's calls spend the conversation's credential (its
            # pin and binding), not one chosen for the child alone.
            from openprogram.models.usage.context import current_usage_context, usage_scope
            stack.enter_context(usage_scope(
                parent_session_id=current_usage_context().parent_session_id
                or parent_writer.session_id,
            ))
            from openprogram.state.store import _current_turn_id
            from openprogram.state.store.snapshot.checkpoint.helpers import _checkpoint_owner
            if _checkpoint_owner.get() is None:
                token = _checkpoint_owner.set((parent_writer, _current_turn_id.get()))
                stack.callback(_checkpoint_owner.reset, token)
            writer = SessionNodeWriter(parent_writer.store, child_id)
            for var, value in (
                (_parent_agent_writer, parent_writer),
                (_store, writer),
                (_call_id, None),
                (state._forced_node_id, None),
                (_forced_predecessor, None),
                (_current_tool_call_id, None),
                (_current_tool_call_occurrence_id, None),
                (_tool_call_identity_consumed, False),
            ):
                token = var.set(value)
                stack.callback(var.reset, token)
            ambient = Context.current()
            context = (ambient if ambient is not None else Context()).derive(
                store=writer, head_id=None, call_id=None, excluded_call_ids=(),
            )
            stack.enter_context(context.bind())
        if needs_graph and not direct_tool:
            token = _agent_graph_owner.set(owner)
            stack.callback(_agent_graph_owner.reset, token)
        token = _agent_owner.set(owner)
        stack.callback(_agent_owner.reset, token)
        token = _record_agent_method.set(new_owner or direct_tool)
        stack.callback(_record_agent_method.reset, token)
        yield link


_prepared_agent_call = ContextVar("prepared_agent_call", default=False)


@contextmanager
def prepared_agent_call():
    """Let Agent.__call__/arun use the scope already owned by that instance."""
    token = _prepared_agent_call.set(True)
    try:
        yield
    finally:
        _prepared_agent_call.reset(token)


@contextmanager
def agent_request_scope():
    """A standalone agent() invocation owns its graph, even inside a tool."""
    if _prepared_agent_call.get():
        token = _prepared_agent_call.set(False)
        try:
            yield None
        finally:
            _prepared_agent_call.reset(token)
    else:
        with agent_scope(object()) as link:
            yield link


def context_for_agent_graph(context):
    """Carry supplied parent content without re-importing its graph identity."""
    from openprogram.state.store import _store
    parent = _parent_agent_writer.get()
    source = context.store
    if (parent is not None and source is not None
            and source.store is parent.store and source.session_id == parent.session_id):
        return context.derive(store=_store.get(), head_id=None, call_id=None,
                              excluded_call_ids=())
    return context


__all__ = [
    "_agent_owner",
    "_agent_graph_owner",
    "_parent_agent_writer",
    "_record_agent_method",
    "_prepared_agent_call",
    "agent_scope",
    "prepared_agent_call",
    "agent_request_scope",
    "context_for_agent_graph",
]
