"""A Program that asks again sends the same start of the request again.

A provider reads a prompt from its cache only up to the first byte that
differs. A Program's calls differ in their prompt; the instructions, tools,
docstring and named content in front of it are the same, whoever runs the call
and whichever Runtime or event loop it runs on. Two things make a provider use
that: an unchanged prefix with an unchanged cache key, and, on the wires that
cache only where they are told to, a breakpoint where the repeated part ends.
"""
from __future__ import annotations

import os

import pytest

from openprogram import Agent, Context, Runtime
from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.providers.catalog.register import register_builtins
from openprogram.models.providers.http_transport import provider_loop
from openprogram.models.providers.recording.capture import observing
from openprogram.models.usage.prefix_fingerprint import fingerprint
from openprogram.runtime.agent.scopes import site
from tests.support import request_wire as wire

PAPER = "A paper of some length. " * 400


@pytest.fixture(autouse=True)
def _program(monkeypatch, tmp_path):
    register_builtins()
    # The functions of this file are a Program's: their docstrings go into the request.
    monkeypatch.setattr(site, "_extra_roots", [__file__])
    monkeypatch.setattr(site, "_file_cache", {})
    for name, value in {"ANTHROPIC_API_KEY": "k", "OPENAI_API_KEY": "k", "AZURE_OPENAI_API_KEY": "k", "GEMINI_API_KEY": "k",
                        "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "k"}.items():
        monkeypatch.setenv(name, value)
    # Keys in the environment are read once per profile, so each test has its own.
    set_store_for_testing(AuthStore(root=tmp_path / "profile"))
    yield
    provider_loop.shutdown()
    set_store_for_testing(None)


def lookup(name: str) -> str:
    """Look a term up."""
    return name


class Reviewer(Agent):
    """Reviews papers."""

    def judge(self, question: str) -> str:
        """Judge the paper on one question."""
        return self(question)


def _requests(monkeypatch, api: str, questions: list[str]):
    """The requests of one call per question, each with a Runtime of its own."""
    sent = []
    with wire.recording(monkeypatch, api) as bodies, observing(sent.append):
        for question in questions:
            runtime = Runtime(model="default", max_retries=1)
            runtime.api_model = wire.api_model(api)
            runtime.model, runtime.provider_id = f"{runtime.api_model.provider}:{runtime.api_model.id}", \
                runtime.api_model.provider
            with runtime:
                reviewer = Reviewer(instructions="Be brief.", tools=[lookup], runtime=runtime,
                                    context=Context({"paper": PAPER}))
                assert reviewer.judge(question) == "ok"
    # The model catalog may be read too; it is answered without a network.
    bodies = [body for body in bodies if body.method == "POST"]
    assert len(bodies) == len(sent) == len(questions)
    return [body.json() for body in bodies], sent


@pytest.mark.parametrize("api", wire.APIS)
def test_calls_differ_only_in_their_last_part(monkeypatch, api):
    _bodies, sent = _requests(monkeypatch, api, ["Is it new?", "Is it sound?", "Is it clear?"])
    texts = [[unit.text for unit in request.units()] for request in sent]
    joined = ["\n".join(units) for units in texts]
    common = len(os.path.commonprefix(joined))
    # What is common runs through the instructions, tools, docstring and paper.
    assert all(common >= text.index("Is it ") for text in joined)
    for part in ("Be brief.", "lookup", "Judge the paper", PAPER[-40:-1]):
        assert part in joined[0][:common]
    settings = [fingerprint(request)["settings"] for request in sent]
    assert settings[0] == settings[1] == settings[2]
    if "responses" in api:
        assert settings[0]["cache_key"]


@pytest.mark.parametrize("api", ["anthropic-messages", "bedrock-converse-stream"])
def test_a_breakpoint_ends_what_the_next_call_sends_again(monkeypatch, api):
    """Without it such a wire caches the content only together with the prompt, and reads neither back."""
    (body,), _sent = _requests(monkeypatch, api, ["Is it new?"])
    content = body["messages"][-1]["content"]
    marked, text = [], ""
    for block in content:
        text += block.get("text", "")
        if "cachePoint" in block or "cache_control" in block:
            marked.append(text)
    assert len(marked) == 2
    assert marked[0].endswith(PAPER) and marked[1].endswith("Is it new?")


def test_the_boundary_is_neither_stored_nor_marked_where_no_breakpoint_is_read():
    from openprogram.models.providers.settings.cache_policy import apply_cache_policy
    from openprogram.models.providers.types import TextContent, UserMessage
    from openprogram.models.providers.types import Context as Request

    message = UserMessage(content=[TextContent(text="paper", cache_boundary=True), TextContent(text="ask")],
                          timestamp=0)
    marked = apply_cache_policy(Request(messages=[message]), "anthropic").messages[0].content
    assert [bool(block.cache_control) for block in marked] == [True, True]
    assert "cache_boundary" not in message.model_dump()["content"][0]
    assert apply_cache_policy(Request(messages=[message]), "openai").messages[0] is message


def test_a_runtime_note_does_not_take_the_named_content_from_the_message():
    from openprogram.models.providers.types import UserMessage
    from openprogram.runtime.context.content import add_to_messages

    asked = UserMessage(content="Is it new?", timestamp=0)
    note = UserMessage(content="mode is bypass", synthetic_note=True, timestamp=0)
    sent = add_to_messages(Context({"paper": PAPER}), [asked, note])
    assert PAPER in sent[0].content[0].text and sent[1] is note
