"""``/v1/decisions``, ``/v1/realtime`` and the native route, after yetone/magpie's
tests of them (``internal/gateway/decisions_test.go``,
``decisions_systemone_test.go``, ``realtime_test.go``, ``native_any_test.go``,
``ark_native_test.go``; MIT License, Copyright (c) yetone).

Providers, vendor calls and the vendor's WebSocket are stood in for, so nothing
leaves the machine.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

import httpx
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from .conftest import MODELS

BASES = {"openai": "https://api.openai.com/v1", "azure": "https://res.openai.azure.com/openai/v1",
         "relay": "https://relay.example/v1", "qwen": "https://maas.qianwenaiapi.com/compatible-mode/v1",
         "plan": "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
         "vendor": "https://api.vendor.example/v1", "claudeish": "https://api.claudeish.example/anthropic",
         "keyless": "https://keyless.example/v1", "ark": "https://ark.cn-beijing.volces.com/api/v3",
         "office": "http://192.168.1.20:18100/gateway/openai/v1"}
APIS = {"azure": "azure-openai-responses", "claudeish": "anthropic-messages", "openai": "openai-responses"}
KEYS = {"openai": "sk-openai", "azure": "azure-key", "relay": "sk-relay", "qwen": "sk-qwen", "plan": "sk-sp-plan",
        "vendor": "vk", "claudeish": "ak", "ark": "ark-key", "office": "remote-key"}
ROWS = {"relay": [{"id": "gpt-6-luna"}], "azure": [{"id": "luna-deploy"}], "vendor": [{"id": "m"}, {"id": "off-m"}],
        "office": [{"id": "openai/gpt-6-luna"}]}


class Vendor:
    """The vendor calls ``media._send`` makes: each answered from ``replies``."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.replies: list[tuple[int, Any]] = []

    async def send(self, method, url, *, headers, json_body=None, data=None, files=None, params=None, timeout=0):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json_body})
        status, body = self.replies.pop(0)
        return status, json.dumps(body).encode(), "application/json"


@pytest.fixture
def vendor(monkeypatch, models):
    from openprogram.models.gateway import key_scope, media, native, remote_openprogram, systemone
    fake = Vendor()
    fake.recorded = []
    from openprogram.models.gateway.conversion import GatewayError

    def key(p):
        if p in KEYS:
            return KEYS[p]
        raise GatewayError(400, "invalid_request", f"OpenProgram holds no API key for {p}")
    monkeypatch.setattr(media, "_providers", lambda: list(BASES))
    monkeypatch.setattr(media, "_provider_rows", lambda p: [dict(r) for r in ROWS.get(p, [])])
    monkeypatch.setattr(media, "_provider_label", lambda p: p.title())
    monkeypatch.setattr(media, "_api", lambda p: APIS.get(p, "openai-completions"))
    monkeypatch.setattr(media, "native_base", lambda p: BASES[p])
    monkeypatch.setattr(media, "_key", key)
    monkeypatch.setattr(media, "_send", fake.send)
    monkeypatch.setattr(media, "_record", lambda *a: fake.recorded.append((a, {})))
    monkeypatch.setattr(remote_openprogram, "is_remote_id", lambda p: p == "office")
    monkeypatch.setattr(remote_openprogram, "remotes", lambda: {"office": {"base_url": "http://192.168.1.20:18100"}})
    monkeypatch.setattr(key_scope, "_listed", lambda ref: ref == "vendor/off-m")
    monkeypatch.setattr(native, "keyed", lambda p: KEYS.get(p, "") if p != "office" else "")
    monkeypatch.setattr(native, "record", lambda *a, **k: fake.recorded.append((a, k)))
    monkeypatch.setattr(systemone, "_fetch", lambda url, key: None)
    systemone.forget_lists()
    models(MODELS + [{"id": "vendor/m", "provider": "vendor", "name": "M"}])
    yield fake
    systemone.forget_lists()


def _app() -> TestClient:
    from openprogram.interfaces.server.routes import gateway
    app = FastAPI()
    gateway.register(app)
    return TestClient(app)


# /v1/decisions

DECISION = {"model": "", "input": [{"role": "user", "content": [
    {"type": "input_text", "text": "Is this a cat?"},
    {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="}]}],
    "questions": [{"type": "predicate", "name": "cat", "instructions": "A cat?"},
                  {"type": "score", "name": "cute", "levels": [{"label": "no"}, {"label": "yes"}]}]}
DECISION_ANSWER = {"model": "gpt-6-luna", "answers": [{"type": "predicate", "name": "cat", "probability": 0.9}],
                   "usage": {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 1000,
                                                                            "cache_write_tokens": 50}}}


@pytest.mark.parametrize("asked,url,sent,auth", [
    ("openai/gpt-6-luna", "https://api.openai.com/v1/decisions", "gpt-6-luna", ("Authorization", "Bearer sk-openai")),
    # a relay lists the same id, but only OpenAI can serve the API
    ("gpt-6-luna", "https://api.openai.com/v1/decisions", "gpt-6-luna", ("Authorization", "Bearer sk-openai")),
    ("azure/luna-deploy", "https://res.openai.azure.com/openai/v1/decisions", "luna-deploy", ("api-key", "azure-key")),
    # another OpenProgram routes it on, at its gateway
    ("office/openai/gpt-6-luna", "http://192.168.1.20:18100/gateway/openai/v1/decisions", "openai/gpt-6-luna",
     ("Authorization", "Bearer remote-key")),
])
def test_decisions_reach_openai_azure_and_another_openprogram(vendor, asked, url, sent, auth) -> None:
    vendor.replies.append((200, DECISION_ANSWER))
    reply = _app().post("/gateway/openai/v1/decisions", json={**DECISION, "model": asked})
    assert reply.status_code == 200 and reply.json() == DECISION_ANSWER
    call = vendor.calls[-1]
    assert call["url"] == url and call["json"]["model"] == sent
    assert call["headers"][auth[0]] == auth[1]
    assert call["json"]["input"] == DECISION["input"] and len(call["json"]["questions"]) == 2
    (provider, model_id, _harness, counted), _ = vendor.recorded[-1]
    # input_tokens has the cached and cache-written tokens in it, told apart
    assert (counted.input, counted.cache_read, counted.cache_write, counted.output) == (150, 1000, 50, 0)


def test_decisions_refused_where_not_served(vendor) -> None:
    reply = _app().post("/gateway/openai/v1/decisions", json={**DECISION, "model": "relay/gpt-6-luna"})
    assert reply.status_code == 400
    assert "relay can't serve OpenAI's Decisions API" in reply.json()["error"]["message"]
    assert "Azure OpenAI" in reply.json()["error"]["message"]
    reply = _app().post("/gateway/openai/v1/decisions", json={"input": "hi", "questions": []})
    assert reply.status_code == 400 and "name the model" in reply.json()["error"]["message"]
    assert _app().post("/gateway/openai/v1/decisions", content=b"[1]").status_code == 400
    assert vendor.calls == []


def test_can_decide() -> None:
    from openprogram.models.gateway import decisions, media, remote_openprogram
    cases = {"openai": ("https://api.openai.com/v1", "openai-completions", "sk", False, True),
             "az": ("https://res.openai.azure.com/openai/v1", "azure-openai-responses", "k", False, True),
             "az2": ("https://res.openai.azure.com/openai/v1", "openai-completions", "k", False, True),
             "office": ("http://192.168.1.20:3425/gateway/openai/v1", "openai-completions", "k", True, True),
             "codex": ("https://api.openai.com/v1", "openai-codex", "sk", False, False),
             "relay": ("https://relay.example/v1", "openai-completions", "k", False, False),
             "nokey": ("https://api.openai.com/v1", "openai-completions", "", False, False)}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(media, "native_base", lambda p: cases[p][0])
        mp.setattr(media, "_api", lambda p: cases[p][1])
        mp.setattr(decisions, "_key", lambda p: cases[p][2])
        mp.setattr(remote_openprogram, "is_remote_id", lambda p: cases[p][3])
        assert {p: decisions.can_decide(p) for p in cases} == {p: c[4] for p, c in cases.items()}


SYSTEM_ONE_REPLY = {"model": "decision-model-preview", "answers": {
    "damaged": {"type": "noul", "noul": 0.91},
    "condition": {"type": "choice", "choice": "used", "probabilities": {"new": 0.12, "used": 0.88},
                  "confidence": 0.76},
    "severity": {"type": "score", "score": 2.05, "probabilities": {"0": 0.01, "1": 0.09, "2": 0.73, "3": 0.17},
                 "confidence": 0.43}}, "usage": {"input_tokens": 452, "output_tokens": 0}}
PARCEL = {"model": "qwen/decision-model-preview", "input": "The parcel arrived torn open, one corner crushed.",
          "questions": [
              {"type": "predicate", "name": "damaged", "instructions": "Was the parcel damaged?"},
              {"type": "choice", "name": "condition", "instructions": "Its condition",
               "choices": [{"value": "new"}, {"value": "used", "description": "opened or worn"}]},
              {"type": "score", "name": "severity", "instructions": "How bad is the damage?",
               "levels": [{"label": "none"}, {"label": "minor"}, {"label": "major", "description": "the item is hurt"},
                          {"label": "total"}]}],
          "prompt_cache_key": "parcels", "safety_identifier": "u-1"}


def test_decisions_ask_system_one(vendor) -> None:
    vendor.replies.append((200, SYSTEM_ONE_REPLY))
    reply = _app().post("/gateway/openai/v1/decisions", json=PARCEL)
    assert reply.status_code == 200, reply.text
    call = vendor.calls[0]
    assert call["url"] == "https://maas.qianwenaiapi.com/compatible-mode/v1/systemone"
    sent = call["json"]
    assert sent["model"] == "decision-model-preview"
    assert sent["state"] == PARCEL["input"]
    assert sent["questions"] == {
        "damaged": {"type": "noul", "instructions": "Was the parcel damaged?"},
        "condition": {"type": "choice", "instructions": "Its condition",
                      "criteria": {"new": None, "used": "opened or worn"}},
        "severity": {"type": "score", "instructions": "How bad is the damage?",
                     "criteria": ["none", "minor", "major: the item is hurt", "total"]}}
    assert "prompt_cache_key" not in sent and "safety_identifier" not in sent
    out = reply.json()
    assert out["answers"] == [
        {"type": "predicate", "name": "damaged", "probability": 0.91},
        {"type": "choice", "name": "condition", "choice": "used", "confidence": 0.76,
         "probabilities": [{"value": "new", "probability": 0.12}, {"value": "used", "probability": 0.88}]},
        {"type": "score", "name": "severity", "score": 2.05, "confidence": 0.43,
         "probabilities": [{"label": "none", "value": 0, "probability": 0.01},
                           {"label": "minor", "value": 1, "probability": 0.09},
                           {"label": "major", "value": 2, "probability": 0.73},
                           {"label": "total", "value": 3, "probability": 0.17}]}]
    assert out["usage"]["input_tokens"] == 452 and out["usage"]["total_tokens"] == 452


def test_decisions_messages_as_system_one_state(vendor) -> None:
    vendor.replies.append((200, {"model": "decision-model-preview", "answers": {"question_1": {
        "type": "choice", "choice": "true", "probabilities": {"true": 0.7, "false": 0.3}, "confidence": 0.4}},
        "usage": {"input_tokens": 40, "output_tokens": 2}}))
    reply = _app().post("/gateway/openai/v1/decisions", json={"model": "qwen/decision-model-preview", "input": [
        {"role": "developer", "content": "Judge the support thread."},
        {"role": "user", "content": [{"type": "input_text", "text": "Order 7 is late."},
                                     {"type": "input_json", "data": {"order": 7, "days": 3}}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking."},
                                                             {"type": "refusal", "refusal": "I can't refund."}]}],
        "questions": [{"type": "choice", "instructions": "Is the user upset?",
                       "choices": [{"value": True}, {"value": False}]}]})
    assert reply.status_code == 200, reply.text
    assert vendor.calls[0]["json"]["state"] == {"messages": [
        {"role": "developer", "content": "Judge the support thread."},
        {"role": "user", "content": 'Order 7 is late.\n{"order":7,"days":3}'},
        {"role": "assistant", "content": "Checking.", "refusal": "I can't refund."}]}
    assert reply.json()["answers"] == [{"type": "choice", "name": None, "choice": True, "confidence": 0.4,
                                        "probabilities": [{"value": True, "probability": 0.7},
                                                          {"value": False, "probability": 0.3}]}]
    assert reply.json()["usage"]["output_tokens"] == 2


@pytest.mark.parametrize("body,says", [
    ({**DECISION, "model": "qwen/decision-model-preview"},
     "input[0].content[1] is an image (input_image), which qwen/decision-model-preview can't take"),
    ({"model": "qwen/decision-model-preview", "input": [{"role": "user", "content": "look"},
                                                        {"type": "function_call", "call_id": "c1"}],
      "questions": [{"type": "predicate", "name": "d"}]}, "input[1] is a function_call"),
    ({"model": "qwen/decision-model-preview", "input": "x", "questions": [
        {"type": "predicate", "instructions": [{"type": "input_image", "image_url": "data:image/png;base64,AA=="}]}]},
     "questions[0].instructions[0] is an image"),
    ({"model": "qwen/decision-model-preview", "input": "x", "reasoning": {"effort": "low"},
      "questions": [{"type": "predicate", "name": "d"}]}, '"reasoning" has no counterpart in System One'),
])
def test_decisions_untranslatable_refused(vendor, body, says) -> None:
    reply = _app().post("/gateway/openai/v1/decisions", json=body)
    assert reply.status_code == 400 and says in reply.json()["error"]["message"]
    assert vendor.calls == []


# /v1/realtime

class FakeVendorSocket:
    """A vendor's realtime session: a text frame echoed as ``{"got": …}``, a
    binary one as it is, ``response.create`` answered with an audio delta and
    ``response.done``, ``close.me`` closing it 1000 ``bye``."""

    def __init__(self, subprotocol: Optional[str] = None) -> None:
        self.subprotocol = subprotocol
        self.out: asyncio.Queue = asyncio.Queue()
        self.closed: Optional[tuple[int, str]] = None

    async def send(self, data):
        from openprogram.models.gateway.realtime import Closed
        if self.closed:
            raise Closed(*self.closed)
        if isinstance(data, bytes):
            await self.out.put(data)
            return
        kind = json.loads(data).get("type")
        if kind == "response.create":
            await self.out.put(json.dumps({"type": "response.audio.delta", "delta": "QUJD"}))
            await self.out.put(json.dumps({"type": "response.done", "response": {"status": "completed", "usage": {
                "input_tokens": 100, "output_tokens": 20, "input_token_details": {"cached_tokens": 40}}}}))
        elif kind == "close.me":
            await self.out.put((1000, "bye"))
        else:
            await self.out.put(json.dumps({"got": data}))

    async def recv(self):
        from openprogram.models.gateway.realtime import Closed
        item = await self.out.get()
        if isinstance(item, tuple):
            self.closed = item
            raise Closed(*item)
        return item

    async def close(self, code, reason):
        if self.closed is None:
            self.closed = (code, reason)


@pytest.fixture
def realtime_vendor(vendor, monkeypatch):
    from openprogram.models.gateway import realtime
    opened: list[dict[str, Any]] = []
    sockets: list[FakeVendorSocket] = []

    async def dial(url, headers, offered):
        opened.append({"url": url, "headers": headers, "offered": offered})
        sock = FakeVendorSocket("realtime" if "realtime" in offered else None)
        sockets.append(sock)
        return sock
    monkeypatch.setattr(realtime, "dial", dial)
    return opened, sockets


def test_realtime_token_plan_session(vendor, realtime_vendor) -> None:
    opened, sockets = realtime_vendor
    client = _app()
    with client.websocket_connect("/gateway/openai/v1/realtime?model=plan/qwen-audio-3.0-realtime-plus") as ws:
        assert opened[0]["url"] == ("wss://token-plan.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime"
                                    "?model=qwen-audio-3.0-realtime-plus")
        assert opened[0]["headers"]["Authorization"] == "Bearer sk-sp-plan"
        update = '{"type":"session.update","session":{"voice":"Cherry"}}'
        ws.send_text(update)
        assert json.loads(ws.receive_text()) == {"got": update}
        ws.send_bytes(b"\x00\x01pcm")
        assert ws.receive_bytes() == b"\x00\x01pcm"
        ws.send_text('{"type":"response.create"}')
        assert json.loads(ws.receive_text())["type"] == "response.audio.delta"
        assert json.loads(ws.receive_text())["type"] == "response.done"
        ws.send_text('{"type":"close.me"}')
        with pytest.raises(WebSocketDisconnect) as ended:
            ws.receive_text()
        assert ended.value.code == 1000 and ended.value.reason == "bye"
    (provider, model_id, _harness, counted), _ = vendor.recorded[-1]
    assert (provider, model_id) == ("plan", "qwen-audio-3.0-realtime-plus")
    assert (counted.input, counted.cache_read, counted.output) == (60, 40, 20)


def test_realtime_openai_style_and_client_close(vendor, realtime_vendor) -> None:
    opened, sockets = realtime_vendor
    client = _app()
    with client.websocket_connect("/gateway/openai/v1/realtime?model=openai/gpt-realtime",
                                  headers={"OpenAI-Beta": "realtime=v1"},
                                  subprotocols=["realtime", "openai-insecure-api-key.sk-leak"]) as ws:
        assert ws.accepted_subprotocol == "realtime"
        got = opened[0]
        assert got["url"] == "wss://api.openai.com/v1/realtime?model=gpt-realtime"
        assert got["headers"]["OpenAI-Beta"] == "realtime=v1" and got["offered"] == ["realtime"]
        ws.close(1000)
    # a bare id no enabled model has goes to the one DashScope provider... here two, so it is named
    with pytest.raises(Exception):
        with client.websocket_connect("/gateway/openai/v1/realtime?model=qwen3-livetranslate-flash-realtime"):
            pass


def test_realtime_bare_id_goes_to_the_one_dashscope_provider(vendor, realtime_vendor, monkeypatch) -> None:
    from openprogram.models.gateway import media
    opened, _ = realtime_vendor
    monkeypatch.setattr(media, "_providers", lambda: ["openai", "plan"])
    with _app().websocket_connect("/gateway/openai/v1/realtime?model=qwen3-livetranslate-flash-realtime") as ws:
        ws.close(1000)
    assert opened[0]["url"].endswith("/api-ws/v1/realtime?model=qwen3-livetranslate-flash-realtime")


def test_realtime_guards(vendor, realtime_vendor) -> None:
    from starlette.testclient import WebSocketDenialResponse
    opened, _ = realtime_vendor
    client = _app()
    plain = client.get("/gateway/openai/v1/realtime?model=plan/x")
    assert plain.status_code == 426 and "WebSocket" in plain.json()["error"]["message"]
    assert plain.headers["upgrade"] == "websocket"

    def refused(path: str, headers: Optional[dict[str, str]] = None) -> int:
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect(path, headers=headers or {}):
                pass
        return denied.value.status_code
    plan = "/gateway/openai/v1/realtime?model=plan/qwen-audio-3.0-realtime-plus"
    assert refused("/gateway/openai/v1/realtime") == 400
    assert refused("/gateway/openai/v1/realtime?model=nope/x") == 404
    assert refused("/gateway/openai/v1/realtime?model=vendor/off-m") == 403
    for origin in ("https://evil.example", "null", "http://evil.localhost:3425"):
        assert refused(plan, {"origin": origin}) == 403
    assert opened == []
    # a page at OpenProgram's own address may
    with client.websocket_connect(plan, headers={"origin": "http://testserver"}) as ws:
        ws.close(1000)


def test_realtime_vendor_refusal_is_its_status(vendor, monkeypatch) -> None:
    from starlette.testclient import WebSocketDenialResponse

    from openprogram.models.gateway import realtime

    async def dial(url, headers, offered):
        raise realtime.Refused(401, "token-plan.example: 401: bad key")
    monkeypatch.setattr(realtime, "dial", dial)
    with pytest.raises(WebSocketDenialResponse) as denied:
        with _app().websocket_connect("/gateway/openai/v1/realtime?model=plan/qwen-audio-3.0-realtime-plus"):
            pass
    assert denied.value.status_code == 401 and "bad key" in denied.value.text


def test_realtime_vendor_dropping_closes_the_client_1011(vendor, realtime_vendor) -> None:
    _, sockets = realtime_vendor
    with _app().websocket_connect("/gateway/openai/v1/realtime?model=openai/gpt-realtime") as ws:
        sockets[0].out.put_nowait((None, ""))
        with pytest.raises(WebSocketDisconnect) as ended:
            ws.receive_text()
    assert ended.value.code == 1011 and "ended the session" in ended.value.reason


KEY = "ghp_" + "q7Wm2Zx9Lr4Tn8Kd5Vb1" * 2


def test_realtime_text_leaves_with_placeholders_and_audio_as_it_is(vendor, realtime_vendor) -> None:
    client = _app()
    with client.websocket_connect("/gateway/openai/v1/realtime?model=openai/gpt-realtime") as ws:
        audio = '{"type":"input_audio_buffer.append","audio":"QUJD"}'
        ws.send_text(audio)
        assert json.loads(ws.receive_text()) == {"got": audio}
        ws.send_text(json.dumps({"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": "c", "output": f"token={KEY}"}}))
        got = json.loads(ws.receive_text())["got"]
        # The echo is the vendor's own frame, so the client reads the real value in it again;
        # what the vendor read is told by the note that came with it.
        assert "placeholders of the form" in got and KEY in got
        ws.send_text(json.dumps({"type": "conversation.item.create", "item": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": KEY}]}}))
        assert "placeholders of the form" not in json.loads(ws.receive_text())["got"], "it is told once"
        ws.close(1000)


def test_realtime_mask_hides_and_restores() -> None:
    from openprogram.models.gateway.realtime import Mask
    mask = Mask("codex")
    sent = mask.sent(json.dumps({"type": "session.update", "session": {"instructions": f"key {KEY}"}}))
    assert KEY not in sent and "[[SECRET_" in sent
    shown = json.loads(sent)["session"]["instructions"].split()[1]
    pieces = [shown[:7], shown[7:]]
    out = [json.loads(frame) for piece in pieces
           for frame in mask.heard(json.dumps({"type": "response.audio_transcript.delta", "item_id": "i", "delta": piece}))]
    assert "".join(event["delta"] for event in out) == KEY


def test_realtime_pieces() -> None:
    from openprogram.models.gateway import realtime
    assert realtime.trim_reason("x" * 200).endswith("…") and len(realtime.trim_reason("x" * 200).encode()) <= 123
    assert realtime.audio_frame("input_audio_buffer.append") and realtime.audio_frame("response.output_audio.delta")
    assert not realtime.audio_frame("response.done")
    assert realtime.same_origin({"host": "127.0.0.1:18100"})
    assert realtime.same_origin({"host": "127.0.0.1:18100", "origin": "http://127.0.0.1:18100"})
    assert not realtime.same_origin({"host": "127.0.0.1:18100", "origin": "null"})


# The native route

class NativeVendor:
    """A vendor's own API behind ``native._client``: each request kept, a JSON
    echo answered 201 with a header of its own and a cookie, unless
    ``answer`` answers the path."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.answer = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        self.bodies.append(request.content)
        if self.answer is not None:
            got = self.answer(request)
            if got is not None:
                return got
        return httpx.Response(201, headers={"X-Vendor": "yes", "Set-Cookie": "vendor=1"},
                              json={"echo": request.content.decode()})


@pytest.fixture
def native_vendor(vendor, monkeypatch) -> NativeVendor:
    from openprogram.models.gateway import native
    fake = NativeVendor()
    monkeypatch.setattr(native, "_client", lambda url: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    return fake


NATIVE = "/gateway/openai/v1/openprogram/native/"


def test_native_forwards_at_the_host(vendor, native_vendor) -> None:
    client = _app()
    body = '{"model":"m","seed":12345678901234567,"x":[1,2.50,"é<>&"]}'
    methods = ["GET", "POST", "PUT", "PATCH", "DELETE"]
    for method in methods:
        reply = client.request(method, NATIVE + "vendor/v2/files/f-1?y=1&key=gw-secret&z=%2F",
                               content=b"" if method == "GET" else body.encode(),
                               headers={"Authorization": "Bearer caller-secret", "X-Api-Key": "caller-x",
                                        "Cookie": "c=1", "X-Custom": "kept", "Content-Type": "application/json",
                                        "X-Forwarded-For": "10.0.0.9"})
        assert reply.status_code == 201 and reply.headers["x-vendor"] == "yes"
        assert "set-cookie" not in reply.headers
    assert len(native_vendor.seen) == len(methods)
    for method, seen, sent in zip(methods, native_vendor.seen, native_vendor.bodies):
        assert seen.method == method
        assert seen.url.raw_path == b"/v2/files/f-1?y=1&z=%2F"
        assert seen.url.host == "api.vendor.example"
        assert sent == (b"" if method == "GET" else body.encode())
        assert seen.headers["authorization"] == "Bearer vk" and seen.headers["x-custom"] == "kept"
        assert "x-api-key" not in seen.headers and "cookie" not in seen.headers
        assert "x-forwarded-for" not in seen.headers
        assert "caller" not in json.dumps(dict(seen.headers))
    # Anthropic's: its key as x-api-key, and a version
    reply = client.post(NATIVE + "claudeish/v1/messages/count_tokens", json={"model": "c"},
                        headers={"Authorization": "Bearer caller-secret"})
    last = native_vendor.seen[-1]
    assert reply.status_code == 201 and last.url.path == "/v1/messages/count_tokens"
    assert last.headers["x-api-key"] == "ak" and last.headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in last.headers


def test_native_bodies_leave_with_placeholders(vendor, native_vendor) -> None:
    client = _app()
    reply = client.post(NATIVE + "vendor/v1/chat/completions",
                        json={"model": "m", "messages": [{"role": "user", "content": f"use {KEY}"}]})
    sent = native_vendor.bodies[-1].decode()
    assert KEY not in sent and "[[SECRET_" in sent and json.loads(sent)["messages"][0]["role"] == "system"
    assert KEY in json.loads(reply.json()["echo"])["messages"][1]["content"], "the answer has the real value"
    # a file of the caller's is passed on as it is
    client.post(NATIVE + "vendor/v1/files", content=f"token={KEY}".encode(), headers={"Content-Type": "text/plain"})
    assert KEY in native_vendor.bodies[-1].decode()


def test_embeddings_images_speech_and_decisions_leave_with_placeholders(monkeypatch) -> None:
    """They share one sender, ``media._send``."""
    from openprogram.host.security import safe_http
    from openprogram.models.gateway import media
    bodies: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content.decode())
        return httpx.Response(200, json={"documents": [json.loads(request.content)["input"]]})
    monkeypatch.setattr(safe_http, "configured_safe_async_client",
                        lambda *a, **k: httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    status, body, _ = asyncio.run(media._send("POST", "https://api.vendor.example/v1/embeddings", headers={},
                                              json_body={"model": "m", "input": f"token={KEY}"}))
    assert KEY not in bodies[0] and "[[SECRET_" in bodies[0] and "placeholders" not in bodies[0]
    assert status == 200 and json.loads(body) == {"documents": [f"token={KEY}"]}


def test_native_records_usage(vendor, native_vendor) -> None:
    def answer(request: httpx.Request):
        if request.url.path != "/v1/chat/completions":
            return None
        stream = ('data: {"id":"1","model":"m-2","choices":[{"delta":{"content":"hi"}}]}\n\n'
                  'data: {"id":"1","model":"m-2","choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3,'
                  '"total_tokens":10}}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=stream.encode())
    native_vendor.answer = answer
    client = _app()
    assert client.get(NATIVE + "vendor/v1/models").status_code == 201
    reply = client.post(NATIVE + "vendor/v1/chat/completions", json={"model": "m", "stream": True})
    assert reply.status_code == 200 and "[DONE]" in reply.text
    assert reply.headers["content-type"].startswith("text/event-stream")
    (first, _), (second, _) = vendor.recorded[-2:]
    assert first[0] == "vendor" and (first[3] is None or not first[3].any())
    assert second[0] == "vendor" and second[1] == "m"
    assert (second[3].input, second[3].output) == (7, 3)


def test_native_refusals(vendor, native_vendor) -> None:
    client = _app()
    for method, path, status in (("POST", "keyless/v1/chat/completions", 403),
                                 ("GET", "nobody/v1/models", 404),
                                 ("GET", "office/v1/models", 403),
                                 ("POST", "vendor/v1/chat/completions", 403)):  # off-m is disabled
        body = {"model": "off-m"} if method == "POST" else None
        reply = client.request(method, NATIVE + path, json=body)
        assert reply.status_code == status, (path, reply.text)
    assert native_vendor.seen == []


@pytest.mark.parametrize("raw,want", [
    ("v2/x", "https://api.example/v2/x?q=1"),
    ("v1/models/gemini-2.5-pro:generateContent", "https://api.example/v1/models/gemini-2.5-pro:generateContent?q=1"),
    ("v1/files/a%2Fb", "https://api.example/v1/files/a%2Fb?q=1"),
    ("a/../b", ""), ("./a", ""), ("a/.", ""), ("/evil.example/x", ""), ("%2F%2Fevil.example", ""),
    ("evil.example%3A80@x/y", ""), ("v1/x%3A80@evil/y", "https://api.example/v1/x%3A80@evil/y?q=1"),
    ("mailto:a@b/x", ""), ("http://evil.example/x", ""), ("a\\b", ""), ("%zz", ""),
    ("a/%2e%2e/b", ""), ("a%2F..%2Fb", ""), ("%5Cevil.example/x", ""), ("https:%2F%2Fevil.example/x", ""),
    ("javascript:x", ""), ("a%00b", ""), ("", ""),
])
def test_native_target_stays_on_the_host(raw, want) -> None:
    from openprogram.models.gateway.conversion import GatewayError
    from openprogram.models.gateway.native import target
    try:
        got = target("https://api.example/v1", raw, "q=1")
    except GatewayError as error:
        assert error.status == 400
        got = ""
    assert got == want


def test_native_query_and_headers() -> None:
    from openprogram.models.gateway.native import header_dropped, query_without_key, raw_rest
    assert query_without_key("a=1&key=gw&b=%6Bey&k%65y=x&keys=2") == "a=1&b=%6Bey&keys=2"
    for name in ("Authorization", "X-Goog-Api-Key", "Cookie", "Host", "X-Forwarded-Proto", "Cf-Connecting-Ip",
                 "Tailscale-User-Login", "X-HC-User", "Sec-Fetch-Site", "X-OpenProgram-Launch", "Forwarded"):
        assert header_dropped(name), name
    assert not header_dropped("X-Custom") and not header_dropped("Accept")
    assert raw_rest("/gateway/agent/k/openai/v1/openprogram/native/vendor/v1/files/a%2Fb", "vendor") == "v1/files/a%2Fb"


def test_native_ark_short_paths(vendor, native_vendor) -> None:
    from openprogram.models.gateway.native import ark_path
    client = _app()
    reply = client.post(NATIVE + "ark/images/generations",
                        content=b'{"model":"doubao-seedream-4-5-251128","prompt":"x","seed":12345678901234567}',
                        headers={"Accept": "text/event-stream", "X-Custom": "dropped"})
    assert reply.status_code == 201
    seen = native_vendor.seen[-1]
    assert str(seen.url) == "https://ark.cn-beijing.volces.com/api/v3/images/generations"
    assert native_vendor.bodies[-1] == b'{"model":"doubao-seedream-4-5-251128","prompt":"x","seed":12345678901234567}'
    assert seen.headers["authorization"] == "Bearer ark-key" and seen.headers["accept"] == "text/event-stream"
    assert "x-custom" not in seen.headers and "x-vendor" not in reply.headers
    client.get(NATIVE + "ark/contents/generations/tasks?page_size=3&filter.status=succeeded")
    assert str(native_vendor.seen[-1].url) == ("https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks"
                                               "?page_size=3&filter.status=succeeded")
    client.delete(NATIVE + "ark/contents/generations/tasks/cgt-1")
    assert native_vendor.seen[-1].method == "DELETE"
    assert client.post(NATIVE + "ark/images/generations", content=b"[1]").status_code == 400
    assert ark_path("POST", "images/generations") and not ark_path("GET", "images/generations")
    assert ark_path("DELETE", "contents/generations/tasks/cgt-1") and not ark_path("DELETE", "contents/generations/tasks/a.b")


def test_served_apis_name_the_new_routes() -> None:
    from openprogram.models.gateway.model_information import SERVED_APIS
    at = {api: i for i, api in enumerate(SERVED_APIS)}
    assert at["/v1/videos"] < at["/v1/openprogram/native/{provider}/{path}"] < at["/v1/embeddings"]
    assert at["/v1/rerank"] < at["/v1/decisions"] < at["/v1/audio/transcriptions"]
    assert at["/v1/audio/speech"] < at["/v1/realtime"]
