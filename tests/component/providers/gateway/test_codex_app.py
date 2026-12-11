"""Finding the Codex app's own app-server and telling when Codex is quiet (after magpie)."""
import os
import time

from openprogram.models.gateway.codex import app as codex_app


def test_only_an_apps_own_stdio_app_server_is_matched():
    app = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    assert codex_app.is_app_own_server(f"{app} -c features.x=true app-server --analytics-default-enabled")
    assert not codex_app.is_app_own_server(f"{app} app-server --listen stdio://")
    assert not codex_app.is_app_own_server(f"{app} exec hello")
    assert not codex_app.is_app_own_server("/Users/me/.local/bin/codex app-server")


def test_sessions_written_lately_are_not_quiet(tmp_path):
    day = tmp_path / "sessions" / "2026" / "11" / "25"
    day.mkdir(parents=True)
    rollout = day / "rollout.jsonl"
    rollout.write_text("{}")
    now = time.time()
    assert not codex_app.sessions_quiet(tmp_path, now=now)
    os.utime(rollout, (now - 60, now - 60))
    assert codex_app.sessions_quiet(tmp_path, now=now)
    assert codex_app.sessions_quiet(tmp_path / "missing", now=now)


def test_catalog_entries_carry_what_codex_reads(monkeypatch, tmp_path):
    """magpie codexcat: the tool search on, parallel calls and summaries for
    an older Codex, the model's own inputs, auto-review on the entry's model."""
    import json
    monkeypatch.setattr(codex_app, "base_instructions", lambda versions: "You are Codex.")
    text = codex_app.catalog_text("a/text-only", ["0.172.0"], home=tmp_path, rows=[
        {"id": "a/text-only", "name": "Text", "context_window": 1000, "vision": False, "input": ["text"],
         "thinking_levels": ["low", "high"]},
        {"id": "b/sees", "name": "Sees", "context_window": None, "vision": True, "input": ["text", "image"]}])
    first, second = json.loads(text)["models"]
    assert first["supports_search_tool"] and first["supports_parallel_tool_calls"]
    assert first["supports_reasoning_summaries"] and not second["supports_reasoning_summaries"]
    assert first["input_modalities"] == ["text"] and second["input_modalities"] == ["text", "image"]
    assert first["auto_review_model_override"] == "a/text-only"


def test_a_launched_codex_reaches_the_loopback_gateway_directly():
    """magpie codex_proxy.go: reqwest proxies 127.0.0.1 unless NO_PROXY names it by IP."""
    from openprogram.models.gateway import launch
    env = {"HTTP_PROXY": "http://proxy:7890", "NO_PROXY": "localhost,.corp"}
    base = "http://127.0.0.1:18200/gateway/openai/v1"
    assert launch.proxy_for(base, env) == ("http://proxy:7890", "HTTP_PROXY")
    direct = launch.direct_env(base, env)
    assert direct["NO_PROXY"] == direct["no_proxy"] == "localhost,.corp,127.0.0.1,::1"
    assert launch.proxy_for(base, {**env, **direct}) == ("", "")
    assert launch.direct_env("https://gateway.example.com/v1", env) == {}
