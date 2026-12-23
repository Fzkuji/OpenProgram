"""Compacting on an OpenAI API-key model stores a summary that can be read.

``POST /responses/compact`` returns the user's messages plus one encrypted
``compaction`` item, so its readable text holds none of the assistant's work.
The summary comes from the text summarizer, as it does on every provider.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from openprogram.models.providers.types import AssistantMessage, Model, SimpleStreamOptions, TextContent, UserMessage
from openprogram.runtime.context.compaction.prompts import SUMMARY_SECTIONS, missing_sections
from openprogram.runtime.context.compaction.request import RequestCompactor
from openprogram.runtime.context.engine import DefaultContextEngine
from openprogram.state.store.session.session_store import SessionStore

MODEL = Model(id="gpt-5", name="gpt-5", api="openai-responses", provider="openai",
              base_url="https://api.openai.com/v1", context_window=200_000, max_tokens=8_000)
SECTIONED = "\n".join(f"## {name}\ndecision kept" for name in SUMMARY_SECTIONS)


class _CompactEndpoint:
    """The documented reply: the retained user message and one sealed item."""

    def __init__(self):
        self.posts = []
        self.summarized = []  # what the text summarizer was given to read

    async def post(self, url, **_kwargs):
        self.posts.append(url)
        payload = {"object": "response.compaction", "output": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "request 0"}]},
            {"type": "compaction", "id": "cmp_1", "encrypted_content": "sealed"},
        ]}
        return SimpleNamespace(status_code=200, text="", json=lambda: payload)


def _fake_provider(monkeypatch):
    endpoint = _CompactEndpoint()
    monkeypatch.setattr(
        "openprogram.models.providers.shared.responses_ws._responses_http_client",
        lambda *_a, **_k: ("https://api.openai.com/v1", endpoint, {}))
    monkeypatch.setattr("openprogram.models.auth.resolver.resolve_api_key_sync", lambda *_a, **_k: "test-key")

    async def reply(model, context, *_args, **_kwargs):
        endpoint.summarized.append(context.messages[0].content[0].text)
        return AssistantMessage(content=[TextContent(text=SECTIONED)], api=model.api,
                                provider=model.provider, model=model.id, timestamp=0)

    monkeypatch.setattr("openprogram.runtime.context.compaction.bounded_summary.summary_reply", reply)
    return endpoint


def test_the_stored_summary_has_every_section(tmp_path, monkeypatch):
    endpoint = _fake_provider(monkeypatch)
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    store.create_session("c", "main")
    previous = None
    for i in range(6):
        store.append_message("c", {"id": f"u{i}", "role": "user", "predecessor": previous,
                                   "content": f"request {i} " + "detail " * 400})
        store.append_message("c", {"id": f"a{i}", "role": "assistant", "predecessor": f"u{i}",
                                   "content": f"answer {i} " + "finding " * 400, "status": "done"})
        previous = f"a{i}"
    store.set_head("c", previous)
    try:
        result = asyncio.run(DefaultContextEngine().compact(
            agent=None, session_id="c", model=MODEL, user_initiated=True, keep_recent_tokens=10))
    finally:
        store.close()
    assert result.summary_id
    assert missing_sections(result.summary_text) == []
    assert endpoint.posts == []
    # Everything the summary replaces was read, each user message included.
    covered = result.summarised_count // 2
    assert covered >= 4
    for i in range(covered):
        assert f"request {i} " in endpoint.summarized[0]
        assert f"answer {i} " in endpoint.summarized[0]


def test_a_request_checkpoint_is_written_from_the_text(monkeypatch):
    endpoint = _fake_provider(monkeypatch)
    prefix = [
        UserMessage(content=[TextContent(text="request")], timestamp=0),
        AssistantMessage(content=[TextContent(text="work")], api=MODEL.api, provider=MODEL.provider,
                         model=MODEL.id, timestamp=0),
    ]
    retained, _rest = asyncio.run(RequestCompactor()._summarized(
        prefix, 2, MODEL, SimpleStreamOptions(api_key="test-key"), None))
    assert SECTIONED in retained[-1].content[0].text
    assert endpoint.posts == []
