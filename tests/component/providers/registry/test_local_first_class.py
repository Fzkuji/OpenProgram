"""Comprehensive component tests for first-class local model support.

Covers:
1. Ollama /api/show + /api/tags capability/context discovery (vision, thinking, tools, num_ctx).
2. LM Studio (/api/v0/models), llama.cpp (/props), vLLM (max_model_len) discovery & 32K/8K defaults.
3. OLLAMA_HOST / OLLAMA_BASE_URL env fallback.
4. Local reasoning request compatibility (max_tokens instead of max_completion_tokens,
   Ollama reasoning_effort="none" when thinking off).
5. Non-strict local tool schemas by default (opt-in via OPENPROGRAM_STRICT_TOOLS=1).
6. Local Anthropic-compatible custom providers (key-less listing, connectivity, streaming).
7. LAN / Tailscale automatic ambient proxy bypass.
8. REST API & CLI parity (custom provider protocol, model capabilities, models fetch count fix).
9. Optional local /v1/embeddings (+ Ollama /api/embed fallback) memory backend.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def _start_http_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}"


def _stop_http_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join()


# ---------------------------------------------------------------------------
# 1. Ollama /api/show + /api/tags discovery & thinking / vision / limits
# ---------------------------------------------------------------------------

def test_ollama_discovery_enriches_vision_thinking_tools_and_num_ctx(monkeypatch):
    from openprogram.models.listing.fetchers import fetch_and_normalize
    from openprogram.models.providers.settings import storage

    seen_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen_paths.append(f"GET {self.path}")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "data": [
                    {"id": "qwen3.5:9b"},
                    {"id": "gemma4:12b"},
                    {"id": "plain-llm:latest"},
                ]
            }).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen_paths.append(f"POST {self.path}:{body.get('model')}")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            mid = body.get("model")
            if mid == "qwen3.5:9b":
                resp = {
                    "capabilities": ["completion", "vision", "tools", "thinking"],
                    "parameters": "temperature 0.6\nnum_ctx 32768\n",
                    "model_info": {"qwen35.context_length": 262144},
                }
            elif mid == "gemma4:12b":
                resp = {
                    "capabilities": ["completion", "vision", "thinking"],
                    "model_info": {"gemma4.context_length": 131072, "gemma4.vision.image_size": 896},
                }
            else:
                resp = {
                    "capabilities": ["completion"],
                    "model_info": {},
                }
            self.wfile.write(json.dumps(resp).encode())

    server, thread, root = _start_http_server(Handler)
    try:
        monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {"ollama": {"base_url": f"{root}/v1"}})
        monkeypatch.setattr("openprogram.models.auth.env_api_keys.resolve_api_key_with_auth_store", lambda *a: None)
        res = fetch_and_normalize("ollama", timeout=5.0)
    finally:
        _stop_http_server(server, thread)

    by_id = {m["id"]: m for m in res["models"]}
    assert by_id["qwen3.5:9b"]["vision"] is True
    assert by_id["qwen3.5:9b"]["input"] == ["text", "image"]
    assert by_id["qwen3.5:9b"]["reasoning"] is True
    assert by_id["qwen3.5:9b"]["thinking_levels"] == ["low", "medium", "high"]
    assert by_id["qwen3.5:9b"]["tools"] is True
    assert by_id["qwen3.5:9b"]["context_window"] == 32768
    assert by_id["qwen3.5:9b"]["max_tokens"] == 8192

    assert by_id["gemma4:12b"]["vision"] is True
    assert by_id["gemma4:12b"]["reasoning"] is True
    assert by_id["gemma4:12b"]["tools"] is False
    assert by_id["gemma4:12b"]["context_window"] == 131072

    # Generic fallback raises local default from 4096/1024 to 32768/8192.
    assert by_id["plain-llm:latest"]["vision"] is False
    assert by_id["plain-llm:latest"]["reasoning"] is False
    assert by_id["plain-llm:latest"]["context_window"] == 32768
    assert by_id["plain-llm:latest"]["max_tokens"] == 8192


def test_ollama_discovery_falls_back_to_api_tags_on_404(monkeypatch):
    from openprogram.models.listing.fetchers import fetch_and_normalize
    from openprogram.models.providers.settings import storage

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/v1/models":
                self.send_response(404)
                self.end_headers()
                return
            if self.path == "/api/tags":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "models": [{"name": "qwen3.5:4b", "details": {"context_length": 65536}}]
                }).encode())
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            _ = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(404)
            self.end_headers()

    server, thread, root = _start_http_server(Handler)
    try:
        monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {"ollama": {"base_url": f"{root}/v1"}})
        monkeypatch.setattr("openprogram.models.auth.env_api_keys.resolve_api_key_with_auth_store", lambda *a: None)
        res = fetch_and_normalize("ollama", timeout=5.0)
    finally:
        _stop_http_server(server, thread)

    assert len(res["models"]) == 1
    row = res["models"][0]
    assert row["id"] == "qwen3.5:4b"
    assert row["context_window"] == 65536
    assert row["vision"] is True
    assert row["reasoning"] is True


# ---------------------------------------------------------------------------
# 2. LM Studio, llama.cpp, and vLLM discovery + OLLAMA_HOST / OLLAMA_BASE_URL
# ---------------------------------------------------------------------------

def test_lmstudio_llamacpp_and_vllm_discovery(monkeypatch):
    from openprogram.models.listing.fetchers import fetch_and_normalize
    from openprogram.models.providers.settings import storage

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.path == "/v1/models":
                self.wfile.write(json.dumps({
                    "data": [{"id": "custom-model", "max_model_len": 131072}]
                }).encode())
            elif self.path == "/api/v0/models":
                self.wfile.write(json.dumps({
                    "data": [{
                        "id": "custom-model",
                        "type": "vlm",
                        "loaded_context_length": 65536,
                        "capabilities": ["tool_use", "reasoning"],
                    }]
                }).encode())
            elif self.path == "/props":
                self.wfile.write(json.dumps({
                    "default_generation_settings": {"n_ctx": 16384},
                    "modalities": {"vision": True},
                    "chat_template": "<|im_start|>assistant\n<think>",
                }).encode())

    server, thread, root = _start_http_server(Handler)
    try:
        monkeypatch.setattr("openprogram.models.auth.env_api_keys.resolve_api_key_with_auth_store", lambda *a: None)

        monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {"lmstudio": {"base_url": f"{root}/v1"}})
        lms = fetch_and_normalize("lmstudio", timeout=5.0)["models"][0]
        assert lms["context_window"] == 65536
        assert lms["vision"] is True
        assert lms["tools"] is True
        assert lms["reasoning"] is True

        monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {"llamacpp": {"base_url": f"{root}/v1"}})
        lcpp = fetch_and_normalize("llamacpp", timeout=5.0)["models"][0]
        assert lcpp["context_window"] == 16384
        assert lcpp["vision"] is True
        assert lcpp["reasoning"] is True

        monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {"vllm": {"base_url": f"{root}/v1"}})
        vllm = fetch_and_normalize("vllm", timeout=5.0)["models"][0]
        assert vllm["context_window"] == 131072
    finally:
        _stop_http_server(server, thread)


@pytest.mark.parametrize(
    "env_key,env_val,expected",
    [
        ("OLLAMA_HOST", "192.168.1.50:11434", "http://192.168.1.50:11434/v1"),
        ("OLLAMA_HOST", ":11435", "http://127.0.0.1:11435/v1"),
        ("OLLAMA_HOST", "0.0.0.0:11434", "http://127.0.0.1:11434/v1"),
        ("OLLAMA_BASE_URL", "http://100.64.0.9:11434", "http://100.64.0.9:11434/v1"),
    ],
)
def test_ollama_env_base_url_resolution(monkeypatch, env_key, env_val, expected):
    from openprogram.models.providers.settings import storage

    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.setenv(env_key, env_val)
    monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {})
    assert storage._resolve_base_url("ollama") == expected


# ---------------------------------------------------------------------------
# 3. Local max_tokens, Ollama reasoning_effort="none", and non-strict tools
# ---------------------------------------------------------------------------

def test_local_reasoning_uses_max_tokens_non_strict_tools_and_ollama_off(monkeypatch):
    from openprogram.models.providers.settings import storage
    from openprogram.models.providers.streaming.stream import stream_simple
    from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, Tool, UserMessage

    captured: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            captured.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk = {
                "id": "chatcmpl-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode())

    server, thread, root = _start_http_server(Handler)
    try:
        monkeypatch.delenv("OPENPROGRAM_STRICT_TOOLS", raising=False)
        monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {"ollama": {"base_url": f"{root}/v1"}})
        model = Model(
            id="qwen3.5:9b",
            name="Qwen 3.5",
            provider="ollama",
            api="openai-completions",
            base_url=f"{root}/v1",
            reasoning=True,
            context_window=32768,
            max_tokens=8192,
        )
        tool = Tool(
            name="read_file",
            description="Read a file",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )

        async def run(reasoning_opt):
            return [
                ev
                async for ev in stream_simple(
                    model,
                    Context(messages=[UserMessage(content="Hi", timestamp=1)], tools=[tool]),
                    SimpleStreamOptions(max_tokens=256, reasoning=reasoning_opt),
                )
            ]

        events = asyncio.run(run("off"))
        assert events[-1].type == "done"
        req = captured[-1]
        # Local reasoning keeps max_tokens (not max_completion_tokens).
        assert req["max_tokens"] == 256
        assert "max_completion_tokens" not in req
        # Ollama translates reasoning="off" to reasoning_effort="none".
        assert req["reasoning_effort"] == "none"
        # Local provider omits proprietary strict: true by default.
        assert "strict" not in req["tools"][0]["function"]

        # Explicit OPENPROGRAM_STRICT_TOOLS=1 opts back into strict: true.
        monkeypatch.setenv("OPENPROGRAM_STRICT_TOOLS", "1")
        events_strict = asyncio.run(run("high"))
        assert events_strict[-1].type == "done"
        req_strict = captured[-1]
        assert req_strict["reasoning_effort"] == "high"
        assert req_strict["tools"][0]["function"]["strict"] is True
    finally:
        _stop_http_server(server, thread)


# ---------------------------------------------------------------------------
# 4. LAN / Tailscale automatic ambient proxy bypass
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.50:11434/v1/models",
        "http://10.0.0.12:8000/v1/chat/completions",
        "http://172.16.4.8:1234/v1/models",
        "http://100.64.0.15:11434/v1/chat/completions",
        "http://mac-studio.local:11434/v1/models",
    ],
)
def test_lan_and_tailscale_local_providers_bypass_ambient_proxy(monkeypatch, url):
    from dataclasses import replace
    from openprogram.host.security.http_proxy import is_private_or_local_host, proxy_for_url
    from openprogram.host.security.outbound_settings import load_outbound_security_config
    from openprogram.host.security.safe_http import ManagedHTTPTransport
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    import httpx._utils
    import urllib.request

    monkeypatch.setattr(httpx._utils, "getproxies", urllib.request.getproxies_environment)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("OPENPROGRAM_PROXY_URL", raising=False)

    origin = normalize_origin(url)
    host = origin.split("://", 1)[1].split(":", 1)[0]
    assert is_private_or_local_host(host) is True
    assert proxy_for_url(url) is None

    security = replace(
        load_outbound_security_config("provider.openai.sdk", config={}),
        owner_exceptions=(OwnerURLException(consumer="provider.openai.sdk", origin=origin),),
        resolver=lambda h, _p: ("192.168.1.50",) if h.endswith(".local") else (h,),
    )
    transport = ManagedHTTPTransport("provider.openai.sdk", configured_origin=origin, security=security)
    try:
        decision = transport._evaluate("POST", url)
        assert transport._service_proxy(decision) is None
    finally:
        transport.close()


# ---------------------------------------------------------------------------
# 5. Local Anthropic-compatible custom provider (no key required)
# ---------------------------------------------------------------------------

def test_local_anthropic_compatible_provider_end_to_end(monkeypatch, tmp_path):
    from openprogram.models.auth import store
    from openprogram.models.listing.credentials import validate_credential
    from openprogram.models.listing.fetchers import fetch_and_normalize
    from openprogram.models.providers.catalog import enabled_models
    from openprogram.models.providers.settings import storage
    from openprogram.models.providers.streaming.stream import stream_simple
    from openprogram.models.providers.types import Context, SimpleStreamOptions, TextContent, UserMessage
    from openprogram.state.user import config as user_config

    monkeypatch.setattr(store, "default_root", lambda: tmp_path / "credentials")
    monkeypatch.setattr(store, "_store", None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-unrelated-cloud-secret")

    seen: list[tuple[str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((f"GET {self.path}", dict(self.headers)))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": "qwen3.5-claude"}]}).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((f"POST {self.path}", dict(self.headers)))
            self.send_response(200)
            if body.get("stream"):
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = [
                    ("message_start", {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": [], "model": body["model"], "stop_reason": None, "usage": {"input_tokens": 5, "output_tokens": 0}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello local claude"}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
                for name, payload in events:
                    self.wfile.write(f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode())
            else:
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "id": "msg_ping",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "pong"}],
                }).encode())

    server, thread, root = _start_http_server(Handler)
    cfg = {"providers": {}}
    try:
        monkeypatch.setattr(user_config, "read_config", lambda: cfg)
        monkeypatch.setattr(user_config, "update_config", lambda fn: fn(cfg))
        monkeypatch.setattr("openprogram.models.providers.settings.config_read.read_providers_config", lambda: cfg["providers"])
        monkeypatch.setattr(storage, "_read_providers_cfg", lambda: cfg["providers"])
        monkeypatch.setattr("openprogram.models.auth.env_api_keys.resolve_api_key_with_auth_store", lambda *a: None)

        created = storage.create_custom_provider(
            "local-claude", "Local Claude", f"{root}/v1", local=True, api="anthropic-messages"
        )
        assert created["ok"] is True
        assert created["api"] == "anthropic-messages"
        # Anthropic base URL strips trailing /v1 so the SDK never doubles /v1/v1/messages.
        assert storage._resolve_base_url("local-claude") == root

        listed = fetch_and_normalize("local-claude", timeout=5.0)
        assert listed["models"][0]["id"] == "qwen3.5-claude"
        assert validate_credential("local-claude", model="qwen3.5-claude", use_cache=False, timeout=5.0).ok

        added = storage.add_manual_model("local-claude", "qwen3.5-claude", context_window=32768, max_tokens=4096)
        assert added["ok"] is True
        model = enabled_models.ENABLED_MODELS["local-claude/qwen3.5-claude"]
        assert model.api == "anthropic-messages"

        async def collect():
            return [
                ev
                async for ev in stream_simple(
                    model,
                    Context(messages=[UserMessage(content="Hi", timestamp=1)]),
                    SimpleStreamOptions(max_tokens=32),
                )
            ]

        events = asyncio.run(collect())
        assert events[-1].type == "done"
        texts = [b.text for b in events[-1].message.content if isinstance(b, TextContent)]
        assert "".join(texts) == "hello local claude"
        # Verify cloud ANTHROPIC_API_KEY was NEVER sent on any request!
        for path, headers in seen:
            lower_headers = {k.lower(): v for k, v in headers.items()}
            assert "x-api-key" not in lower_headers, f"Unexpected x-api-key on {path}: {headers}"
    finally:
        _stop_http_server(server, thread)


# ---------------------------------------------------------------------------
# 6. REST API & CLI contract tests
# ---------------------------------------------------------------------------

def test_rest_api_custom_provider_model_capabilities_and_config(monkeypatch):
    from fastapi import FastAPI
    from openprogram.interfaces.server.routes.identity import providers
    from openprogram.models.providers.settings import storage
    from openprogram.state.user import config as user_config
    from tests.support.owner_client import owner_client

    cfg = {"providers": {"ollama": {"enabled": True, "models": []}}}
    monkeypatch.setattr(user_config, "read_config", lambda: cfg)
    monkeypatch.setattr(user_config, "update_config", lambda fn: fn(cfg))
    monkeypatch.setattr("openprogram.models.providers.settings.config_read.read_providers_config", lambda: cfg["providers"])
    monkeypatch.setattr(storage, "_read_providers_cfg", lambda: cfg["providers"])
    monkeypatch.setattr("openprogram.models.providers.streaming.local_server.local_server_running", lambda *a, **k: False)

    app = FastAPI()
    providers.register(app)
    client = owner_client(app)

    # Custom Anthropic local provider via POST /api/providers/custom
    r_custom = client.post(
        "/api/providers/custom",
        json={"label": "MLX Anthropic", "base_url": "http://127.0.0.1:8090", "local": True, "api": "anthropic-messages"},
    )
    assert r_custom.status_code == 200, r_custom.text
    custom_body = r_custom.json()
    assert custom_body["ok"] is True
    assert custom_body["api"] == "anthropic-messages"
    assert custom_body["local"] is True

    # Add model with full capabilities via POST /api/providers/ollama/models
    r_model = client.post(
        "/api/providers/ollama/models",
        json={
            "id": "gemma4:12b",
            "context_window": 65536,
            "max_tokens": 8192,
            "vision": True,
            "reasoning": True,
            "tools": True,
        },
    )
    assert r_model.status_code == 200, r_model.text
    spec = r_model.json()["spec"]
    assert spec["vision"] is True
    assert spec["input"] == ["text", "image"]
    assert spec["reasoning"] is True
    assert spec["tools"] is True

    # Partial update preserves vision & reasoning while updating max_tokens.
    r_patch = client.post(
        "/api/providers/ollama/models",
        json={"id": "gemma4:12b", "max_tokens": 4096},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["spec"]["vision"] is True
    assert r_patch.json()["spec"]["reasoning"] is True
    assert r_patch.json()["spec"]["max_tokens"] == 4096

    # GET /api/providers/ollama/models exposes vision, input, reasoning, thinking_levels.
    r_list = client.get("/api/providers/ollama/models")
    assert r_list.status_code == 200
    row = next(m for m in r_list.json()["models"] if m["id"] == "gemma4:12b")
    assert row["vision"] is True
    assert row["input"] == ["text", "image"]
    assert row["reasoning"] is True
    assert row["thinking_levels"] == ["low", "medium", "high"]

    # GET/POST /api/providers/ollama/config exposes local server fields.
    r_cfg = client.get("/api/providers/ollama/config")
    assert r_cfg.status_code == 200
    cfg_body = r_cfg.json()
    assert cfg_body["api"] == "openai-completions"
    assert cfg_body["server_autostart"] is False
    assert cfg_body["server_loopback"] is True
    assert "server_running" in cfg_body

    r_cfg_set = client.post(
        "/api/providers/ollama/config",
        json={"server_autostart": True, "server_command": "ollama serve"},
    )
    assert r_cfg_set.status_code == 200
    assert r_cfg_set.json()["server_autostart"] is True
    assert r_cfg_set.json()["server_command"] == "ollama serve"


def test_cli_models_fetch_count_add_flags_and_provider_custom(monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.providers import dispatch as dispatch_providers
    from openprogram.interfaces.cli.commands.providers.models import dispatch_models
    from openprogram.interfaces.cli.parser import build_parser
    from openprogram.models.providers.settings import storage
    from openprogram.state.user import config as user_config

    cfg = {"providers": {"ollama": {"enabled": True, "models": []}}}
    monkeypatch.setattr(user_config, "read_config", lambda: cfg)
    monkeypatch.setattr(user_config, "update_config", lambda fn: fn(cfg))
    monkeypatch.setattr("openprogram.models.providers.settings.config_read.read_providers_config", lambda: cfg["providers"])
    monkeypatch.setattr(storage, "_read_providers_cfg", lambda: cfg["providers"])
    monkeypatch.setattr("openprogram.models.providers.streaming.local_server.local_server_running", lambda *a, **k: False)
    monkeypatch.setattr(
        "openprogram.models.listing.fetch_models_remote",
        lambda pid: {"provider": pid, "fetched": 3, "refreshed": [], "added": 0},
    )

    parser = build_parser()

    # Fixed bug: models fetch prints real fetched count (3, not 0).
    args = parser.parse_args(["models", "fetch", "ollama"])
    assert dispatch_models(args, parser) == 0
    out = capsys.readouterr().out
    assert "3" in out

    # models add with --vision and --thinking flags.
    args_add = parser.parse_args([
        "models", "add", "ollama", "qwen3.5:9b",
        "--context-window", "65536", "--max-tokens", "8192", "--vision", "--thinking", "--json",
    ])
    assert dispatch_models(args_add, parser) == 0
    added_json = json.loads(capsys.readouterr().out)
    assert added_json["spec"]["vision"] is True
    assert added_json["spec"]["reasoning"] is True
    assert added_json["spec"]["context_window"] == 65536

    # providers add-custom & providers config.
    args_custom = parser.parse_args([
        "providers", "add-custom", "Local MLX",
        "--base-url", "http://127.0.0.1:8088/v1", "--local", "--api", "anthropic-messages", "--json",
    ])
    assert dispatch_providers(args_custom) == 0
    custom_json = json.loads(capsys.readouterr().out)
    assert custom_json["id"] == "local-mlx"
    assert custom_json["api"] == "anthropic-messages"

    args_cfg = parser.parse_args([
        "providers", "config", "ollama", "--base-url", "http://192.168.1.50:11434/v1", "--json",
    ])
    assert dispatch_providers(args_cfg) == 0
    cfg_json = json.loads(capsys.readouterr().out)
    assert cfg_json["base_url"] == "http://192.168.1.50:11434/v1"


# ---------------------------------------------------------------------------
# 7. Optional local /v1/embeddings (+ /api/embed fallback) memory backend
# ---------------------------------------------------------------------------

def test_local_http_embeddings_memory_backend_and_ollama_fallback(monkeypatch, tmp_path):
    from openprogram.state.memory.retrieval import embedding as emb_mod
    from openprogram.state.memory.retrieval import embedding_model as em
    from openprogram.state.memory.retrieval.embedding import MemoryEmbeddingIndex
    from openprogram.state.user import config as user_config

    mode = {"use_404": False}
    seen_paths: list[str] = []

    def _fake_vec(text: str) -> list[float]:
        low = text.lower()
        return [
            1.0 if "ollama" in low or "local" in low else 0.05,
            1.0 if "database" in low or "sql" in low else 0.05,
            0.2,
            0.1,
        ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen_paths.append(self.path)
            if self.path == "/v1/embeddings" and mode["use_404"]:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
            if self.path == "/api/embed":
                self.wfile.write(json.dumps({"embeddings": [_fake_vec(t) for t in inputs]}).encode())
            else:
                self.wfile.write(json.dumps({
                    "data": [{"index": i, "embedding": _fake_vec(t)} for i, t in enumerate(inputs)]
                }).encode())

    server, thread, root = _start_http_server(Handler)
    try:
        mem_dir = tmp_path / "memory"
        (mem_dir / "topics").mkdir(parents=True)
        (mem_dir / "topics" / "notes.md").write_text(
            "# Notes\n\n- Running Ollama local models on Apple Silicon works fast.\n"
            "- PostgreSQL database migrations run via alembic.\n",
            encoding="utf-8",
        )

        # Configure memory.retrieval.embedding_model = "ollama/nomic-embed-text".
        cfg = {
            "providers": {"ollama": {"base_url": f"{root}/v1"}},
            "memory": {"retrieval": {"embedding_model": "ollama/nomic-embed-text"}},
        }
        monkeypatch.setattr(user_config, "read_config", lambda: cfg)
        emb_mod.forget_default_encoder()

        spec = em.resolve_model_spec()
        assert spec.backend == "openai_compat"
        assert spec.base_url == f"{root}/v1"
        assert spec.remote_model == "nomic-embed-text"
        # Available even when ONNX Runtime packages are absent.
        monkeypatch.setattr(em, "packages_available", lambda: False)
        assert em.semantic_available() is True

        index = MemoryEmbeddingIndex(mem_dir)
        hits = index.search("ollama local model", top_k=2, min_similarity=0.5)
        assert hits
        assert "Ollama local models" in hits[0]["content"]
        assert "/v1/embeddings" in seen_paths

        # Verify automatic /api/embed fallback when /v1/embeddings returns 404.
        mode["use_404"] = True
        emb_mod.forget_default_encoder()
        enc = em.load_encoder(model=f"{root}/v1#nomic-embed-text")
        vecs = enc.encode(["ollama local"])
        assert vecs.shape == (1, 4)
        assert "/api/embed" in seen_paths
    finally:
        emb_mod.forget_default_encoder()
        _stop_http_server(server, thread)


# ---------------------------------------------------------------------------
# 8. End-to-end SSE streaming of chunk-split inline <think>...</think>
# ---------------------------------------------------------------------------

def test_openai_completions_streams_inline_think_as_thinking_events(monkeypatch):
    from openprogram.models.providers.settings import storage
    from openprogram.models.providers.streaming.stream import stream_simple
    from openprogram.models.providers.types import (
        Context,
        Model,
        SimpleStreamOptions,
        TextContent,
        ThinkingContent,
        UserMessage,
    )

    sse_deltas = ["<th", "ink>plan ", "carefully</th", "ink>\n\nThe answer is 42."]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            _ = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for piece in sse_deltas:
                chunk = {
                    "id": "chatcmpl-think",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "qwen3.5:9b",
                    "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                }
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            end = {
                "id": "chatcmpl-think",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "qwen3.5:9b",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            self.wfile.write(("data: " + json.dumps(end) + "\n\ndata: [DONE]\n\n").encode())

    server, thread, root = _start_http_server(Handler)
    base = f"{root}/v1"
    try:
        monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {"llamacpp": {"base_url": base}})
        model = Model(
            id="qwen3.5:9b",
            name="Qwen 3.5",
            provider="llamacpp",
            api="openai-completions",
            base_url=base,
            reasoning=True,
            context_window=32768,
            max_tokens=8192,
        )

        async def collect():
            return [
                ev
                async for ev in stream_simple(
                    model,
                    Context(messages=[UserMessage(content="Hi", timestamp=1)]),
                    SimpleStreamOptions(max_tokens=128),
                )
            ]

        events = asyncio.run(collect())
    finally:
        _stop_http_server(server, thread)

    event_types = [ev.type for ev in events]
    assert "thinking_start" in event_types
    assert "thinking_delta" in event_types
    assert "thinking_end" in event_types
    assert "text_start" in event_types
    assert "text_delta" in event_types
    assert "text_end" in event_types
    assert events[-1].type == "done"
    final_blocks = events[-1].message.content
    thinking_blocks = [b for b in final_blocks if isinstance(b, ThinkingContent)]
    text_blocks = [b for b in final_blocks if isinstance(b, TextContent)]
    assert len(thinking_blocks) == 1
    assert thinking_blocks[0].thinking == "plan carefully"
    assert len(text_blocks) == 1
    assert text_blocks[0].text == "The answer is 42."
