"""One way to say each thing: agent() and agent_async() agree, choices have one shape, tools one option."""
from __future__ import annotations

import asyncio
import inspect
import warnings
from contextlib import contextmanager

import pytest

from openprogram import Agent, Runtime, agent, agent_async, script_roles
from openprogram.runtime.agent import decision


def _recording_runtime(reply="ok"):
    """A Runtime whose exec and async_exec record their options and answer ``reply``."""
    runtime = Runtime(call=lambda *args, **kwargs: reply)
    seen: list[dict] = []

    def exec_(**options):
        seen.append(options)
        return reply

    async def async_exec(**options):
        seen.append(options)
        return reply

    runtime.exec = exec_
    runtime.async_exec = async_exec
    return runtime, seen


def test_agent_and_agent_async_take_the_same_options():
    sync = inspect.signature(agent).parameters
    awaited = inspect.signature(agent_async).parameters
    assert [(p.name, p.kind, p.default) for p in sync.values()] == \
        [(p.name, p.kind, p.default) for p in awaited.values()]
    for name in sync:
        if name != "prompt":
            assert f"{name}:" in agent.__doc__, f"agent() does not document {name}"


def test_agent_and_agent_async_send_the_same_request():
    runtime, seen = _recording_runtime()
    assert agent("hello", runtime=runtime, tools=[]) == "ok"
    assert asyncio.run(agent_async("hello", runtime=runtime, tools=[])) == "ok"
    assert seen[0] == seen[1]
    assert seen[0]["max_iterations"] == 20


def test_agent_async_names_itself_in_a_bad_call():
    with pytest.raises(TypeError, match="agent_async"):
        asyncio.run(agent_async("hello", toolz=[]))
    with pytest.raises(TypeError, match=r"agent_async\(\) prompt"):
        asyncio.run(agent_async(42))


def test_tools_takes_a_toolset_name():
    runtime, seen = _recording_runtime()
    agent("hello", runtime=runtime, tools="full", tools_deny=["bash"])
    assert seen[0]["toolset"] == "full" and seen[0]["tools"] is None
    assert seen[0]["tools_deny"] == ["bash"]


def test_an_agents_toolset_name_reaches_its_methods_exec_calls():
    from openprogram.runtime.agent.runtime.shared import _current_agent_options

    runtime, seen = _recording_runtime()

    class Researcher(Agent):
        tools = "research"

        def defaults(self):
            """What Runtime.exec reads for options a method's call leaves out."""
            return dict(_current_agent_options.get())

    role = Researcher(runtime=runtime)
    role("hello")
    assert seen[-1]["toolset"] == "research" and seen[-1]["tools"] is None
    defaults = role.defaults()
    assert defaults["toolset"] == "research" and defaults["tools"] is None


def test_the_old_tool_options_warn_where_they_are_written():
    runtime, seen = _recording_runtime()
    with pytest.warns(DeprecationWarning, match=r'agent\(toolset=\.\.\.\) is deprecated.*tools="full"') as caught:
        agent("hello", runtime=runtime, toolset="full")
    assert caught[0].filename == __file__
    assert seen[0]["toolset"] == "full"

    with pytest.warns(DeprecationWarning, match=r"Agent\(tools_allow=\.\.\.\)") as caught:
        role = Agent(tools_allow=["read"], runtime=runtime)
    assert caught[0].filename == __file__
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        role("hello")  # warned once, where it was configured
    assert seen[-1]["tools_allow"] == ["read"]


def test_choose_and_achoose_pick_the_same_way():
    role = Agent(instructions="Route.", tools=[])
    options = {"lookup": "Needs notes", "direct": "Answer directly"}
    with script_roles({role: ["direct", "lookup"]}) as calls:
        assert role.choose("Which?", options) == "direct"
        assert asyncio.run(role.achoose("Which?", options)) == "lookup"
    assert len(calls[role]) == 2
    assert calls[role][0].prompt == calls[role][1].prompt
    with pytest.raises(ValueError, match="Choice options"):
        role.choose("Which?", {"": "nothing"})


def test_decision_make_runs_outside_an_agent(monkeypatch):
    from openprogram.runtime.agent.scopes import runtime as scopes

    class Picker:
        def exec(self, **options):
            return '{"call": "fast"}'

    opened = []

    @contextmanager
    def runtime_scope():
        opened.append(True)
        yield Picker()

    monkeypatch.setattr(scopes, "runtime_scope", runtime_scope)
    assert decision.make("How fast?", {"fast": "FAST", "slow": "SLOW"}) == "FAST"
    assert opened == [True]
