"""Persistent turns: a configured Agent running one turn of a saved session.

:class:`TurnOperations` gives ``ChatAgent`` its turn methods; the functions
below are what those methods run, so the deprecated ``Agent.run_turn`` family
runs the same turn. A turn runs on the conversation engine through
``engine_link``, and its request keeps its transport authority and durable
execution identity.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, copy_context
from copy import copy, deepcopy
from dataclasses import asdict
import logging
import threading

from openprogram.models.providers.structured_output import model_output, output_model
from openprogram.runtime.agent import engine_link
from openprogram.runtime.agent.turns.request import _InheritParent
from openprogram.runtime.context import Context

_log = logging.getLogger(__name__)

_current_turn_agent = ContextVar('current_turn_agent', default=None)


def prepare_turn_request(agent, request):
    """Apply the agent's configuration before the runtime freezes its contract."""
    spec = getattr(agent, '_spec', None)
    if spec is None and not agent._options and all(getattr(agent, name, None) is None for name in
                            ('model', 'instructions', 'tools', 'effort')):
        return request
    request = copy(request)
    profile = deepcopy(request.profile_snapshot if request.profile_snapshot is not None
                       else spec.to_dict() if spec is not None
                       else engine_link.agent_profile(request.agent_id))
    if agent.instructions is not None:
        profile['system_prompt'] = agent.instructions
    if agent.model is not None:
        model = agent.model
        if spec is not None and model == spec.model.id and spec.model.provider:
            model = f'{spec.model.provider}/{model}'
        request.model_override = model
    if agent.effort is not None:
        request.thinking_effort = agent.effort
    policy = dict(profile.get('tools') or {}) if isinstance(profile.get('tools'), dict) else {}
    if isinstance(agent.tools, str):
        # A toolset's name: the turn's tools are that set of the registry.
        policy['toolset'] = agent.tools
        profile['tools'] = policy
    elif agent.tools is not None:
        unnamed = [tool for tool in agent.tools if not isinstance(tool, str)]
        if unnamed:
            raise TypeError(
                "A persistent turn takes its tools from the session's tool registry, so "
                f"{type(agent).__name__}.tools must be registered tool names; got {unnamed[0]!r}. "
                "Python functions are tools of a direct call: Agent(tools=[fn])(prompt).")
        request.tools_override = [tool for tool in agent.tools
                                  if request.tools_override is None or tool in request.tools_override]
    if agent._options.get('response_format') is not None:
        response_format = agent._options['response_format']
        model = output_model(response_format)
        # The request is stored, so a Pydantic class goes as its schema; the
        # turn's structured output is the validated JSON value.
        request.response_format = (asdict(model_output(model)) if model is not None
                                   else response_format)
    if agent._options.get('tools_deny'):
        policy['disabled'] = list(dict.fromkeys([*(policy.get('disabled') or []),
                                                *agent._options['tools_deny']]))
        profile['tools'] = policy
    turn_options = {name: agent._options[name] for name in
                    ('max_iterations', 'tool_choice', 'parallel_tool_calls')
                    if name in agent._options}
    if turn_options:
        profile['_agent_turn_options'] = turn_options
    request.profile_snapshot = profile
    return request


@contextmanager
def turn_scope(agent, request, context=None):
    """Bind the turn's Context and mark ``agent`` as the turn's owner."""
    from ..scopes.agent import _agent_owner, _agent_graph_owner
    ambient = Context.current()
    active = ambient.derive() if ambient is not None else Context()
    if agent.context is not None:
        active = active.merge(agent.context)
    if context is not None:
        if not isinstance(context, Context):
            raise TypeError('Agent context must be a Context.')
        active = active.merge(context)
    if active.session_id is not None and active.session_id != request.session_id:
        raise ValueError('Agent request and Context must identify the same session.')
    if active.head_id is not None:
        if isinstance(request.branch_from, _InheritParent):
            request.branch_from = active.head_id
    with ExitStack() as stack:
        stack.enter_context(active.bind())
        for variable in (_current_turn_agent, _agent_owner, _agent_graph_owner):
            token = variable.set(agent)
            stack.callback(variable.reset, token)
        yield


def run_agent_turn(agent, request, *, context=None, on_event=None, cancel_event=None,
                   execution_context=None):
    """Run one persistent session turn for ``agent``."""
    request = prepare_turn_request(agent, request)
    cancel_event = threading.Event() if cancel_event is None else cancel_event
    with turn_scope(agent, request, context):
        return copy_context().run(engine_link.run_turn, request, on_event=on_event,
                                  cancel_event=cancel_event,
                                  execution_context=execution_context)


def resume_agent_turn(agent, continuation, *, context=None, on_event=None,
                      cancel_event=None, execution_context=None):
    """Resume a saved continuation for ``agent``, without re-admission."""
    from dataclasses import is_dataclass, replace
    request = copy(continuation.request)
    if request is not continuation.request:
        if is_dataclass(continuation):
            continuation = replace(continuation, request=request)
        else:
            continuation = copy(continuation)
            continuation.request = request
    cancel_event = threading.Event() if cancel_event is None else cancel_event
    with turn_scope(agent, request, context):
        return copy_context().run(engine_link.resume_turn, continuation, on_event=on_event,
                                  cancel_event=cancel_event,
                                  execution_context=execution_context)


async def await_turn(operation, value, **options):
    """Run ``operation(value, **options)`` on a thread and await it.

    Cancelling the awaiting task fires the turn's cancel event and waits for
    the turn's cooperative cleanup before the cancellation propagates.
    """
    cancel = options.get('cancel_event')
    if cancel is None:
        cancel = threading.Event()
        options['cancel_event'] = cancel
    worker = asyncio.create_task(asyncio.to_thread(operation, value, **options))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Fired, not only set: the turn's loop and the tool it runs are
        # cut at once (``run_control.wakeups``), not at the next poll.
        from openprogram.runtime.execution.run_control.wakeups import set_and_fire
        set_and_fire(cancel)
        # Do not leave the owner thread writing after this call unwinds.
        # A caller under an anyio cancel scope is cancelled again at
        # every await, so one shielded await would return at once.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled() and worker.exception() is not None:
            # The cancellation is what propagates; the worker's own error is moot.
            _log.debug("worker failed after cancellation", exc_info=worker.exception())
        raise


class TurnOperations:
    """Persistent session turns, mixed into ``ChatAgent``.

    The turn methods take the host's ``TurnRequest`` (or the continuation a
    paused turn saved), run it on the conversation engine with this agent's
    configuration, and return the host's ``TurnResult``. The engine is
    registered by importing ``openprogram.runtime.conversation``.
    """

    # The SDK's own methods here: a subclass that defines one of these names
    # must mark it ``@typing.override`` (see ``Agent.__init_subclass__``).
    _sdk_entry_points = frozenset({"run_turn", "resume_turn", "arun_turn", "aresume_turn"})

    def run_turn(self, request, *, context=None, on_event=None, cancel_event=None,
                 execution_context=None):
        """Run a persistent session turn, emitting the standard runtime events.

        The request retains transport authority and durable execution identity.
        A caller may supply Context.for_session for an explicit session store.
        Pause/steer ownership remains with the existing production driver.
        """
        return run_agent_turn(self, request, context=context, on_event=on_event,
                              cancel_event=cancel_event, execution_context=execution_context)

    def resume_turn(self, continuation, *, context=None, on_event=None,
                    cancel_event=None, execution_context=None):
        """Resume the saved request and configuration, without re-admission."""
        return resume_agent_turn(self, continuation, context=context, on_event=on_event,
                                 cancel_event=cancel_event,
                                 execution_context=execution_context)

    async def arun_turn(self, request, **options):
        """Await a session turn; cancelling the task cancels its running turn."""
        return await await_turn(self.run_turn, request, **options)

    async def aresume_turn(self, continuation, **options):
        """Await a saved continuation with the same cancellation contract."""
        return await await_turn(self.resume_turn, continuation, **options)


__all__ = [
    "TurnOperations",
    "await_turn",
    "prepare_turn_request",
    "resume_agent_turn",
    "run_agent_turn",
    "turn_scope",
]
