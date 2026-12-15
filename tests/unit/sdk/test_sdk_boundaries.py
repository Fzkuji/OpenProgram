"""A subclass cannot silently replace the SDK, and a Context reads like the mapping it is."""
from __future__ import annotations

import asyncio
from typing import override

import pytest

from openprogram import Agent, Cancelled, Context
from openprogram.runtime.conversation import ChatAgent


def test_a_method_named_like_an_sdk_method_must_say_it_replaces_it():
    with pytest.raises(TypeError, match=r"Router\.choose replaces Agent\.choose"):
        class Router(Agent):
            def choose(self, paper):
                return paper

    class Picker(Agent):
        @override
        def choose(self, prompt, options, **kwargs):
            return next(iter(options))

    assert Picker().choose("pick", {"a": "first"}) == "a"


def test_a_chat_agent_turn_method_override_must_say_so():
    with pytest.raises(TypeError, match=r"Chat\.run_turn replaces TurnOperations\.run_turn"):
        class Chat(ChatAgent):
            def run_turn(self, request, **options):
                return None

    # On a plain Agent, run_turn is only the deprecated 1.x method: a game's
    # own run_turn is the subclass's business.
    class Game(Agent):
        def run_turn(self, move):
            return move

    assert Game().run_turn("e4") == "e4"


def test_a_setting_cannot_be_a_method():
    with pytest.raises(TypeError, match=r"Tooling\.tools is a method, but 'tools' is an Agent setting"):
        class Tooling(Agent):
            def tools(self):
                return []


def test_reading_a_provider_name_gives_what_it_computes():
    calls = []

    def today(context):
        calls.append(context)
        return "2026-12-14"

    ctx = Context({"notes": "n"}, providers={"today": today})
    assert "today" in ctx and calls == []  # membership does not run the provider
    assert ctx["today"] == "2026-12-14"
    assert dict(ctx) == {"notes": "n", "today": "2026-12-14"}
    assert ctx.get("missing") is None
    assert calls[0] is ctx


def test_a_stored_block_is_a_copy_however_it_is_stored():
    notes = ["a"]
    ctx = Context({"notes": notes})
    ctx["more"] = notes
    notes.append("b")
    assert ctx["notes"] == ["a"] and ctx["more"] == ["a"]


def test_delete_removes_a_name_a_derived_scope_inherited():
    parent = Context({"a": 1, "b": 2})
    child = parent.derive({"a": Context.DELETE})
    child["b"] = Context.DELETE
    assert dict(child) == {}
    assert dict(parent) == {"a": 1, "b": 2}
    assert dict(Context({"a": 3, "b": 4}).merge(child)) == {}


def test_cancelled_is_the_sdks_own_cancellation():
    assert issubclass(Cancelled, BaseException) and not issubclass(Cancelled, Exception)
    assert Cancelled is not asyncio.CancelledError
    assert Cancelled.__name__ == "Cancelled"
