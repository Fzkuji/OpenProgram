"""Secrets in requests the model gateway passes on as an agent wrote them, in
each provider's own protocol, and where a value stands once it is put back."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from openprogram.models.gateway import masking
from openprogram.models.providers.request_hygiene import raw_requests, redaction
from openprogram.models.providers.request_hygiene.redaction import NOTE, Vault, fitted
from openprogram.state.secrets import hidden
from openprogram.state.secrets.shapes import KIND_LABELS, SHAPES, find_secrets

KEY = "ghp_" + "q7Wm2Zx9Lr4Tn8Kd5Vb1" * 2
PEM = "-----BEGIN PRIVATE KEY-----\n" + "MIIEvQIBADANBgkqhkiG9w0B\n" * 12 + "-----END PRIVATE KEY-----"


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(redaction, "_placeholder_key", lambda: b"k" * 32)
    monkeypatch.setattr(redaction, "redaction_enabled", lambda: True)
    monkeypatch.setattr(redaction, "new_vault", Vault)
    monkeypatch.setattr(hidden, "note", lambda *args, **kwargs: None)
    redaction._seen.clear()
    yield
    redaction._seen.clear()


@pytest.fixture
def vault() -> Vault:
    out = Vault()
    out.add(KEY)
    out.add(PEM)
    return out


def _pieces(text: str, size: int = 5) -> list[str]:
    return [text[at:at + size] for at in range(0, len(text), size)]


def _stream(events: list[dict], vault: Vault, *, end: bytes = b"") -> list[dict]:
    """The events a client reads, with the bytes cut at any place."""
    data = b"".join((f"event: {event['type']}\n" if "type" in event else "").encode()
                    + f"data: {json.dumps(event)}\n\n".encode() for event in events) + end

    async def read() -> bytes:
        async def chunks():
            for at in range(0, len(data), 7):
                yield data[at:at + 7]
        return b"".join([chunk async for chunk in raw_requests.restored_bytes(chunks(), "text/event-stream", vault)])
    out = asyncio.run(read()).decode()
    assert "[[SECRET" not in out
    return [json.loads(line[6:]) for line in out.splitlines() if line.startswith("data: {")]


def test_a_responses_turn(vault) -> None:
    shown, pem = vault.hide(KEY), vault.hide(PEM)
    arguments = json.dumps({"path": "a.json", "content": f'{{"private_key": "{pem}"}}'})
    patch = f"*** Begin Patch\n*** Add File: k.pem\n+{pem}\n*** End Patch"
    events = [{"type": "response.output_text.delta", "item_id": "m", "delta": piece} for piece in _pieces(f"use {shown} [")]
    events += [{"type": "response.output_text.done", "item_id": "m", "text": f"use {shown} ["}]
    events += [{"type": "response.function_call_arguments.delta", "item_id": "f", "delta": piece} for piece in _pieces(arguments)]
    events += [{"type": "response.function_call_arguments.done", "item_id": "f", "arguments": arguments}]
    events += [{"type": "response.custom_tool_call_input.delta", "item_id": "p", "delta": piece} for piece in _pieces(patch)]
    events += [{"type": "response.custom_tool_call_input.done", "item_id": "p", "input": patch},
               {"type": "response.completed", "response": {"output": [{"type": "message", "content": [{"text": shown}]}]}}]
    out = _stream(events, vault)

    def said(kind: str) -> str:
        return "".join(event["delta"] for event in out if event["type"] == kind)
    assert said("response.output_text.delta") == f"use {KEY} ["
    whole = next(event for event in out if event["type"].endswith("arguments.done"))["arguments"]
    assert said("response.function_call_arguments.delta") == whole
    assert json.loads(json.loads(whole)["content"]) == {"private_key": PEM}, "the file is valid JSON"
    written = said("response.custom_tool_call_input.delta")
    assert written == next(event for event in out if event["type"].endswith("input.done"))["input"]
    assert "\n".join(line[1:] for line in written.split("\n")[2:-1]) == PEM, "every line of the key is an added line"
    assert out[-1]["response"]["output"][0]["content"][0]["text"] == KEY


def test_a_chat_completions_turn(vault) -> None:
    shown = vault.hide(KEY)
    events = [{"choices": [{"index": 0, "delta": {"content": piece}}]} for piece in _pieces(f"a {shown} [[")]
    events += [{"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "function": {"arguments": piece}}]}}]}
               for piece in _pieces(json.dumps({"c": shown}))]
    events += [{"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
    deltas = [event["choices"][0] for event in _stream(events, vault, end=b"data: [DONE]\n\n")]
    assert "".join(row["delta"].get("content", "") for row in deltas) == f"a {KEY} [["
    assert "".join(row["delta"]["tool_calls"][0]["function"]["arguments"] for row in deltas
                   if "tool_calls" in row["delta"]) == json.dumps({"c": KEY})
    assert [row.get("finish_reason") for row in deltas].index("stop") == len(deltas) - 1


def test_a_messages_turn(vault) -> None:
    shown, pem = vault.hide(KEY), vault.hide(PEM)
    events = [{"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": piece}}
              for piece in _pieces(f"a {shown}[")]
    events += [{"type": "content_block_stop", "index": 0}]
    events += [{"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": piece}}
               for piece in _pieces(json.dumps({"c": pem}))]
    events += [{"type": "content_block_stop", "index": 1}, {"type": "message_delta", "delta": {"stop_reason": "tool_use"}}]
    out = _stream(events, vault)
    pieces = [event["delta"] for event in out if event["type"] == "content_block_delta"]
    assert "".join(piece.get("text", "") for piece in pieces) == f"a {KEY}["
    assert json.loads("".join(piece.get("partial_json", "") for piece in pieces)) == {"c": PEM}
    first_stop = next(at for at, event in enumerate(out) if event["type"] == "content_block_stop")
    assert all(event["index"] == 0 for event in out[:first_stop]), "what was held goes out before its block ends"


def test_a_gemini_turn(vault) -> None:
    events = [{"candidates": [{"index": 0, "content": {"parts": [{"text": piece}]}}]}
              for piece in _pieces(f"a {vault.hide(KEY)} [")]
    events[-1]["candidates"][0]["finishReason"] = "STOP"
    out = _stream(events, vault)
    assert "".join(event["candidates"][0]["content"]["parts"][0]["text"] for event in out) == f"a {KEY} ["


def test_an_answer_without_a_placeholder_is_passed_on_byte_for_byte(vault) -> None:
    data = b'event: x\r\ndata: {"a":  1}\r\n\r\n: ping\n\ndata: [DONE]\n\n'

    async def read(kind: str, body: bytes) -> bytes:
        async def chunks():
            yield body
        return b"".join([chunk async for chunk in raw_requests.restored_bytes(chunks(), kind, vault)])
    assert asyncio.run(read("text/event-stream", data)) == data
    assert asyncio.run(read("application/json", b'{"a":  1}')) == b'{"a":  1}'
    assert asyncio.run(read("audio/mpeg", b"[[SECRET_")) == b"[[SECRET_"


@pytest.mark.parametrize(("path", "body", "told"), [
    ("/v1/responses", {"input": f"key {KEY}"}, lambda b: b["input"][0]["content"][0]["text"]),
    ("/v1/chat/completions", {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": KEY}]},
     lambda b: b["messages"][0]["content"].removeprefix("s\n\n")),
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": KEY}]}, lambda b: b["messages"][0]["content"]),
    ("/v1/messages", {"system": [{"type": "text", "text": "s"}], "messages": [{"role": "user", "content": KEY}]},
     lambda b: b["system"][1]["text"]),
    ("/v1beta/models/g:streamGenerateContent", {"contents": [{"parts": [{"text": KEY}]}]},
     lambda b: b["systemInstruction"]["parts"][0]["text"]),
])
def test_a_masked_turn_tells_the_model_how_to_use_placeholders(path, body, told) -> None:
    before = json.dumps(body)
    sent, vault = raw_requests.hide(body, note=masking.protocol_of(path))
    assert KEY not in json.dumps(sent) and vault and told(sent) == NOTE
    assert json.dumps(body) == before, "the agent's own request is not changed"


def test_sealed_and_binary_parts_are_left_alone() -> None:
    body = {"input": [
        {"type": "reasoning", "encrypted_content": f"token={KEY}"},
        {"type": "message", "content": [{"image_url": f"data:image/png;base64,{KEY}"}]},
        {"thinking": f"password={KEY}", "signature": "s"},
    ]}
    # The reasoning can name a value of an earlier request, so the answer is still read.
    sent, vault = raw_requests.hide(body, note="responses")
    assert sent is body and vault is not None and not vault


def test_a_text_for_a_search_leaves_secrets_out() -> None:
    assert raw_requests.without_secrets(f"why does {KEY} fail") == ("why does fail", True)
    assert raw_requests.without_secrets("plain words") == ("plain words", False)
    assert raw_requests.without_secrets(KEY) == ("", True)


@pytest.mark.parametrize(("before", "expected"), [
    ("", PEM), ("KEY = ", PEM), ('KEY="', PEM), ('{"k": "', json.dumps(PEM)[1:-1]), ('key = "', json.dumps(PEM)[1:-1]),
    ('["', json.dumps(PEM)[1:-1]), ('{"a": "{\\"k\\": \\"', json.dumps(json.dumps(PEM)[1:-1])[1:-1]),
    ("*** Update File: x\n+", PEM.replace("\n", "\n+")), ("key: |\n  ", PEM.replace("\n", "\n  ")),
])
def test_a_private_key_fits_where_it_is_put(before: str, expected: str) -> None:
    assert fitted(PEM, before) == expected


def test_a_key_read_from_json_fits_a_file_of_its_own() -> None:
    escaped = PEM.replace("\n", "\\n")
    assert fitted(escaped, "") == PEM, "a file that holds the key alone"
    assert fitted(escaped, '{"k": "') == escaped, "an edit of the JSON file finds its text"
    assert fitted('a"b\\c', '"password": "') == 'a\\"b\\\\c'
    assert fitted("plain-Value1", '"password": "') == "plain-Value1"


SAMPLES = {
    "anthropic": "sk-ant-api03-", "openai": "sk-proj-", "stripe": "sk_live_", "github": "ghp_", "gitlab": "glpat-",
    "google": "AIza", "huggingface": "hf_", "npm": "npm_", "notion": "ntn_", "linear": "lin_api_", "figma": "figd_",
    "nvidia": "nvapi-", "groq": "gsk_", "tavily": "tvly-", "vault": "hvs.", "replicate": "r8_",
}


def test_every_kind_has_a_name_and_the_chat_masks_the_same_tokens() -> None:
    assert {shape.kind for shape in SHAPES} <= set(KIND_LABELS)
    source = Path(__file__).parents[4] / "apps/web/lib/chat/transcript/secret-mask.ts"
    listed = source.read_text(encoding="utf-8").split("const PATTERNS = [", 1)[1].split("];", 1)[0]
    patterns = [re.compile(json.loads(line.strip().rstrip(","))) for line in listed.splitlines() if line.strip().startswith('"')]
    tail = "q7Wm2Zx9Lr4Tn8Kd5Vb1Hc3Jf6"
    for kind, prefix in SAMPLES.items():
        length = {"npm": 36, "replicate": 37, "google": 35}.get(kind, 50)
        token = prefix + (tail * 2)[:length]
        assert [secret.kind for secret in find_secrets(f"see {token} here")] == [kind], prefix
        assert any(pattern.fullmatch(token) for pattern in patterns), f"the chat does not mask {prefix}"


def test_a_body_in_an_encoding_not_read_here_is_not_sent_unmasked(monkeypatch) -> None:
    import gzip

    from openprogram.models.gateway.conversion import GatewayError
    body = json.dumps({"input": f"my key is {KEY}"}).encode()

    def passed(data: bytes, encoding: str) -> bytes:
        return asyncio.run(masking.masked_bytes(data, {"Content-Encoding": encoding}, "codex"))[0]
    with pytest.raises(GatewayError, match="Content-Encoding 'br'") as refused:
        passed(body, "br")
    assert refused.value.status == 415 and KEY not in str(refused.value)
    assert KEY.encode() not in passed(gzip.compress(body), "gzip")
    # A file or a form is no conversation, and with redaction off nothing is looked at.
    assert passed(b"\x89PNG\r\n", "") == b"\x89PNG\r\n"
    monkeypatch.setattr(redaction, "redaction_enabled", lambda: False)
    assert passed(body, "br") == body


@pytest.mark.parametrize("module", [masking, raw_requests, redaction, hidden])
def test_every_exported_name_exists(module) -> None:
    assert [name for name in module.__all__ if not hasattr(module, name)] == []
