"""Provider-native compaction settings and ``RequestCompactor`` OpenAI
``/responses/compact`` reactive fast-path with automatic fallback to local text
summarization / CLM-Epoch Hybrid.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from openprogram.models.providers.adapters.openai_responses import (
    reset_responses_compact_fallback,
    supports_responses_compact,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    Model,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    Usage,
    UserMessage,
)
from openprogram.runtime.context.compaction.request import (
    RequestCompactor,
    responses_compact_enabled,
    try_responses_compact_prefix,
)
from openprogram.state import settings


def _small_openai_model(**updates) -> Model:
    base = Model(
        id="gpt-5",
        name="gpt-5",
        provider="openai",
        api="openai-responses",
        base_url="https://api.openai.com/v1",
        reasoning=True,
        context_window=6_000,
        max_tokens=512,
    )
    return base.model_copy(update=updates) if updates else base


def _assistant(model: Model, text: str) -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=text)],
        api=model.api,
        provider=model.provider,
        model=model.id,
        usage=Usage(),
        stop_reason="stop",
        timestamp=0,
    )


@pytest.fixture(autouse=True)
def _clean_env_and_config(monkeypatch):
    reset_responses_compact_fallback()
    monkeypatch.delenv("OPENPROGRAM_OPENAI_RESPONSES_COMPACT", raising=False)
    monkeypatch.delenv("OPENPROGRAM_ANTHROPIC_CONTEXT_EDITS", raising=False)
    cfg: dict = {}
    monkeypatch.setattr(settings.user_config, "read_config", lambda: cfg)
    monkeypatch.setattr(settings.user_config, "update_config", lambda mut: mut(cfg))
    yield cfg
    reset_responses_compact_fallback()


def test_provider_native_settings_registered_live_with_defaults_and_validation(_clean_env_and_config):
    rows = {row["key"]: row for row in settings.get_settings(key_prefix="context.")}
    for key in ("context.anthropic_context_edits", "context.openai_responses_compact"):
        assert key in rows
        row = rows[key]
        assert row["apply"] == settings.APPLY_LIVE
        assert row["group"] == "Models"
        assert row["help"] and row["label_zh"] and row["help_zh"]
        assert row["value"] == "off"

    assert settings.anthropic_context_edits_mode() == "off"
    assert settings.openai_responses_compact_mode() == "off"

    assert settings.set_setting("context.anthropic_context_edits", "auto") == {
        "applied": "live", "value": "auto",
    }
    assert settings.anthropic_context_edits_mode() == "auto"
    assert settings.set_setting("context.anthropic_context_edits", "tools_only") == {
        "applied": "live", "value": "tools_only",
    }
    assert "error" in settings.set_setting("context.anthropic_context_edits", "bogus")

    assert settings.set_setting("context.openai_responses_compact", "reactive") == {
        "applied": "live", "value": "reactive",
    }
    assert settings.openai_responses_compact_mode() == "reactive"
    assert "error" in settings.set_setting("context.openai_responses_compact", "always")

    # Hand-edited invalid config values degrade safely to "off".
    _clean_env_and_config["context"]["anthropic_context_edits"] = "invalid"
    _clean_env_and_config["context"]["openai_responses_compact"] = "invalid"
    assert settings.anthropic_context_edits_mode() == "off"
    assert settings.openai_responses_compact_mode() == "off"


def test_responses_compact_enabled_precedence(monkeypatch):
    assert responses_compact_enabled() is False

    settings.set_setting("context.openai_responses_compact", "reactive")
    assert responses_compact_enabled() is True
    assert responses_compact_enabled(SimpleStreamOptions(responses_compact=False)) is False

    monkeypatch.setenv("OPENPROGRAM_OPENAI_RESPONSES_COMPACT", "off")
    assert responses_compact_enabled() is False
    assert responses_compact_enabled(SimpleStreamOptions(responses_compact=True)) is True

    monkeypatch.setenv("OPENPROGRAM_OPENAI_RESPONSES_COMPACT", "reactive")
    assert responses_compact_enabled() is True


def test_request_compactor_uses_responses_compact_when_opted_in_and_caches_projection(monkeypatch):
    """When reactive fast-path is enabled on a first-party OpenAI Responses
    model, RequestCompactor uses ``/responses/compact`` without calling the
    text summarizer, caches the compacted projection across append-only turns,
    and leaves raw history untouched."""
    model = _small_openai_model()
    posts: list[tuple[str, dict]] = []
    text_summaries: list[str] = []

    class _FakeClient:
        async def post(self, url, *, json, headers, timeout):
            posts.append((url, json))
            return NS(
                status_code=200,
                text="",
                json=lambda: {
                    "id": "resp_cmp_fast",
                    "object": "response.compaction",
                    "output": [
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Only analyze."}]},
                        {"type": "compaction", "id": "cmp_1", "encrypted_content": "compact_blob_short"},
                    ],
                    "usage": {"input_tokens": 5_000, "output_tokens": 40},
                },
            )

    monkeypatch.setattr(
        "openprogram.models.providers.shared.responses_ws._responses_http_client",
        lambda *_a, **_k: ("https://api.openai.com/v1", _FakeClient(), {}),
    )
    monkeypatch.setattr("openprogram.models.providers.usage_port.record_message", lambda *_a, **_k: None)

    async def _fail_if_text_summarizer(*_a, **_k):
        text_summaries.append("called")
        raise AssertionError("text summarizer should not run when /responses/compact succeeded")

    monkeypatch.setattr("openprogram.runtime.context.compaction.bounded_summary.summarize_text", _fail_if_text_summarizer)

    user = UserMessage(content="Only analyze.", timestamp=1)
    huge_old = _assistant(model, "Investigation detail 123456789 " * 2500)
    latest = _assistant(model, "Current finding: check failed.")
    raw = Context(system_prompt="Be concise.", messages=[user, huge_old, latest])
    before_json = raw.model_dump_json()

    compactor = RequestCompactor()
    opts = SimpleStreamOptions(api_key="sk-test", max_tokens=512, responses_compact=True)

    prepared1 = asyncio.run(compactor.prepare(raw, model, opts))
    assert len(posts) == 1
    assert posts[0][0] == "https://api.openai.com/v1/responses/compact"
    assert text_summaries == []
    assert raw.model_dump_json() == before_json
    assert prepared1.messages[-1] == latest
    assert any(
        isinstance(m, AssistantMessage)
        and any(isinstance(b, ThinkingContent) and b.redacted for b in m.content)
        for m in prepared1.messages
    )

    # Append-only continuation reuses cached projection with zero extra /responses/compact calls.
    extended = raw.model_copy(update={"messages": [*raw.messages, UserMessage(content="Next step.", timestamp=2)]})
    prepared2 = asyncio.run(compactor.prepare(extended, model, opts))
    assert len(posts) == 1
    assert prepared2.messages[-1].content == "Next step."


def test_request_compactor_falls_back_to_text_summary_on_error_or_non_reducing_compact(monkeypatch):
    """If ``/responses/compact`` returns an error (or fails to reduce tokens),
    RequestCompactor seamlessly falls back to local text summarization without
    failing the turn."""
    model = _small_openai_model()
    summary_calls = 0

    async def _text_summary(*_a, **_k):
        nonlocal summary_calls
        summary_calls += 1
        return "Summary: preserve analysis only; check failed."

    monkeypatch.setattr("openprogram.runtime.context.compaction.bounded_summary.summarize_text", _text_summary)

    # Case 1: endpoint returns HTTP 404 (unsupported) -> falls back & remembers refusal.
    class _NotFoundClient:
        async def post(self, *_a, **_k):
            return NS(status_code=404, text="not found", json=lambda: {"error": {"message": "not found"}})

    monkeypatch.setattr(
        "openprogram.models.providers.shared.responses_ws._responses_http_client",
        lambda *_a, **_k: ("https://api.openai.com/v1", _NotFoundClient(), {}),
    )
    raw = Context(
        system_prompt="sys",
        messages=[
            UserMessage(content="Analyze only.", timestamp=1),
            _assistant(model, "Verbose detail 123456789 " * 2500),
            _assistant(model, "Latest step."),
        ],
    )
    opts = SimpleStreamOptions(api_key="sk-test", max_tokens=512, responses_compact=True)
    prepared = asyncio.run(RequestCompactor().prepare(raw, model, opts))
    assert summary_calls == 1
    assert supports_responses_compact(model) is False
    assert any("Summary: preserve analysis only" in str(m.content) for m in prepared.messages)

    # Case 2: endpoint returns 200 but larger output than input -> rejected, falls back.
    reset_responses_compact_fallback()

    class _BloatedClient:
        async def post(self, *_a, **_k):
            return NS(
                status_code=200,
                text="",
                json=lambda: {
                    "id": "resp_cmp_big",
                    "object": "response.compaction",
                    "output": [
                        {"type": "compaction", "id": "cmp_big", "encrypted_content": "A" * 200_000},
                    ],
                },
            )

    monkeypatch.setattr(
        "openprogram.models.providers.shared.responses_ws._responses_http_client",
        lambda *_a, **_k: ("https://api.openai.com/v1", _BloatedClient(), {}),
    )
    prepared2 = asyncio.run(RequestCompactor().prepare(raw, model, opts))
    assert summary_calls == 2
    assert any("Summary: preserve analysis only" in str(m.content) for m in prepared2.messages)


def test_try_responses_compact_prefix_resolves_async_api_key(monkeypatch):
    model = _small_openai_model()
    seen_keys: list[str] = []

    class _OkClient:
        async def post(self, url, *, json, headers, timeout):
            return NS(
                status_code=200,
                text="",
                json=lambda: {
                    "id": "resp_cmp_key",
                    "object": "response.compaction",
                    "output": [
                        {"type": "compaction", "id": "cmp_k", "encrypted_content": "short"},
                    ],
                },
            )

    def _fake_http(base, key, hdrs):
        seen_keys.append(key)
        return "https://api.openai.com/v1", _OkClient(), {}

    monkeypatch.setattr("openprogram.models.providers.shared.responses_ws._responses_http_client", _fake_http)

    async def _async_key(_provider: str) -> str:
        return "sk-from-callback"

    prefix = [
        UserMessage(content="analyze", timestamp=1),
        _assistant(model, "long content " * 500),
    ]
    res = asyncio.run(
        try_responses_compact_prefix(
            prefix,
            model,
            SimpleStreamOptions(responses_compact=True),
            get_api_key=_async_key,
        )
    )
    assert res is not None
    msgs, result = res
    assert seen_keys == ["sk-from-callback"]
    assert result.response_id == "resp_cmp_key"
    assert len(msgs) == 1
