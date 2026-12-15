"""script_roles answers every call in its block, Agent or not, and nothing reaches a model."""
from __future__ import annotations

import asyncio

import pytest

from openprogram import Agent, agent, agent_async, script_roles
from openprogram.runtime.agent import decision
from openprogram.runtime.agent.invoke import llm


def test_agent_scripts_the_calls_outside_the_scripted_agents():
    writer = Agent(instructions="Draft.", tools=[])
    helper = Agent(tools=[])  # not scripted, no runtime of its own
    with script_roles({writer: ["Draft"], agent: ["Shipped", "Helped", "fast", "Done"]}) as calls:
        assert writer("Write it") == "Draft"
        assert agent("Is it out?", tools=[]) == "Shipped"
        assert helper("Help") == "Helped"
        assert decision.make("How fast?", {"fast": "FAST", "slow": "SLOW"}) == "FAST"
        assert llm("Finish") == "Done"
    assert [request.prompt for request in calls[writer]] == ["Write it"]
    assert calls[agent][0].prompt == "Is it out?"
    assert len(calls[agent]) == 4


def test_agent_async_is_the_same_key():
    with script_roles({agent_async: ["one"]}) as calls:
        assert asyncio.run(agent_async("Go", tools=[])) == "one"
    assert calls[agent_async][0].prompt == "Go"


def test_a_call_with_no_reply_fails_instead_of_reaching_a_model():
    writer = Agent(tools=[])
    with script_roles({writer: ["Draft"]}):
        with pytest.raises(Exception, match=r"script it with \{agent: \[\.\.\.\]\}"):
            agent("Unscripted", tools=[])


def test_keys_and_replies_are_checked():
    writer = Agent(tools=[])
    with pytest.raises(TypeError, match="Agent instances or agent; got 'writer'"):
        with script_roles({"writer": ["x"]}):
            pass
    with pytest.raises(TypeError, match="script an instance"):
        with script_roles({Agent: ["x"]}):
            pass
    with pytest.raises(TypeError, match="must be a list"):
        with script_roles({writer: "Draft"}):
            pass
    with pytest.raises(TypeError, match="give one of them"):
        with script_roles({agent: ["x"], agent_async: ["y"]}):
            pass


def test_a_role_never_called_has_no_entry_until_read_and_then_keeps_it():
    writer, other = Agent(tools=[]), Agent(tools=[])
    with script_roles({writer: ["unused"]}) as calls:
        pass
    assert calls.get(writer) is None
    assert calls[other] == []
    calls[other].append("noted")
    assert calls[other] == ["noted"]


def test_an_exception_reply_answers_one_call_and_is_used_up():
    writer = Agent(tools=[])
    with script_roles({writer: [ValueError("model down"), "Recovered"]}) as calls:
        with pytest.raises(Exception, match="model down"):
            writer("First")
        assert writer("Second") == "Recovered"
    assert calls[writer][-1].prompt == "Second"


def test_a_choice_reply_is_the_option_name_without_reading_the_prompt():
    router = Agent(tools=[])
    # The prompt happens to contain the menu's own wording: it is not a choice.
    with script_roles({router: ["lookup", 'Call: {"call": "x"}']}):
        assert router.choose("Which?", {"lookup": "Look it up", "direct": "Answer"}) == "lookup"
        assert router('Say Call: {"call": "x"}') == 'Call: {"call": "x"}'
