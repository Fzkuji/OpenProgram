"""Unit tests for Google Vertex AI metadata, routing, and SDK client configuration."""
from __future__ import annotations

import asyncio

from openprogram.models.providers.catalog import enabled_models as em
from openprogram.models.providers.catalog import metadata as cat
from openprogram.models.providers.settings import storage as st
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage


def test_google_vertex_defaults_to_google_generative_ai_and_v1beta1(monkeypatch):
    monkeypatch.setattr(cat, "_models_dev_info", lambda _pid: {})
    assert cat.default_api_for("google-vertex") == "google-generative-ai"
    assert cat.provider_endpoints("google-vertex")["default"]["base_url"] == "https://aiplatform.googleapis.com/v1beta1"
    assert st._resolve_base_url("google-vertex") == "https://aiplatform.googleapis.com/v1beta1"


def test_build_model_from_row_heals_legacy_google_vertex_wire():
    ep = cat.provider_endpoints("google-vertex")
    model = em._build_model_from_row(
        {"id": "gemini-3.5-flash-lite", "name": "Gemini 3.5 Flash Lite", "api": "openai-completions"},
        "google-vertex",
        ep,
    )
    assert model.api == "google-generative-ai"
    assert model.base_url == "https://aiplatform.googleapis.com/v1beta1"


def test_fetch_and_normalize_skips_openai_compat_for_google_vertex(monkeypatch):
    from openprogram.models import listing
    from openprogram.models.listing import fetchers as f

    called = {"compat": 0}
    monkeypatch.setattr(
        f,
        "_fetch_openai_compat",
        lambda *_a, **_kw: called.__setitem__("compat", called["compat"] + 1),
    )
    res = listing.fetchers.fetch_and_normalize("google-vertex")
    assert "error" in res
    assert called["compat"] == 0


def test_google_adapter_configures_vertexai_client_and_keeps_ai_studio_separate(monkeypatch):
    from google import genai
    from google.genai import types
    from openprogram.models.providers.adapters.google import google as adapter

    captured: list[dict] = []

    async def _finished():
        yield types.GenerateContentResponse(candidates=[types.Candidate(finish_reason="STOP")])

    class _FakeModels:
        async def generate_content_stream(self, **_kwargs):
            return _finished()

    class _FakeAio:
        models = _FakeModels()

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)
            self.aio = _FakeAio()

    monkeypatch.setattr(genai, "Client", _FakeClient)
    ctx = Context(messages=[UserMessage(role="user", content="hi", timestamp=0)])

    async def _run():
        # 1. Vertex Express Mode API key
        vertex_model = Model(
            id="gemini-3.5-flash-lite",
            name="Gemini 3.5 Flash Lite",
            api="google-generative-ai",
            provider="google-vertex",
            base_url="https://aiplatform.googleapis.com/v1beta1",
        )
        events = [ev async for ev in adapter.stream_simple(vertex_model, ctx, SimpleStreamOptions(api_key="AQ.test-key"))]
        assert events and events[-1].type == "done"
        assert captured[-1]["vertexai"] is True
        assert captured[-1]["api_key"] == "AQ.test-key"
        assert captured[-1]["http_options"].base_url == "https://aiplatform.googleapis.com"

        # 2. Vertex GCP ADC
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "proj-1")
        monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
        async for _ev in adapter.stream_simple(vertex_model, ctx, SimpleStreamOptions(api_key="<authenticated>")):
            pass
        assert captured[-1]["vertexai"] is True
        assert captured[-1]["project"] == "proj-1"
        assert captured[-1]["location"] == "us-central1"
        assert "api_key" not in captured[-1]
        assert captured[-1]["http_options"].base_url == "https://us-central1-aiplatform.googleapis.com"

        # 3. Google AI Studio keeps non-Vertex client
        studio_model = Model(
            id="gemini-2.5-flash",
            name="Gemini 2.5 Flash",
            api="google-generative-ai",
            provider="google",
            base_url="https://generativelanguage.googleapis.com/v1beta",
        )
        async for _ev in adapter.stream_simple(studio_model, ctx, SimpleStreamOptions(api_key="AIzaTestStudioKey")):
            pass
        assert "vertexai" not in captured[-1]
        assert captured[-1]["api_key"] == "AIzaTestStudioKey"
        assert captured[-1]["http_options"].base_url == "https://generativelanguage.googleapis.com"

    asyncio.run(_run())

