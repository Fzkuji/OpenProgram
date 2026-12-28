"""The gateway's ports of magpie behaviour: image, video, embedding and rerank
models listed and served, the per-agent list names, attribution of Cursor and
of Codex under another app, effort fitting, sampling rules, subagent picks,
Chat Completions' request fields and the unknown-path answer.

Providers and vendor calls are stood in for (``media._send``), so nothing
leaves the machine.
"""
from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openprogram.models.gateway.conversion import GatewayError
from openprogram.models.providers.types import Model

from .conftest import MODELS
from .test_gateway_protocols import REF, provider  # noqa: F401 - the scripted provider fixture

ROWS = {
    "openai": [{"id": "gpt-image-1"}, {"id": "text-embedding-3-small", "context_window": 8192},
               {"id": "sora-2"}, {"id": "gpt-5", "output_modalities": ["text"]}, {"id": "whisper-1"}],
    "openrouter": [{"id": "google/gemini-2.5-flash-image", "output_modalities": ["text", "image"],
                    "input_modalities": ["text", "image"]},
                   {"id": "cohere/rerank-v3.5"}],
    "google": [{"id": "gemini-2.5-flash-image", "output_modalities": ["text", "image"]},
               {"id": "imagen-4.0-generate-001"}],
    "anthropic": [{"id": "claude-image-x"}],
}
APIS = {"openai": "openai-responses", "openrouter": "openai-completions", "google": "google-generative-ai",
        "anthropic": "anthropic-messages"}
BASES = {"openai": "https://api.openai.com/v1", "openrouter": "https://openrouter.ai/api/v1",
         "google": "https://generativelanguage.googleapis.com/v1beta", "anthropic": "https://api.anthropic.com"}


class Vendor:
    """The vendor calls: each answered from ``replies`` in turn."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.replies: list[tuple[int, Any]] = []
        self.recorded: list[tuple] = []

    async def send(self, method, url, *, headers, json_body=None, data=None, files=None, params=None, timeout=0):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json_body, "data": data,
                           "files": files, "params": params})
        status, body = self.replies.pop(0)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return status, raw, "video/mp4" if isinstance(body, bytes) else "application/json"


@pytest.fixture
def vendor(monkeypatch, models) -> Vendor:
    from openprogram.models.gateway import media
    fake = Vendor()
    keys = {"openai": "sk-openai", "openrouter": "sk-or", "google": "g-key", "anthropic": "sk-ant"}
    monkeypatch.setattr(media, "_providers", lambda: list(ROWS))
    monkeypatch.setattr(media, "_provider_rows", lambda p: [dict(r) for r in ROWS.get(p, [])])
    monkeypatch.setattr(media, "_provider_label", lambda p: p.title())
    monkeypatch.setattr(media, "_api", lambda p: APIS[p])
    monkeypatch.setattr(media, "native_base", lambda p: BASES[p])
    monkeypatch.setattr(media, "_key", lambda p: keys[p])
    monkeypatch.setattr(media, "_send", fake.send)
    monkeypatch.setattr(media, "_record", lambda *a: fake.recorded.append(a))
    fake.keys = keys
    models(MODELS)
    return fake


def _app() -> TestClient:
    from openprogram.interfaces.server.routes import gateway
    app = FastAPI()
    gateway.register(app)
    return TestClient(app)


def _run(coro):
    import asyncio
    return asyncio.run(coro)


# Which kinds are listed

def test_list_kinds_reads_the_query_as_magpie_does() -> None:
    from openprogram.models.gateway.media import KINDS, list_kinds
    assert list_kinds(None) == {"chat"}
    assert list_kinds(None, cherry=True) == set(KINDS)
    assert list_kinds(None, cherry=True, text_format=True) == {"chat"}
    assert list_kinds(["image, embedding", "rerank"]) == {"image", "embedding", "rerank"}
    assert list_kinds(["all"]) == set(KINDS)
    with pytest.raises(GatewayError) as refused:
        list_kinds(["image,audio"])
    assert refused.value.status == 400 and 'kind "audio"' in refused.value.message


def test_model_kinds_are_told_by_catalogue_row_and_id() -> None:
    from openprogram.models.gateway.media import kind_of
    assert kind_of({"id": "text-embedding-3-small"}) == "embedding"
    assert kind_of({"id": "voyage-3"}) == "embedding"
    assert kind_of({"id": "bge-reranker-v2-m3"}) == "rerank"
    assert kind_of({"id": "sora-2"}) == "video"
    assert kind_of({"id": "gpt-image-1"}) == "image"
    assert kind_of({"id": "gemini-2.5-flash-image", "output_modalities": ["text", "image"]}) == "image"
    # a text model that can put a chart in its answer isn't an image model
    assert kind_of({"id": "gpt-5", "output_modalities": ["text", "image"]}) == ""
    assert kind_of({"id": "whisper-1"}) == ""
    assert kind_of({"id": "wan2.2-t2v"}) == ""


def test_models_route_lists_the_kinds_asked_for(vendor) -> None:
    with _app() as client:
        plain = client.get("/gateway/openai/v1/models").json()
        media = client.get("/gateway/openai/v1/models?kind=image,embedding").json()
        cherry = client.get("/gateway/openai/v1/models", headers={"user-agent": "Mozilla/5.0 CherryStudio/1.5.0"}).json()
        pasted = client.get("/gateway/openai/v1/models?format=text",
                            headers={"user-agent": "Mozilla/5.0 CherryStudio/1.5.0"}).json()
        bad = client.get("/gateway/openai/v1/models?kind=audio")
    assert [m["id"] for m in plain["data"]] == [m["id"] for m in MODELS]
    by_id = {m["id"]: m for m in media["data"]}
    assert set(by_id) == {"openai/gpt-image-1", "openrouter/google/gemini-2.5-flash-image",
                          "google/gemini-2.5-flash-image", "google/imagen-4.0-generate-001",
                          "openai/text-embedding-3-small"}
    image = by_id["openrouter/google/gemini-2.5-flash-image"]
    assert image["kind"] == "image" and image["output_modalities"] == ["image"]
    assert image["modalities"] == {"input": ["text", "image"], "output": ["image"]}
    assert image["supported_endpoint_types"] == ["image-generation"]
    assert image["openprogram_label"] == "google/gemini-2.5-flash-image · Openrouter"
    embedding = by_id["openai/text-embedding-3-small"]
    assert embedding["native_endpoints"] == ["/v1/embeddings"] and embedding["context_window"] == 8192
    kinds = {m.get("kind", "chat") for m in cherry["data"]}
    assert kinds == {"chat", "image", "video", "embedding", "rerank"}
    assert {m.get("kind", "chat") for m in pasted["data"]} == {"chat"}
    assert bad.status_code == 400 and 'kind "audio"' in bad.json()["error"]["message"]


# Embeddings and rerank

def test_embeddings_pass_through_with_the_providers_model_id(vendor) -> None:
    answer = {"object": "list", "data": [{"embedding": [0.1, 0.2]}], "usage": {"prompt_tokens": 3}}
    vendor.replies.append((200, answer))
    with _app() as client:
        reply = client.post("/gateway/openai/v1/embeddings",
                            json={"model": "openai/text-embedding-3-small", "input": "hi", "dimensions": 2})
    assert reply.status_code == 200 and reply.json() == answer
    call = vendor.calls[0]
    assert call["url"] == "https://api.openai.com/v1/embeddings"
    assert call["json"] == {"model": "text-embedding-3-small", "input": "hi", "dimensions": 2}
    assert call["headers"] == {"Authorization": "Bearer sk-openai"}
    assert vendor.recorded[0][1] == "text-embedding-3-small" and vendor.recorded[0][4] == 3


def test_rerank_refused_credential_is_a_502_not_a_401(vendor) -> None:
    vendor.replies.append((401, {"error": {"message": "bad key"}}))
    with _app() as client:
        reply = client.post("/gateway/openai/v1/rerank",
                            json={"model": "openrouter/cohere/rerank-v3.5", "query": "q", "documents": ["a"]})
    assert reply.status_code == 502
    assert "credential for openrouter was refused: bad key" in reply.json()["error"]["message"]
    assert vendor.calls[0]["url"] == "https://openrouter.ai/api/v1/rerank"


def test_retrieved_tokens_reads_each_vendors_count() -> None:
    from openprogram.models.gateway.media import retrieved_tokens
    assert retrieved_tokens(b'{"usage":{"prompt_tokens":4}}') == 4
    assert retrieved_tokens(b'{"usage":{"total_tokens":9}}') == 9
    assert retrieved_tokens(b'{"meta":{"billed_units":{"input_tokens":7}}}') == 7
    assert retrieved_tokens(b"nope") == 0


# Images

def test_an_images_api_model_draws_there(vendor) -> None:
    vendor.replies.append((200, {"data": [{"b64_json": "AAA"}, {"b64_json": "BBB"}],
                                 "usage": {"input_tokens": 5, "output_tokens": 7}}))
    with _app() as client:
        reply = client.post("/gateway/openai/v1/images/generations",
                            json={"model": "openai/gpt-image-1", "prompt": "a cat", "n": 2, "size": "1024x1024"})
    body = reply.json()
    assert reply.status_code == 200
    assert body["model"] == "openai/gpt-image-1"
    assert body["data"] == [{"b64_json": "AAA", "mime_type": "image/png"}, {"b64_json": "BBB", "mime_type": "image/png"}]
    assert body["usage"] == {"input_tokens": 5, "output_tokens": 7, "total_tokens": 12}
    sent = vendor.calls[0]
    assert sent["url"] == "https://api.openai.com/v1/images/generations"
    assert sent["json"] == {"model": "gpt-image-1", "prompt": "a cat", "n": 2, "size": "1024x1024"}


def test_an_image_chat_model_is_asked_in_chat(vendor) -> None:
    from openprogram.models.gateway import media
    vendor.replies.append((200, {"choices": [{"message": {
        "content": "Here it is", "images": [{"image_url": {"url": "data:image/webp;base64,QUJD"}}]}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3}}))
    out = _run(media.draw({"model": "openrouter/google/gemini-2.5-flash-image", "prompt": "a dog",
                           "background": "transparent"}, harness="t"))
    assert out["data"] == [{"b64_json": "QUJD", "mime_type": "image/webp"}]
    assert out["text"] == "Here it is"
    sent = vendor.calls[0]
    assert sent["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert sent["json"]["modalities"] == ["image", "text"]
    assert sent["json"]["messages"][0]["content"][0]["text"] == "a dog Transparent background."


def test_a_gemini_image_model_at_google_draws_on_generate_content(vendor) -> None:
    from openprogram.models.gateway import media
    vendor.replies.append((200, {"candidates": [{"content": {"parts": [
        {"text": "thinking", "thought": True}, {"inlineData": {"mimeType": "image/png", "data": "UE5H"}}]}}],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2}}))
    out = _run(media.draw({"model": "google/gemini-2.5-flash-image", "prompt": "x"}, harness="t"))
    assert out["data"] == [{"b64_json": "UE5H", "mime_type": "image/png"}]
    sent = vendor.calls[0]
    assert sent["url"] == ("https://generativelanguage.googleapis.com/v1beta/models/"
                           "gemini-2.5-flash-image:generateContent")
    assert sent["headers"] == {"x-goog-api-key": "g-key"}
    assert sent["json"]["generationConfig"] == {"responseModalities": ["TEXT", "IMAGE"]}


def test_a_drawing_goes_to_the_other_api_when_the_first_isnt_served(vendor) -> None:
    from openprogram.models.gateway import media
    vendor.replies += [(404, {"error": {"message": "no such route"}}),
                       (200, {"data": [{"url": "https://cdn.example/a.png", "revised_prompt": "a fox, painted"}]})]
    out = _run(media.draw({"model": "openai/gpt-5-image", "prompt": "a fox"}, harness="t"))
    assert [c["url"] for c in vendor.calls] == ["https://api.openai.com/v1/chat/completions",
                                                "https://api.openai.com/v1/images/generations"]
    assert out["data"] == [{"url": "https://cdn.example/a.png", "revised_prompt": "a fox, painted"}]


def test_a_drawing_is_refused_before_any_call_when_it_cant_be_one(vendor) -> None:
    from openprogram.models.gateway import media
    for body, status in (({"model": "openai/gpt-image-1"}, 400),
                         ({"model": "openai/gpt-image-1", "prompt": "x", "n": 5}, 400),
                         ({"prompt": "x"}, 400),
                         ({"model": "nobody/thing", "prompt": "x"}, 404),
                         ({"model": "anthropic/claude-image-x", "prompt": "x"}, 400)):
        with pytest.raises(GatewayError) as refused:
            _run(media.draw(body, harness="t"))
        assert refused.value.status == status, body
    assert vendor.calls == []
    vendor.replies.append((200, {"data": []}))
    with pytest.raises(GatewayError) as nothing:
        _run(media.draw({"model": "openai/gpt-image-1", "prompt": "x"}, harness="t"))
    assert nothing.value.status == 502 and "drew nothing" in nothing.value.message


def test_dall_e_alone_is_sent_a_response_format(vendor) -> None:
    from openprogram.models.gateway import media
    vendor.replies.append((200, {"data": [{"url": "https://cdn.example/b.png"}]}))
    _run(media.draw({"model": "openai/dall-e-3", "prompt": "x", "response_format": "url"}, harness="t"))
    assert vendor.calls[0]["json"]["response_format"] == "url"


# Videos

def test_a_video_id_says_its_provider_its_id_there_and_its_key(vendor) -> None:
    from openprogram.models.gateway import media, videos
    vendor.replies.append((200, {"id": "video_abc.1", "object": "video", "model": "sora-2", "status": "queued"}))
    with _app() as client:
        made = client.post("/gateway/openai/v1/videos", json={"model": "openai/sora-2", "prompt": "waves"}).json()
        provider_id, theirs, _, mark = videos.parse_video_id(made["id"])
        assert (provider_id, theirs, mark) == ("openai", "video_abc.1", media.key_mark("sk-openai"))
        assert made["model"] == "openai/sora-2" and made["status"] == "queued"
        assert vendor.calls[0]["json"] == {"model": "sora-2", "prompt": "waves"}
        vendor.replies.append((200, {"id": "video_abc.1", "model": "sora-2", "status": "completed"}))
        got = client.get(f"/gateway/openai/v1/videos/{made['id']}").json()
        assert got["id"] == made["id"] and got["status"] == "completed"
        assert vendor.calls[1]["url"] == "https://api.openai.com/v1/videos/video_abc.1"
        vendor.replies.append((200, b"MP4DATA"))
        content = client.get(f"/gateway/openai/v1/videos/{made['id']}/content?variant=thumbnail")
        assert content.content == b"MP4DATA" and vendor.calls[2]["params"] == {"variant": "thumbnail"}
        vendor.keys["openai"] = "sk-other"
        gone = client.get(f"/gateway/openai/v1/videos/{made['id']}")
        assert gone.status_code == 404
        assert client.get("/gateway/openai/v1/videos/video_nonsense").status_code == 404


def test_a_video_form_goes_on_as_a_form(vendor) -> None:
    vendor.replies.append((200, {"id": "v1", "model": "sora-2", "status": "queued"}))
    with _app() as client:
        client.post("/gateway/openai/v1/videos", data={"model": "openai/sora-2", "prompt": "waves", "seconds": "4"},
                    files={"input_reference": ("ref.png", b"PNG", "image/png")})
    sent = vendor.calls[0]
    assert sent["data"] == {"model": "sora-2", "prompt": "waves", "seconds": "4"}
    assert sent["files"] == [("input_reference", ("ref.png", b"PNG", "image/png"))]


def test_video_ids_round_trip_ids_with_dots() -> None:
    from openprogram.models.gateway.videos import parse_video_id, video_id
    made = video_id("openai", "a.b/c==", 1700000000, "")
    assert parse_video_id(made) == ("openai", "a.b/c==", 1700000000, "0")
    assert base64.urlsafe_b64decode(made.split(".")[1] + "==").decode() == "a.b/c=="


# What a path the gateway doesn't serve is answered

def test_an_unknown_path_names_what_the_gateway_serves(vendor) -> None:
    with _app() as client:
        openai = client.post("/gateway/openai/v1/assistants", json={})
        anthropic = client.get("/gateway/anthropic/v1/files")
    assert openai.status_code == 404 and "/v1/images/generations" in openai.json()["error"]["message"]
    assert anthropic.status_code == 404 and anthropic.json()["type"] == "error"


# The names agents read

def test_cindy_is_never_offered_ultra_and_reads_provider_qualified_names(models) -> None:
    from openprogram.models.gateway import model_information
    models([{"id": "openai/gpt-5", "provider": "openai", "provider_label": "OpenAI", "name": "GPT-5",
             "reasoning": True, "thinking_levels": ["low", "high", "max", "ultra"]}])
    entry = model_information.models_list("cindy")["data"][0]
    assert entry["reasoning_levels"] == ["low", "high", "max"]
    assert entry["display_name"] == "GPT-5 · OpenAI"
    other = model_information.models_list("dsh")["data"][0]
    assert other["name"] == "GPT-5 · OpenAI" and "ultra" in other["reasoning_levels"]
    assert model_information.models_list("dim")["data"][0]["display_name"] == "GPT-5 · OpenAI"


def test_claude_code_discovery_is_shown_aliases_it_keeps(models) -> None:
    from openprogram.models.gateway import conversion, model_information
    from openprogram.models.gateway.desktop import ALIAS
    models(MODELS + [{"id": "anthropic/claude-sonnet-4-5", "provider": "anthropic", "name": "Claude Sonnet 4.5"}])
    headers = {"anthropic-version": "2023-06-01", "user-agent": "claude-cli/2.1.0 (external, cli)"}
    assert model_information.claude_code_discovers(headers)
    assert not model_information.claude_code_discovers({"user-agent": "claude-cli/2.1.0"})
    with _app() as client:
        listed = client.get("/gateway/anthropic/v1/models", headers=headers).json()["data"]
        plain = client.get("/gateway/anthropic/v1/models").json()["data"]
    ids = [m["id"] for m in listed]
    assert ids[2] == "anthropic/claude-sonnet-4-5"
    assert ids[0].startswith(ALIAS) and conversion.unaliased(ids[0]) == "deepseek/deepseek-chat"
    assert listed[0]["display_name"] == "DeepSeek Chat · deepseek"
    assert [m["id"] for m in plain] == [m["id"] for m in MODELS] + ["anthropic/claude-sonnet-4-5"]


# Cursor Private Inference and Codex under another app

class _Request:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
        self.scope: dict[str, Any] = {}
        self.query_params = None


def test_any_cursor_user_agent_is_cursor_private_inference() -> None:
    from openprogram.models.gateway.attribution import CURSOR_LOCAL, agent_of
    assert agent_of(_Request({"user-agent": "Cursor-CLI/1.2"}), "openai-chat") == CURSOR_LOCAL
    assert agent_of(_Request({"user-agent": "cursor/0.50"}), "openai-chat") == CURSOR_LOCAL


def test_codex_under_claude_code_or_t3_code_is_codex() -> None:
    from openprogram.models.gateway.attribution import codex_for_host
    assert codex_for_host({"user-agent": "Claude Code/1.0", "x-codex-window-id": "w"})
    assert codex_for_host({"originator": "T3 Code", "x-codex-turn-metadata": "{}"})
    assert not codex_for_host({"user-agent": "Claude Code/1.0"})
    assert not codex_for_host({"user-agent": "Zed/1.0", "x-codex-window-id": "w"})


def test_cursor_is_told_vision_only_when_it_is_known(monkeypatch) -> None:
    from openprogram.models.gateway import model_information
    from openprogram.models.providers.catalog.sources import models_dev
    monkeypatch.setattr(models_dev, "lookup", lambda provider, model: None)
    unknown = model_information.cursor_local_model({}, {"id": "x/y", "api": "openai-completions"})
    assert "supports_vision" not in unknown["capabilities"]
    monkeypatch.setattr(models_dev, "lookup", lambda provider, model: {"input_modalities": ["text"]})
    known = model_information.cursor_local_model({}, {"id": "x/y", "api": "openai-completions"})
    assert known["capabilities"]["supports_vision"] is False


# Effort and sampling

def test_effort_is_fitted_to_the_nearest_level_a_tie_going_up() -> None:
    from openprogram.models.gateway import conversion as cv
    assert cv.nearest_effort("medium", ["low", "high"]) == "high"
    assert cv.nearest_effort("xhigh", ["low", "medium", "high"]) == "high"
    assert cv.nearest_effort("minimal", ["none", "low", "high"]) == "low"
    assert cv.effort_word("ultra") == "max" and cv.effort_word("extra_high") == "xhigh"
    assert cv.effort_word("turbo") == ""
    model = Model(id="m", name="m", api="openai-completions", provider="p", base_url="", reasoning=True,
                  thinking_levels=["low", "medium", "high"])
    assert cv.reasoning_level(model, "max") == "high"
    assert [cv.budget_level(b) for b in (0, 1024, 8000, 16000, 64000, "x")] == \
        ["medium", "low", "medium", "high", "xhigh", "medium"]


def test_temperature_is_left_out_for_models_that_refuse_it(monkeypatch) -> None:
    from openprogram.models.gateway import conversion as cv
    from openprogram.models.providers.catalog.sources import models_dev
    monkeypatch.setattr(models_dev, "lookup", lambda provider, model: None)

    def model(model_id, provider="p", base=""):
        return Model(id=model_id, name=model_id, api="openai-completions", provider=provider, base_url=base)
    assert cv.temperature(model("claude-opus-4-7"), 0.2) is None
    assert cv.temperature(model("claude-sonnet-4-5"), 0.2) == 0.2
    assert cv.temperature(model("kimi-k2.5", "moonshot"), 0.2) is None
    assert cv.temperature(model("kimi-k2.5", "openrouter", "https://openrouter.ai/api/v1"), 0.2) == 0.2
    assert cv.temperature(model("kimi-k2-0905", "moonshot"), 0.2) == 0.2
    assert cv.temperature(model("k3", "x", "https://ark.cn-beijing.volces.com/api/v3"), 0.2) is None
    assert cv.temperature(model("gpt-5"), True) is None
    monkeypatch.setattr(models_dev, "lookup", lambda provider, model: {"temperature_param": False})
    assert cv.temperature(model("o3"), 0.2) is None


def test_a_temperature_refused_by_name_is_asked_again_without_it(monkeypatch) -> None:
    from openprogram.models.gateway import stream
    from openprogram.models.providers.types import Context, SimpleStreamOptions
    seen = []

    async def fake_open(cls, model, context, options, harness, vault=None):
        seen.append(options.temperature)
        if options.temperature is not None:
            raise GatewayError(400, "invalid_request", "`temperature` is deprecated for this model.")
        return "opened"
    monkeypatch.setattr(stream.UpstreamCall, "_open", classmethod(fake_open))
    model = Model(id="claude-next", name="c", api="anthropic-messages", provider="anthropic", base_url="")
    out = _run(stream.UpstreamCall.open(model, Context(messages=[]), SimpleStreamOptions(temperature=0.5),
                                        harness="openai-chat"))
    assert out == "opened" and seen == [0.5, None]


# Subagent picks

def test_key_allows_tells_why_a_picked_model_cant_serve(models, monkeypatch) -> None:
    from openprogram.models.gateway import key_scope
    from openprogram.models.listing import listing
    models(MODELS)
    monkeypatch.setattr(listing, "list_models_for_provider",
                        lambda provider, cached_only=True: [{"id": "deepseek-reasoner"}] if provider == "deepseek" else [])
    assert key_scope.key_allows({}, "deepseek/deepseek-chat") == ""
    assert key_scope.key_allows({}, "openprogram:openai/gpt-5") == ""
    assert key_scope.key_allows({}, "deepseek/deepseek-reasoner") == key_scope.DISABLED
    assert key_scope.key_allows({}, "nobody/nothing") == key_scope.UNSERVED
    assert key_scope.key_allows({}, "") == key_scope.UNSERVED


# Chat Completions' request fields

def test_chat_sends_back_earlier_reasoning_and_reads_effort_fallbacks(provider) -> None:  # noqa: F811
    from openprogram.models.gateway import chat_completions
    from openprogram.models.providers.types import ThinkingContent
    body = {"model": REF, "reasoning": {"effort": "high"}, "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello", "reasoning_details": [{"type": "reasoning.text", "text": "I think"}]},
        {"role": "assistant", "content": "", "reasoning_content": "only thought"},
        {"role": "user", "content": "go on"}]}
    _, context, options, _, _ = chat_completions.parse_request(body)
    turn = context.messages[1]
    assert isinstance(turn.content[0], ThinkingContent) and turn.content[0].thinking == "I think"
    assert len(context.messages) == 3  # a turn of thinking alone is nothing to send back
    assert options.reasoning == "high"
    assert chat_completions.chat_effort({"thinking": {"type": "enabled", "budget_tokens": 2000}}) == "low"
    assert chat_completions.chat_effort({"reasoning_effort": "low", "reasoning": {"effort": "high"}}) == "low"
    assert chat_completions.chat_effort({"output_config": {"effort": "max"}}) == "max"


def test_chat_response_format_and_web_search(provider, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway import chat_completions, conversion
    schema = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
    body = {"model": REF, "messages": [{"role": "user", "content": "x"}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "t", "schema": schema}}}
    _, context, options, _, _ = chat_completions.parse_request(body)
    # the scripted provider speaks no OpenAI API: the schema is told it
    assert options.response_format is None and "title" in context.system_prompt
    _, context, _, _, _ = chat_completions.parse_request({**body, "response_format": {"type": "json_object"}})
    assert "JSON object" in context.system_prompt
    monkeypatch.setattr(conversion, "searches", lambda model: True)
    _, _, options, _, _ = chat_completions.parse_request({**body, "web_search_options": {}})
    assert options.web_search is True
    _, _, options, _, _ = chat_completions.parse_request({k: v for k, v in body.items() if k != "response_format"})
    assert options.web_search is None


def test_effort_ladder_ssot_supports_ultra_and_persistent_everywhere() -> None:
    from openprogram.models.auth import held_accounts
    from openprogram.models.gateway import conversion as cv, model_information
    from openprogram.models.gateway.agents import opencode_format, zed
    from openprogram.models.gateway.codex import app as codex_app
    from openprogram.models.providers.settings.thinking_spec import EFFORT_RANK
    from openprogram.runtime.harnesses.thinking_effort import _LEVEL_ORDER

    assert "ultra" in EFFORT_RANK and "persistent" in EFFORT_RANK
    assert cv.EFFORT_RANK == EFFORT_RANK
    assert codex_app.EFFORT_RANK == EFFORT_RANK
    assert opencode_format.EFFORT_RANK == EFFORT_RANK
    assert held_accounts.EFFORT_RANK == EFFORT_RANK
    assert [lvl for lvl in sorted(_LEVEL_ORDER, key=_LEVEL_ORDER.__getitem__)] == list(EFFORT_RANK)

    # Codex app catalog keeps persistent without appending out-of-order ultra.
    assert codex_app.levels_of({"id": "custom/model", "thinking_levels": ["low", "high", "persistent"]}) == [
        "low", "high", "persistent",
    ]
    assert codex_app.nearest_effort("persistent", ["low", "high", "max"]) == "max"
    assert codex_app.nearest_effort("max", ["low", "persistent"]) == "persistent"

    # Gateway conversion clamps ultra/persistent to max for effort_word and models lacking them,
    # while preserving them when explicitly offered.
    assert cv.effort_word("persistent") == "max"
    without_p = Model(id="m", name="m", api="openai-completions", provider="p", base_url="", reasoning=True,
                      thinking_levels=["low", "medium", "high", "max"])
    with_p = Model(id="m", name="m", api="openai-responses", provider="openai-codex", base_url="", reasoning=True,
                   thinking_levels=["low", "high", "max", "ultra", "persistent"])
    assert cv.reasoning_level(without_p, "persistent") == "max"
    assert cv.reasoning_level(with_p, "persistent") == "persistent"
    assert cv.reasoning_level(with_p, "ultra") == "ultra"

    # OpenCode, Zed, Cindy, and held_accounts handle persistent cleanly.
    assert opencode_format.thinking_budget("persistent") == 32000
    assert opencode_format.messages_own("persistent", {"thinking": {"type": "enabled", "budget_tokens": 32000}})
    assert zed.effort({"reasoning": True, "thinking_levels": ["low", "persistent"]}) == "high"
    assert model_information.cindy_levels(["low", "high", "max", "ultra", "persistent"]) == ["low", "high", "max"]
    refusal = '{"error":{"param":"reasoning_effort","message":"Unsupported value: \'persistent\' is not supported. Supported values are: \'low\', \'high\'."}}'
    assert held_accounts.effort_refused(refusal, "persistent") == (["low", "high"], True)

