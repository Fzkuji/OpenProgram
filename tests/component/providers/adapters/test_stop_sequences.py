"""A request's stop sequences reach each provider that takes them, in its own
field, and are left out where the API refuses them (xAI's)."""
import asyncio
from types import SimpleNamespace

from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.adapters.google.google import _build_config
from openprogram.models.providers.adapters.google_gemini_cli.google_gemini_cli import _build_request_body
from openprogram.models.providers.adapters.openai_completions import openai_completions
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions
from tests.support.request_wire import sdk_body


def _model(api: str, provider: str, base_url: str, model_id: str = "m") -> Model:
    return Model(id=model_id, name=model_id, api=api, provider=provider, base_url=base_url)


def _completions_params(monkeypatch, base_url: str, stop) -> dict:
    captured: dict = {}

    class Empty:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def __aiter__(self):
            async def one():
                yield SimpleNamespace(usage=None, choices=[SimpleNamespace(
                    delta=SimpleNamespace(reasoning_content=None, reasoning=None, content=None, tool_calls=None),
                    finish_reason="stop")])
            return one()

    class Completions:
        async def create(self, **params):
            captured.update(sdk_body(params))
            return Empty()

    class Client:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=Completions())

    monkeypatch.setattr(openai_completions._openai, "AsyncOpenAI", Client)

    async def consume():
        return [e async for e in openai_completions.stream_simple(
            _model("openai-completions", "openai", base_url), Context(),
            SimpleStreamOptions(api_key="k", stop=stop))]
    asyncio.run(consume())
    return captured


def test_chat_completions_sends_stop_but_not_to_xai(monkeypatch) -> None:
    assert _completions_params(monkeypatch, "https://api.openai.com/v1", ["END", "###"])["stop"] == ["END", "###"]
    assert "stop" not in _completions_params(monkeypatch, "https://api.x.ai/v1", ["END"])
    assert "stop" not in _completions_params(monkeypatch, "https://api.openai.com/v1", None)


def test_anthropic_sends_stop_sequences(monkeypatch) -> None:
    captured: dict = {}

    class Captured(Exception):
        pass

    def on_payload(params, model):
        captured.update(sdk_body(params))
        raise Captured

    monkeypatch.setattr(anthropic, "_build_client", lambda *args, **kwargs: (object(), False))

    async def consume():
        async for _ in anthropic.stream_simple(
                _model("anthropic-messages", "anthropic", "https://api.anthropic.com", "claude-sonnet-4-6"),
                Context(), SimpleStreamOptions(api_key="k", stop=["\n\nHuman:"], on_payload=on_payload)):
            pass
    try:
        asyncio.run(consume())
    except Captured:
        pass
    assert captured["stop_sequences"] == ["\n\nHuman:"]


def test_gemini_sends_stop_sequences() -> None:
    model = _model("google-generative-ai", "google", "https://generativelanguage.googleapis.com/v1beta", "gemini-x")
    wire = _build_config(model, Context(), SimpleStreamOptions(stop=["END"])).model_dump(exclude_none=True,
                                                                                          by_alias=True)
    assert wire["stopSequences"] == ["END"]
    plain = _build_config(model, Context(), SimpleStreamOptions()).model_dump(exclude_none=True, by_alias=True)
    assert "stopSequences" not in plain
    cli = _build_request_body(model, Context(), {"stop": ["END"]}, [], "project")
    assert cli["request"]["generationConfig"]["stopSequences"] == ["END"]
