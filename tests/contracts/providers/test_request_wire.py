"""An SDK sends the body its adapter finished, without reading it again.

The adapters build a request in its wire form; ``shared.request_body`` (and
its counterparts of Gemini and Bedrock) hands that to the SDK past its typed
arguments. Two things hold that up: what goes out is what the typed call would
send, for every kind of content an adapter writes, and the SDK does the same
work whatever the length of the conversation.
"""
from __future__ import annotations

import sys
import threading

import pytest

from openprogram.models.providers.catalog.register import register_builtins
from openprogram.models.providers.types import SimpleStreamOptions
from tests.support import request_wire as wire


@pytest.fixture(autouse=True)
def _adapters(monkeypatch):
    register_builtins()
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _through_typed_arguments(patch, api: str) -> None:
    """Have ``api``'s adapter hand its SDK the typed arguments, as an SDK is meant to be called."""
    from openprogram.models.providers.adapters.amazon_bedrock import managed_client
    from openprogram.models.providers.adapters.anthropic import anthropic
    from openprogram.models.providers.adapters.azure_openai_responses import azure_openai_responses
    from openprogram.models.providers.adapters.google import google
    from openprogram.models.providers.adapters.openai_completions import openai_completions
    from openprogram.models.providers.adapters.openai_responses import openai_responses

    def typed_contents(context, model):
        from google.genai import types

        return [types.Content.model_validate(content) for content in google.convert_messages(model, context)]

    if api == "google-generative-ai":
        patch.setattr(google, "_build_contents", typed_contents)
    elif api == "bedrock-converse-stream":
        patch.setattr(managed_client, "converse_stream", lambda client, request: client.converse_stream(**request))
    else:
        adapter = {"anthropic-messages": anthropic, "openai-completions": openai_completions,
                   "openai-responses": openai_responses, "azure-openai-responses": azure_openai_responses}[api]
        patch.setattr(adapter, "prebuilt", lambda params: params)


def _model(api: str, case: str):
    fields = {}
    if api == "anthropic-messages" and case in ("compaction", "fast"):
        fields = {"id": "claude-opus-4-6", "fast": True}
    if case == "audio":
        fields = {"input": ["text", "image", "audio"]}
    if case == "picture_in_a_function_response":
        fields = {"id": "gemini-3-pro-preview"}
    return wire.api_model(api, **fields)


def _cases(api: str) -> dict:
    found = wire.cases(api)
    if api == "google-generative-ai":
        # Gemini 3 takes a tool's pictures inside its response, and wants call ids.
        found["picture_in_a_function_response"] = found["images"]
    return found


#: Set anew for each request: its time, its signature and its number.
_PER_REQUEST = ("authorization", "x-amz-date", "amz-sdk-invocation-id")


def _headers(request: wire.WireRequest) -> dict[str, str]:
    return {name: "set" if name.lower() in _PER_REQUEST else value for name, value in request.headers.items()}


CASES = [(api, case) for api in wire.APIS for case in _cases(api)]


@pytest.mark.parametrize("api,case", CASES, ids=[f"{api}-{case}" for api, case in CASES])
def test_the_request_is_the_one_the_typed_call_sends(monkeypatch, api, case):
    context, options = _cases(api)[case]
    model, options = _model(api, case), SimpleStreamOptions(**options)
    sent = wire.sent_over(monkeypatch, model, context, options)
    with monkeypatch.context() as patch:
        _through_typed_arguments(patch, api)
        typed = wire.sent_over(monkeypatch, model, context, options)
    assert (sent.method, sent.url) == (typed.method, typed.url)
    assert sent.json() == typed.json()
    assert _headers(sent) == _headers(typed)
    if api != "google-generative-ai":  # whose models write a content's fields in an order of their own
        assert sent.body == typed.body


def test_the_cases_hold_every_kind_of_content(monkeypatch):
    """The comparison above says nothing about a block no case sends."""
    body = b"".join(wire.sent_over(monkeypatch, _model("anthropic-messages", case), context,
                                   SimpleStreamOptions(**options)).body
                    for case, (context, options) in _cases("anthropic-messages").items())
    for kind in (b'"text"', b'"image"', b'"tool_use"', b'"tool_result"', b'"thinking"', b'"compaction"',
                 b'"cache_control"', b'"ttl":"1h"', b'"disable_parallel_tool_use"', b'"json_schema"'):
        assert kind in body, kind


#: Packages whose work on a request must not depend on its length.
_SDKS = ("/anthropic/", "/openai/", "/google/genai/", "/botocore/", "/boto3/")


def _sdk_calls(monkeypatch, api: str, messages: int) -> int:
    """How many Python calls the SDK makes for one request of ``messages`` messages."""
    model, context = wire.api_model(api), wire.conversation(api, messages)
    calls = [0]

    def count(frame, event, _argument):
        if event != "call":
            return
        file = frame.f_code.co_filename.replace("\\", "/")
        if any(name in file for name in _SDKS) and "/openprogram/" not in file:
            calls[0] += 1

    threading.setprofile(count)
    sys.setprofile(count)
    try:
        sent = wire.sent_over(monkeypatch, model, context, SimpleStreamOptions(max_tokens=1000))
    finally:
        sys.setprofile(None)
        threading.setprofile(None)
    assert len(sent.body) > messages * 100
    return calls[0]


@pytest.mark.parametrize("api", wire.APIS)
def test_an_sdk_does_the_same_work_for_a_long_conversation(monkeypatch, api):
    _sdk_calls(monkeypatch, api, 10)  # imports, and the first use of the client
    short, long = _sdk_calls(monkeypatch, api, 100), _sdk_calls(monkeypatch, api, 4800)
    assert 0 < short and long <= short + 20, (short, long)


def test_the_count_sees_an_sdk_read_the_conversation(monkeypatch):
    """The measure of the test above grows on the path it guards against."""
    _through_typed_arguments(monkeypatch, "anthropic-messages")
    _sdk_calls(monkeypatch, "anthropic-messages", 10)
    short, long = (_sdk_calls(monkeypatch, "anthropic-messages", size) for size in (100, 400))
    assert long > short + 300 * 10


def test_a_body_field_keeps_its_place_and_an_extra_field_wins():
    from openprogram.models.providers.shared.request_body import prebuilt

    params = {"model": "m", "messages": [{"role": "user", "content": "a"}], "metadata": {"k": 1},
              "extra_headers": {"H": "1"}, "extra_body": {"metadata": {"k": 2}, "speed": "fast"}}
    before = {**params, "extra_body": dict(params["extra_body"])}
    assert prebuilt(params) == {
        "model": "m", "messages": [], "metadata": {}, "extra_headers": {"H": "1"},
        "extra_body": {"messages": params["messages"], "metadata": {"k": 2}, "speed": "fast"}}
    assert params == before
    assert prebuilt({"model": "m"}) == {"model": "m"}
