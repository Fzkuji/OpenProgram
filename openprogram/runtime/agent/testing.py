"""Test helpers for Agent roles and standalone workflows.

``script_roles`` replaces the model with scripted replies and records every
request, built by the same code path a real call uses::

    from openprogram import Agent, Context, agent, script_roles

    writer = Agent(instructions="Draft reports.", tools=[])
    with script_roles({writer: ["Draft"], agent: ["Shipped"]}) as calls:
        reply = writer("Write a summary", context=Context({"notes": "Shipped"}))
        status = agent("Is it out?")

    request = calls[writer][0]
    assert "Shipped" in request.text
    assert request.history_text == ""
    assert calls[agent][0].prompt == "Is it out?"

Each key is an ``Agent`` instance, whose calls take its replies, or the
function ``agent`` (or ``agent_async``, the same key; requests are recorded
under the one given): the replies of every call made outside the scripted
Agents, through ``agent()``,
``agent_async()``, ``decision.make``, ``llm`` or an Agent with no runtime of
its own. Inside the block no such call reaches a model: one with no reply
left fails. An Agent or ``run_scope(model=...)`` with a runtime of its own
that is not in the script still uses that runtime.

A reply may be a string or any JSON-serializable value (for calls with a
``response_format``). A reply to a choice (``Agent.choose``,
``decision.make``, ``agent(choices=...)``) is the option's name. An exception
reply is raised by the call it answers, through that call's retries, and is
then used up: ``[TimeoutError(), "ok"]`` fails one call and answers the next.
"""
from __future__ import annotations

import contextlib
import json
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Sequence

from openprogram.runtime.agent.runtime import Runtime

_UNSET = object()


@dataclass
class Request:
    """One request a role sent, as the model would receive it."""

    system: str
    history: list[dict]
    current: list[dict]
    blocks: list[dict] = field(repr=False, default_factory=list)

    @property
    def text(self) -> str:
        """Instructions, the docstring, context blocks and the prompt."""
        return "\n\n".join(part for part in [self.system, *(b.get("text", "") for b in self.current)] if part)

    @property
    def prompt(self) -> str:
        texts = [b.get("text", "") for b in self.current if b.get("text")]
        return texts[-1] if texts else ""

    @property
    def history_text(self) -> str:
        return "\n\n".join(b.get("text", "") for b in self.history if b.get("text"))


class RoleCalls(dict):
    """``calls[key]`` is the list of requests answered by that key's replies.

    A key appears once it is sent a request, so ``calls.get(role)`` is None for
    a role never called; reading ``calls[role]`` for one gives an empty list,
    kept like any other.
    """

    def __missing__(self, key):
        value = self[key] = []
        return value


def _split(content: list[dict]) -> Request:
    system = "\n\n".join(b.get("text", "") for b in content if b.get("role") == "system")
    rest = [b for b in content if b.get("role") != "system"]
    index = len(rest)
    while index > 0 and rest[index - 1].get("role") == "user":
        index -= 1
    return Request(system=system, history=rest[:index], current=rest[index:], blocks=list(content))


def _reply_text(reply: Any, *, choice: bool) -> str:
    if isinstance(reply, str):
        if choice and not reply.lstrip().startswith("{"):
            return json.dumps({"call": reply})
        return reply
    return json.dumps(reply, ensure_ascii=False, default=str)


@dataclass
class _Call:
    """One exec call on a scripted runtime: the exception reply its retries meet."""

    raised: BaseException | None = None


_current_call: ContextVar[_Call | None] = ContextVar("_scripted_call", default=None)


class _Script:
    """One key's replies, answered in order, and the requests it was sent."""

    def __init__(self, label: str, replies: Sequence[Any], calls: RoleCalls, key: Any, *,
                 exhausted: str | None = None) -> None:
        self.label = label
        self.pending = list(replies)
        self.calls = calls
        self.key = key
        self.exhausted = exhausted or f"No scripted reply left for {label}."
        self.lock = threading.Lock()

    @contextmanager
    def call(self):
        state = _Call()
        token = _current_call.set(state)
        try:
            yield
        finally:
            _current_call.reset(token)
            if state.raised is not None:
                with self.lock:
                    if self.pending and self.pending[0] is state.raised:
                        self.pending.pop(0)

    def answer(self, content, model=None, **_options):
        from openprogram.runtime.agent.decision import is_picking

        request = _split(content)
        with self.lock:
            self.calls[self.key].append(request)
            if not self.pending:
                raise AssertionError(self.exhausted)
            reply = self.pending[0]
            if isinstance(reply, BaseException):
                state = _current_call.get()
                if state is not None:
                    state.raised = reply
                raise reply
            self.pending.pop(0)
        return _reply_text(reply, choice=is_picking())


class _ScriptedRuntime(Runtime):
    """A Runtime whose model is a script; an exception reply lasts one call."""

    def __init__(self, script: _Script) -> None:
        super().__init__(call=script.answer)
        self._script = script

    def _classify_attempt_failure(self, exc, **kwargs):
        # The same retries as a real model, without the backoff waits: a
        # script answers at once.
        _sleep_s, attempts_used = super()._classify_attempt_failure(exc, **kwargs)
        return 0.0, attempts_used

    def exec(self, *args, **kwargs):
        with self._script.call():
            return super().exec(*args, **kwargs)

    async def async_exec(self, *args, **kwargs):
        with self._script.call():
            return await super().async_exec(*args, **kwargs)


def _ambient_keys() -> tuple[Any, ...]:
    from openprogram.runtime.agent.invoke import agent, agent_async
    return agent, agent_async


@contextmanager
def script_roles(script: Mapping[Any, Sequence[Any]]) -> Iterator[RoleCalls]:
    """Answer the calls inside the block from ``script`` and record the requests.

    ``script`` maps an Agent instance, or the function ``agent``, to its
    replies in order; see the module docstring.
    """
    from openprogram.runtime.agent.core import Agent
    from openprogram.runtime.agent.scopes.state import _current_runtime

    if not isinstance(script, Mapping):
        raise TypeError("script_roles takes a dict of Agent (or agent) -> list of replies")
    ambient_keys = _ambient_keys()
    ambient = [key for key in script if any(key is name for name in ambient_keys)]
    if len(ambient) > 1:
        raise TypeError("agent and agent_async script the same calls; give one of them")
    for key, replies in script.items():
        if not (isinstance(key, Agent) or key in ambient):
            hint = (" (script an instance of it)" if isinstance(key, type) and issubclass(key, Agent)
                    else "")
            raise TypeError(f"script_roles keys are Agent instances or agent; got {key!r}{hint}")
        if isinstance(replies, (str, bytes)) or not isinstance(replies, Sequence):
            raise TypeError(f"The replies for {key!r} must be a list; got {replies!r}")

    calls = RoleCalls()
    ambient_script = _Script(
        "calls outside the scripted Agents", script[ambient[0]] if ambient else (),
        calls, ambient[0] if ambient else ambient_keys[0],
        exhausted=("No scripted reply for a call outside the scripted Agents (agent(), "
                   "decision.make, llm, or an Agent with no runtime): script it with "
                   "{agent: [...]}." if not ambient else None),
    )
    saved = []
    runtimes = [_ScriptedRuntime(ambient_script)]
    try:
        for role, replies in script.items():
            if role in ambient:
                continue
            label = getattr(role, "_role_name", "") or type(role).__name__
            runtime = _ScriptedRuntime(_Script(f"role {label!r}", replies, calls, role))
            runtimes.append(runtime)
            saved.append((role, role.__dict__.get("runtime", _UNSET)))
            role.runtime = runtime
        token = _current_runtime.set(runtimes[0])
        try:
            yield calls
        finally:
            _current_runtime.reset(token)
    finally:
        for role, previous in saved:
            if previous is _UNSET:
                role.__dict__.pop("runtime", None)
            else:
                role.runtime = previous
        for runtime in runtimes:
            with contextlib.suppress(Exception):
                runtime.close()


__all__ = ["Request", "RoleCalls", "script_roles"]
