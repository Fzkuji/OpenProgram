"""The rest of the gateway's ports of magpie: stop sequences from every
protocol, ``previous_response_id`` over HTTP, Claude Code clones, prices and
labels in the model list, each agent's own picks, dashed Claude ids, Codex's
Fast tier and its requests in flight, image edits, the vendors' own video
APIs (Grok, Ark, MiniMax), speech and transcription, the gateway's proof of
itself, and the WSL listener.

Providers and vendor calls are stood in for, so nothing leaves the machine.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.testclient import TestClient

from .conftest import MODELS
from .test_gateway_magpie_gaps import Vendor, vendor  # noqa: F401 - the vendor fixture
from .test_gateway_protocols import REF, client, provider  # noqa: F401 - the scripted provider fixtures


def _app() -> TestClient:
    from openprogram.interfaces.server.routes import gateway
    app = FastAPI()
    gateway.register(app)
    return TestClient(app)


# Stop sequences

def test_stop_is_read_from_every_protocol(provider) -> None:  # noqa: F811
    from openprogram.models.gateway import chat_completions, gemini, messages
    from openprogram.models.gateway.conversion import stop_list
    assert stop_list("END") == ["END"] and stop_list(["a", "", 3, "b"]) == ["a", "b"]
    assert stop_list("") is None and stop_list(7) is None and stop_list([]) is None
    _, _, chat, _, _ = chat_completions.parse_request(
        {"model": REF, "messages": [{"role": "user", "content": "hi"}], "stop": "END"})
    assert chat.stop == ["END"]
    _, _, anthropic, _ = messages.parse_request(
        {"model": REF, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}],
         "stop_sequences": ["\n\nHuman:"]})
    assert anthropic.stop == ["\n\nHuman:"]
    _, _, google, _ = gemini.parse_request(
        {"contents": [{"role": "user", "parts": [{"text": "hi"}]}],
         "generationConfig": {"stopSequences": ["X", "Y"]}}, REF, False)
    assert google.stop == ["X", "Y"]


# Effort and Codex's Fast tier

def test_minimal_is_read_as_low_and_fast_as_priority(provider) -> None:  # noqa: F811
    from openprogram.models.gateway import responses
    from openprogram.models.gateway.conversion import effort_word
    assert effort_word("minimal") == "low"
    assert [responses.service_tier(v) for v in ("priority", "fast", "ultrafast", "flex", "default", None)] == \
        ["priority", "priority", "priority", "flex", None, None]
    parsed = responses.parse_request({"model": REF, "input": "hi", "service_tier": "priority"})
    assert parsed.options.service_tier == "priority"


# previous_response_id over HTTP

@pytest.fixture
def kept():
    from openprogram.models.gateway import prev_response
    prev_response.responses.clear()
    yield prev_response
    prev_response.responses.clear()


def test_a_response_named_is_given_its_conversation(client, provider, kept) -> None:  # noqa: F811
    provider.replies += [[("text", "first answer")], [("text", "second answer")], [("text", "x")]]
    first = client.post("/gateway/openai/v1/responses", json={"model": REF, "input": "first question"}).json()
    second = client.post("/gateway/openai/v1/responses", json={
        "model": REF, "input": "second question", "previous_response_id": first["id"], "stream": True})
    assert second.status_code == 200
    asked = provider.calls[1][0].messages
    texts = [json.dumps(m.model_dump(), default=str) for m in asked]
    assert "first question" in texts[0] and "first answer" in texts[1] and "second question" in texts[2]
    completed = [json.loads(line[6:]) for line in second.text.splitlines()
                 if line.startswith("data: ") and "response.completed" in line][0]
    # the streamed turn is kept too, and another key can't read it
    third = client.post("/gateway/openai/v1/responses", json={
        "model": REF, "input": "third", "previous_response_id": completed["response"]["id"]})
    assert third.status_code == 200 and len(provider.calls[2][0].messages) == 5
    other = client.post("/gateway/openai/v1/responses", headers={"authorization": "Bearer someone-else"},
                        json={"model": REF, "input": "x", "previous_response_id": first["id"]})
    error = other.json()["error"]
    assert other.status_code == 400 and error["code"] == "previous_response_not_found"
    assert error["param"] == "previous_response_id"


def test_kept_responses_age_and_fit_in_their_cap(kept) -> None:
    now = [0.0]
    store = kept.Store(cap=150, ttl=10, now=lambda: now[0])
    store.put("k", "r1", [{"a": "x" * 50}])
    store.put("k", "r2", [{"a": "y" * 50}])
    store.put("k", "r3", [{"a": "z" * 50}])
    assert store.get("k", "r1") is None and store.get("k", "r3") is not None  # the oldest dropped
    assert store.get("other", "r3") is None
    now[0] = 11
    assert store.get("k", "r3") is None
    body, keep = kept.take({"input": "hi", "store": False}, "k", store)
    assert keep is None and body == {"input": "hi", "store": False}


# Claude Code clones

class _Asked:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = Headers(headers)
        self.scope: dict[str, Any] = {}
        self.query_params: dict[str, str] = {}


def test_a_claude_code_clone_is_named_by_its_prompt_and_session() -> None:
    from openprogram.models.gateway.attribution import clone_by_prompt, with_clone
    omp = {"system": [{"type": "text", "text": "You are OMP's trusted coding assistant. Be careful."}]}
    assert clone_by_prompt(omp) == "omp" and clone_by_prompt({"system": "You are Claude Code"}) == ""
    first = _Asked({"user-agent": "claude-cli/2.1.0", "x-claude-code-session-id": "s-1"})
    assert with_clone(first, omp) == "omp" and first.scope["state"]["gateway_agent"] == "omp"
    later = _Asked({"user-agent": "claude-cli/2.1.0", "x-claude-code-session-id": "s-1"})
    assert with_clone(later, {"system": "a subagent's own prompt"}) == "omp"
    assert with_clone(_Asked({"user-agent": "curl/8"}), omp) is None


# The model list: prices, labels, each agent's picks, dashed Claude ids

def test_prices_are_written_per_token_and_listed(models) -> None:
    from openprogram.models.gateway import model_information
    assert model_information.per_token(0.3) == "0.0000003"
    assert model_information.per_token(15) == "0.000015" and model_information.per_token(0) == "0"
    assert model_information.per_token(1250) == "0.00125"
    priced = dict(MODELS[0], price={"input": 0.27, "output": 1.1, "cache_read": 0.07, "cache_write": 0})
    models([priced, MODELS[1]])
    listed = {m["id"]: m for m in model_information.models_list()["data"]}
    assert listed["deepseek/deepseek-chat"]["pricing"] == {
        "prompt": "0.00000027", "completion": "0.0000011", "input_cache_read": "0.00000007"}
    assert "pricing" not in listed["openai/gpt-5"]
    assert listed["openai/gpt-5"]["openprogram_label"]


def test_each_list_an_agent_reads_is_its_models_picks(models, monkeypatch) -> None:
    from openprogram.models.gateway import gemini, model_information, ollama, stash
    models(MODELS)
    monkeypatch.setattr(stash, "entry", lambda agent: {"values": {"listed_models": "openai/gpt-5"}}
                        if agent == "picky" else {})
    assert [m["id"] for m in model_information.models_list("picky")["data"]] == ["openai/gpt-5"]
    assert len(model_information.models_list("other")["data"]) == 2
    assert [m["name"] for m in gemini.models_body("picky")["models"]] == ["models/openai/gpt-5"]
    assert [m["name"] for m in ollama.tags("picky")["models"]] == ["openai/gpt-5"]


def test_a_dashed_claude_id_is_its_dotted_model(models) -> None:
    from openprogram.models.gateway.conversion import undashed
    models([{"id": "anthropic/claude-opus-4.5", "provider": "anthropic", "name": "Opus"}])
    assert undashed("anthropic/claude-opus-4-5") == "anthropic/claude-opus-4.5"
    assert undashed("anthropic/claude-opus-4.5") == "" and undashed("openai/gpt-5") == ""


# Routes: the info's proof, OpenCode's ?api=, Claude Code inside an app, agy

def test_the_info_proves_it_is_this_gateway(agent_home) -> None:
    from openprogram.models.gateway import self_proof
    with _app() as test:
        plain = test.get("/gateway/openai/v1").json()
        asked = test.get("/gateway/openai/v1?self=abc123").json()
    assert "self" not in plain and plain["name"] == "openprogram"
    assert self_proof.is_proof("abc123", asked["self"])


def test_opencode_is_listed_the_protocol_it_asks_for(models, monkeypatch) -> None:
    from openprogram.models.gateway.agents import opencode_format
    models(MODELS)
    seen = []
    monkeypatch.setattr(opencode_format, "served_models",
                        lambda rows, two, api="": seen.append((len(rows), two, api)) or [])
    with _app() as test:
        assert test.get("/gateway/openai/v1/models?format=opencode2&api=anthropic").json() == {"models": []}
    assert seen == [(2, True, "anthropic")]


def test_claude_code_inside_an_app_has_its_subagents_moved(client, provider, monkeypatch) -> None:  # noqa: F811
    from openprogram.interfaces.server.routes import gateway
    from openprogram.models.gateway import claude_subagent
    from openprogram.models.gateway.agents import openmausbot
    moved = []
    monkeypatch.setattr(gateway, "_agent", lambda request, protocol: "openmausbot")
    monkeypatch.setattr(openmausbot, "claude_code_inside", lambda headers, agent: agent == "openmausbot")
    monkeypatch.setattr(claude_subagent, "move", lambda body, headers: moved.append(body["model"]) or body)
    provider.replies.append([("text", "ok")])
    reply = client.post("/gateway/anthropic/v1/messages", json={
        "model": REF, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    assert reply.status_code == 200 and moved == [REF]


def test_agy_subagent_moves_with_the_requests_headers(client, provider, monkeypatch) -> None:  # noqa: F811
    from openprogram.interfaces.server.routes import gateway
    from openprogram.models.gateway import agy_subagent
    seen = []
    monkeypatch.setattr(gateway, "_agent", lambda request, protocol: "agy")
    monkeypatch.setattr(agy_subagent, "move", lambda name, headers=None: seen.append(headers.get("x-k")) or name)
    provider.replies.append([("text", "ok")])
    reply = client.post(f"/gateway/gemini/v1beta/models/{REF}:generateContent", headers={"x-k": "v"},
                        json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]})
    assert reply.status_code == 200 and seen == ["v"]


# Codex's requests in flight

@pytest.fixture
def noted(monkeypatch):
    from openprogram.interfaces.server.routes import gateway
    from openprogram.models.gateway.codex import app as codex_app
    log: list[str] = []

    def note(agent: str = "codex"):
        log.append("begin " + agent)
        return lambda: log.append("end " + agent)
    monkeypatch.setattr(codex_app, "note_request", note)
    monkeypatch.setattr(gateway, "_agent", lambda request, protocol: "codex")
    return log


def test_each_codex_request_ends_when_its_reply_does(client, provider, noted, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway import compact
    provider.replies += [[("text", "a")], [("text", "b")]]
    client.post("/gateway/openai/v1/responses", json={"model": REF, "input": "hi"})
    client.post("/gateway/openai/v1/responses", json={"model": REF, "input": "hi", "stream": True})

    async def compacted(body, harness):
        return 200, {"output": []}
    monkeypatch.setattr(compact, "compact", compacted)
    client.post("/gateway/openai/v1/responses/compact", json={"model": REF, "input": "hi"})
    assert noted == ["begin codex", "end codex"] * 3


def test_each_websocket_turn_is_a_codex_request(noted, monkeypatch) -> None:
    from openprogram.models.gateway.responses_ws import ResponsesSocket

    async def reply(self, body):
        noted.append("reply")
    monkeypatch.setattr(ResponsesSocket, "_reply", reply)

    async def send(_):
        return None
    asyncio.run(ResponsesSocket(send, "codex").turn({"model": REF, "input": "hi"}))
    assert noted == ["begin codex", "reply", "end codex"]


# Image edits, speech and transcription

def test_an_edit_goes_as_a_form_with_its_images_and_mask(vendor) -> None:  # noqa: F811
    vendor.replies.append((200, {"data": [{"b64_json": "QQ=="}]}))
    with _app() as test:
        reply = test.post("/gateway/openai/v1/images/edits",
                          data={"model": "openai/gpt-image-1", "prompt": "add a hat", "n": "1"},
                          files=[("image[]", ("a.png", b"PNG1", "image/png")),
                                 ("image[]", ("b.png", b"PNG2", "image/png")),
                                 ("mask", ("m.png", b"MASK", "image/png"))])
    assert reply.status_code == 200 and reply.json()["data"][0]["b64_json"] == "QQ=="
    sent = vendor.calls[0]
    assert sent["url"] == "https://api.openai.com/v1/images/edits"
    assert sent["data"]["model"] == "gpt-image-1" and sent["data"]["prompt"] == "add a hat"
    assert [(name, f[1]) for name, f in sent["files"]] == [("image[]", b"PNG1"), ("image[]", b"PNG2"),
                                                           ("mask", b"MASK")]


def test_speech_and_transcription_go_to_the_providers_own(vendor, monkeypatch) -> None:  # noqa: F811
    from . import test_gateway_magpie_gaps as gaps
    monkeypatch.setitem(gaps.ROWS, "openai", gaps.ROWS["openai"] + [{"id": "gpt-4o-mini-tts"}])
    vendor.replies += [(200, b"MP3"), (200, {"text": "hello", "usage": {"input_tokens": 4, "output_tokens": 1}})]
    with _app() as test:
        spoken = test.post("/gateway/openai/v1/audio/speech",
                           json={"model": "openai/gpt-4o-mini-tts", "input": "hello", "voice": "alloy"})
        heard = test.post("/gateway/openai/v1/audio/transcriptions", data={"model": "openai/whisper-1"},
                          files={"file": ("a.wav", b"WAV", "audio/wav")})
        no_form = test.post("/gateway/openai/v1/audio/translations", json={"model": "openai/whisper-1"})
    assert spoken.content == b"MP3"
    assert vendor.calls[0]["url"] == "https://api.openai.com/v1/audio/speech"
    assert vendor.calls[0]["json"] == {"model": "gpt-4o-mini-tts", "input": "hello", "voice": "alloy"}
    assert heard.json()["text"] == "hello"
    assert vendor.calls[1]["url"] == "https://api.openai.com/v1/audio/transcriptions"
    assert vendor.calls[1]["data"] == {"model": "whisper-1"}
    assert vendor.calls[1]["files"] == [("file", ("a.wav", b"WAV", "audio/wav"))]
    assert vendor.recorded[-1][1] == "whisper-1" and vendor.recorded[-1][4:] == (4, 1)
    assert no_form.status_code == 400


# The vendors' own video APIs

VIDEO_ROWS = {"xai": [{"id": "grok-imagine-video"}], "ark": [{"id": "doubao-seedance-1-0-pro-250528"}],
              "minimax": []}
VIDEO_BASES = {"xai": "https://api.x.ai/v1", "ark": "https://ark.cn-beijing.volces.com/api/v3",
               "minimax": "https://api.minimax.io/anthropic"}
VIDEO_APIS = {"xai": "openai-completions", "ark": "openai-completions", "minimax": "anthropic-messages"}


@pytest.fixture
def filming(monkeypatch, models) -> Vendor:
    from openprogram.models.gateway import media
    fake = Vendor()
    monkeypatch.setattr(media, "_providers", lambda: list(VIDEO_ROWS))
    monkeypatch.setattr(media, "_provider_rows", lambda p: [dict(r) for r in VIDEO_ROWS.get(p, [])])
    monkeypatch.setattr(media, "_provider_label", lambda p: p.title())
    monkeypatch.setattr(media, "_api", lambda p: VIDEO_APIS[p])
    monkeypatch.setattr(media, "native_base", lambda p: VIDEO_BASES[p])
    monkeypatch.setattr(media, "_key", lambda p: "key-" + p)
    monkeypatch.setattr(media, "_send", fake.send)
    monkeypatch.setattr(media, "_record", lambda *a: fake.recorded.append(a))
    models(MODELS)
    return fake


def test_grok_makes_a_video_on_its_own_api(filming) -> None:
    filming.replies += [(200, {"request_id": "r.1"}),
                        (200, {"status": "done", "model": "grok-imagine-video",
                               "video": {"url": "https://vidgen.x.ai/a.mp4", "duration": 6}}),
                        (200, {"status": "done", "video": {"url": "https://vidgen.x.ai/a.mp4"}}),
                        (200, b"MP4")]
    with _app() as test:
        made = test.post("/gateway/openai/v1/videos", json={
            "model": "xai/grok-imagine-video", "prompt": "waves", "seconds": "6", "size": "1920x1080"}).json()
        got = test.get(f"/gateway/openai/v1/videos/{made['id']}").json()
        content = test.get(f"/gateway/openai/v1/videos/{made['id']}/content")
    assert filming.calls[0]["url"] == "https://api.x.ai/v1/videos/generations"
    assert filming.calls[0]["json"] == {"model": "grok-imagine-video", "prompt": "waves", "duration": 6,
                                        "aspect_ratio": "16:9", "resolution": "720p"}
    assert filming.calls[0]["headers"] == {"Authorization": "Bearer key-xai"}
    assert made["status"] == "queued" and made["model"] == "xai/grok-imagine-video"
    assert filming.calls[1]["url"] == "https://api.x.ai/v1/videos/r.1"
    assert got["status"] == "completed" and got["seconds"] == "6" and got["progress"] == 100
    assert filming.calls[3]["url"] == "https://vidgen.x.ai/a.mp4" and content.content == b"MP4"


def test_ark_makes_a_video_as_a_content_task(filming) -> None:
    filming.replies += [(200, {"id": "cgt-1"}),
                        (200, {"id": "cgt-1", "model": "doubao-seedance-1-0-pro-250528", "status": "succeeded",
                               "content": {"video_url": "https://ark.example/v.mp4"}, "seed": 42})]
    with _app() as test:
        made = test.post("/gateway/openai/v1/videos", json={
            "model": "ark/doubao-seedance-1-0-pro-250528", "prompt": "a cat", "seconds": 5, "size": "1280x720",
            "input_reference": "data:image/png;base64,UE5H", "generate_audio": True}).json()
        got = test.get(f"/gateway/openai/v1/videos/{made['id']}").json()
    sent = filming.calls[0]
    assert sent["url"] == "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks"
    assert sent["json"]["content"] == [{"type": "text", "text": "a cat"},
                                       {"type": "image_url", "image_url": {"url": "data:image/png;base64,UE5H"},
                                        "role": "first_frame"}]
    assert (sent["json"]["duration"], sent["json"]["ratio"], sent["json"]["resolution"]) == (5, "16:9", "720p")
    assert sent["json"]["generate_audio"] is True
    assert got["status"] == "completed" and got["seed"] == 42


def test_minimax_makes_a_video_and_says_why_it_refused(filming) -> None:
    from openprogram.models.gateway import media
    assert [m["id"] for m in media.media_models("video") if m["provider"] == "minimax"][0] == "minimax/MiniMax-H3"
    filming.replies += [(200, {"task_id": "t1", "base_resp": {"status_code": 0, "status_msg": "success"}}),
                        (200, {"task": {"status": "failed", "model": "MiniMax-H3",
                                        "error": {"code": "1026", "message": "sensitive"}}}),
                        (200, {"base_resp": {"status_code": 1008, "status_msg": "insufficient balance"}})]
    with _app() as test:
        made = test.post("/gateway/openai/v1/videos", json={"model": "minimax/MiniMax-H3", "prompt": "rain",
                                                             "seconds": "2", "size": "1280x720"}).json()
        got = test.get(f"/gateway/openai/v1/videos/{made['id']}").json()
        broke = test.post("/gateway/openai/v1/videos", json={"model": "minimax/MiniMax-H3", "prompt": "rain"})
    assert filming.calls[0]["url"] == "https://api.minimax.io/v2/video_generation"
    assert filming.calls[0]["json"]["duration"] == 4 and filming.calls[0]["json"]["resolution"] == "768P"
    assert filming.calls[1]["url"] == "https://api.minimax.io/v2/query/video_generation/t1"
    assert got["status"] == "failed" and "sensitive content" in got["error"]["message"]
    assert broke.status_code == 502 and "out of balance" in broke.json()["error"]["message"]


# reach.py's probe: the info with this gateway's proof

def test_reach_takes_only_this_gateways_proof(agent_home, monkeypatch) -> None:
    from openprogram.models.gateway import self_proof
    from openprogram.models.gateway.agents import local_api, reach
    sent = []

    def answer(proved: bool):
        def request(method, url, body=None, *, headers=None, unix="", timeout=0):
            sent.append(headers)
            nonce = parse_qs(urlparse(url).query)["self"][0]
            return self_proof.answer({"name": "openprogram"}, nonce if proved else None)
        return request
    monkeypatch.setattr(local_api, "request", answer(True))
    assert reach._probe("http://127.0.0.1:9000/op", "/gateway/openai/v1", "key-1")
    monkeypatch.setattr(local_api, "request", answer(False))
    assert not reach._probe("http://127.0.0.1:9000/op", "/gateway/openai/v1", "key-1")
    assert sent[0] == {"Authorization": "Bearer key-1"}


# WSL under NAT

IPCONFIG = """
Windows IP Configuration


Ethernet adapter Ethernet:

   IPv4 Address. . . . . . . . . . . : 192.168.1.20
   Subnet Mask . . . . . . . . . . . : 255.255.255.0

Ethernet adapter vEthernet (WSL (Hyper-V firewall)):

   Connection-specific DNS Suffix  . :
   Link-local IPv6 Address . . . . . : fe80::1%45
   IPv4-Adresse  . . . . . . . . . . : 172.17.32.1(Bevorzugt)
   Subnetzmaske  . . . . . . . . . . : 255.255.240.0
   Default Gateway . . . . . . . . . :
"""


def test_wsl_networks_are_read_from_ipconfig_in_any_language() -> None:
    from openprogram.interfaces.server import wsl_listener
    assert wsl_listener.parse_ipconfig(IPCONFIG) == [ipaddress.IPv4Interface("172.17.32.1/20")]
    nets = wsl_listener.parse_ipconfig(IPCONFIG)
    assert wsl_listener.peer_allowed("172.17.38.240", "172.17.32.1", nets)
    assert wsl_listener.peer_allowed("172.17.32.1", "172.17.32.1", nets)
    assert not wsl_listener.peer_allowed("192.168.1.30", "172.17.32.1", nets)


def test_a_wsl_address_serves_the_gateway_to_wsl_alone() -> None:
    from openprogram.interfaces.server import wsl_listener
    nets = [ipaddress.IPv4Interface("172.17.32.1/20")]
    reached = []

    async def app(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})
    gate = wsl_listener.Gate(app, "172.17.32.1", lambda: nets)

    def status(path: str, peer: str) -> int:
        said = []

        async def send(message):
            said.append(message)
        asyncio.run(gate({"type": "http", "path": path, "client": (peer, 5000)}, None, send))
        return said[0]["status"]
    assert status("/gateway/openai/v1/models", "172.17.38.240") == 200
    assert status("/api/sessions", "172.17.38.240") == 403
    assert status("/gateway/openai/v1/models", "192.168.1.30") == 403
    assert reached == ["/gateway/openai/v1/models"]


def test_the_worker_listens_while_wsl_has_a_network(monkeypatch) -> None:
    from openprogram.interfaces.server import wsl_listener

    class Server:
        def __init__(self):
            self.started, self.should_exit = False, False

        async def serve(self):
            self.started = True
            while not self.should_exit:
                await asyncio.sleep(0.01)

    class Auth:
        port = 18100

        def __init__(self):
            self.origins: set[str] = set()

        def allow_origins(self, added=(), removed=()):
            self.origins = (self.origins | set(added)) - set(removed)

    nets = [[ipaddress.IPv4Interface("172.17.32.1/20")]]
    monkeypatch.setattr(wsl_listener, "on", lambda: True)
    monkeypatch.setattr(wsl_listener, "nets", lambda: nets[0])
    monkeypatch.setattr(wsl_listener, "make_server", lambda app, address, port: Server())
    auth = Auth()

    async def run():
        assert await wsl_listener.apply(auth, object()) == ["172.17.32.1"]
        assert auth.origins == {"http://172.17.32.1:18100"}
        nets[0] = []
        assert await wsl_listener.apply(auth, object()) == []
        assert auth.origins == set()
        await wsl_listener.stop(auth)
    asyncio.run(run())


def test_an_edit_that_isnt_a_json_object_is_refused(vendor) -> None:  # noqa: F811
    with _app() as test:
        reply = test.post("/gateway/openai/v1/images/edits", content=b"[1]",
                          headers={"content-type": "application/json"})
    assert reply.status_code == 400 and vendor.calls == []
