"""Auto-title + after_turn usage + trigger_compaction.

Auto-title: dispatcher stamps a 50-char title from the user's first
message on the first non-empty turn, idempotently. User-set titles
(via /rename) win because we mark _titled=True after the first
auto-stamp.

after_turn feeds provider usage back into the tracker. It does not
emit a UI recommend envelope.

trigger_compaction: explicit user-driven compaction. Persists a
synthesized compactionSummary message + re-parented kept tail,
moves head to the new leaf. Old chain stays in SessionDB but is
off the active branch.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import AsyncGenerator
from unittest.mock import patch

import pytest

from openprogram.runtime.conversation import turn_runtime as D
from openprogram.runtime.agent.turns import request as agent_turn_request
from openprogram.runtime.conversation.turn_runtime import titles as title_module
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.agent.runtime import Runtime
from openprogram.models.providers.types import (
    AssistantMessage,
    AssistantMessageEvent,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    Model,
    TextContent,
    Usage,
)
from openprogram.models.providers.structured_output import (
    JsonSchemaOutput,
    StructuredOutputValidationError,
)


def _stub_model(max_tokens: int = 200_000,
                context_window: int | None = None) -> Model:
    return Model(id="stub", name="stub", api="completion",
                 provider="openai", base_url="https://x",
                 max_tokens=min(4096, max_tokens // 8),
                 context_window=context_window or max_tokens)


def _build_partial(t: str = "") -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=t)] if t else [],
        api="completion", provider="openai", model="stub",
        timestamp=int(time.time() * 1000),
    )


def _build_final(t: str) -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=t)],
        api="completion", provider="openai", model="stub",
        usage=Usage(input=1, output=1), stop_reason="stop",
        timestamp=int(time.time() * 1000),
    )


def make_text_stream(text: str, *, input_tokens: int = 1):
    """Fake stream. ``input_tokens`` controls the synthetic usage on
    the final message — set high to trigger budget-based events that
    care about provider-reported input size."""
    def _final(t: str) -> AssistantMessage:
        return AssistantMessage(
            content=[TextContent(text=t)],
            api="completion", provider="openai", model="stub",
            usage=Usage(input=input_tokens, output=1), stop_reason="stop",
            timestamp=int(time.time() * 1000),
        )
    async def _fn(model, ctx, opts) -> AsyncGenerator[AssistantMessageEvent, None]:
        yield EventStart(partial=_build_partial(""))
        yield EventTextStart(content_index=0, partial=_build_partial(""))
        yield EventTextDelta(content_index=0, delta=text, partial=_build_partial(text))
        yield EventTextEnd(content_index=0, content=text, partial=_build_partial(text))
        yield EventDone(reason="stop", message=_final(text))
    return _fn


@pytest.fixture
def tmp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionDB:
    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    return db


@pytest.fixture(autouse=True)
def stubs(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(D, "_resolve_model",
                        lambda profile, override=None: _stub_model())
    monkeypatch.setattr(D, "_load_agent_profile",
                        lambda agent_id: {"id": agent_id,
                                            "system_prompt": "",
                                            "tools": []})
    monkeypatch.setattr(title_module, "_resolve_model",
                        lambda profile, override=None: _stub_model())
    monkeypatch.setattr(title_module, "_load_agent_profile",
                        lambda agent_id: {"id": agent_id,
                                            "system_prompt": "",
                                            "tools": []})


# ---------------------------------------------------------------------------
# Auto-title
# ---------------------------------------------------------------------------

class _TitleRuntimeSpy:
    def __init__(
        self,
        result=None,
        error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.close_error = close_error
        self.calls: list[dict] = []
        self.system = ""
        self.closed = False

    def exec(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result

    def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


def _install_title_runtime(
    monkeypatch: pytest.MonkeyPatch,
    runtime: _TitleRuntimeSpy,
) -> None:
    monkeypatch.setattr(
        "openprogram.models.providers.streaming.background_llm.background_model",
        lambda: ("openai", "stub"),
    )
    monkeypatch.setattr(
        "openprogram.runtime.agent.runtime.factory.create_runtime",
        lambda **_kwargs: runtime,
    )
    monkeypatch.setattr(
        "openprogram.models.providers.streaming.background_llm.build_background_llm",
        lambda: None,
    )


def test_llm_title_uses_validated_structured_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _TitleRuntimeSpy({"title": "  Title: “正式标题”  "})
    _install_title_runtime(monkeypatch, runtime)

    title = title_module._generate_llm_title("用户内容", "助手内容")

    assert title == "Title: “正式标题”"
    assert runtime.closed is True
    assert len(runtime.calls) == 1
    assert runtime.calls[0]["toolset"] == "none"
    response_format = runtime.calls[0]["response_format"]
    assert isinstance(response_format, JsonSchemaOutput)
    assert response_format.name == "session_title"
    assert response_format.max_validation_retries == 1
    assert response_format.schema == {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 80},
        },
        "required": ["title"],
        "additionalProperties": False,
    }
    prompt = runtime.calls[0]["content"][0]["text"]
    assert "<session>\n用户内容\n\n助手内容\n</session>" in prompt


def test_structured_title_failure_keeps_phase_one_placeholder(
    tmp_db: SessionDB,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _TitleRuntimeSpy(
        error=StructuredOutputValidationError(
            "bad title",
            code="validation_failed",
        ),
    )
    _install_title_runtime(monkeypatch, runtime)
    tmp_db.create_session("c1", "main", title="Existing")

    title_module.fn_form_llm_title(tmp_db, "c1", "Existing")

    assert tmp_db.get_session("c1")["title"] == "Existing"
    assert len(runtime.calls) == 1
    assert runtime.closed is True


def test_llm_title_allows_one_structured_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_calls: list[list[dict]] = []
    factory_calls: list[dict] = []

    def call(content, model="test", response_format=None):
        provider_calls.append(content)
        if len(provider_calls) == 1:
            return '{"title": 7}'
        return '{"title": "修复后的标题"}'

    runtime = Runtime(call=call, model="test")
    monkeypatch.setattr(
        "openprogram.models.providers.streaming.background_llm.background_model",
        lambda: ("openai", "configured-model"),
    )

    def create_runtime(**kwargs):
        factory_calls.append(kwargs)
        return runtime

    monkeypatch.setattr(
        "openprogram.runtime.agent.runtime.factory.create_runtime",
        create_runtime,
    )

    title = title_module._generate_llm_title("用户内容", "助手内容")

    assert title == "修复后的标题"
    assert len(provider_calls) == 2
    assert factory_calls == [{"provider": "openai", "model": "configured-model"}]
    assert runtime._closed is True


@pytest.mark.parametrize("stage", ["setup", "exec", "close"])
def test_llm_title_does_not_log_provider_exception_bodies(
    stage: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = f"SECRET_{stage.upper()}_TITLE"
    runtime = _TitleRuntimeSpy(
        {"title": "safe title"},
        error=RuntimeError(sentinel) if stage == "exec" else None,
        close_error=RuntimeError(sentinel) if stage == "close" else None,
    )
    monkeypatch.setattr(
        "openprogram.models.providers.streaming.background_llm.background_model",
        lambda: ("openai", "stub"),
    )

    def create_runtime(**_kwargs):
        if stage == "setup":
            raise RuntimeError(sentinel)
        return runtime

    monkeypatch.setattr(
        "openprogram.runtime.agent.runtime.factory.create_runtime",
        create_runtime,
    )

    with caplog.at_level(logging.DEBUG, logger=title_module.__name__):
        title = title_module._generate_llm_title("user", "assistant")

    assert title == ("safe title" if stage == "close" else None)
    assert runtime.closed is (stage != "setup")
    assert sentinel not in caplog.text


def test_auto_title_stamps_from_first_user_message(tmp_db: SessionDB) -> None:
    fake = make_text_stream("ack")
    orig = D._run_loop_blocking

    def _w(*, req, history, on_event, cancel_event, **_):
        return orig(req=req, history=history, on_event=on_event,
                    cancel_event=cancel_event, stream_fn=fake)

    with patch.object(D, "_run_loop_blocking", _w):
        D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="c1", user_text="What is the weather?",
                          agent_id="main", source="tui"),
        )

    sess = tmp_db.get_session("c1")
    assert sess["title"] == "What is the weather?"
    # Titled flag set so a future turn doesn't overwrite it
    assert sess["extra_meta"].get("_auto_titled") is True


def test_auto_title_truncates_long_input(tmp_db: SessionDB) -> None:
    fake = make_text_stream("ok")
    orig = D._run_loop_blocking
    long_msg = "x" * 200

    def _w(*, req, history, on_event, cancel_event, **_):
        return orig(req=req, history=history, on_event=on_event,
                    cancel_event=cancel_event, stream_fn=fake)

    with patch.object(D, "_run_loop_blocking", _w):
        D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="c1", user_text=long_msg,
                          agent_id="main", source="tui"),
        )

    sess = tmp_db.get_session("c1")
    assert sess["title"].endswith("…")
    assert len(sess["title"]) == 51  # 50 chars + ellipsis


def test_auto_title_is_idempotent_across_turns(tmp_db: SessionDB) -> None:
    """User explicitly renames after turn 1 → turn 2's user_text must
    NOT overwrite the chosen title. Done by marking _titled=True on
    the first auto-stamp; a /rename action would set _titled=True too."""
    fake = make_text_stream("ok")
    orig = D._run_loop_blocking

    def _w(*, req, history, on_event, cancel_event, **_):
        return orig(req=req, history=history, on_event=on_event,
                    cancel_event=cancel_event, stream_fn=fake)

    with patch.object(D, "_run_loop_blocking", _w):
        D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="c1", user_text="first",
                          agent_id="main", source="tui"),
        )

    # Simulate user rename
    tmp_db.update_session("c1", title="Custom Title", _titled=True)

    with patch.object(D, "_run_loop_blocking", _w):
        D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="c1", user_text="completely different topic",
                          agent_id="main", source="tui"),
        )

    sess = tmp_db.get_session("c1")
    assert sess["title"] == "Custom Title"


def test_auto_title_skips_empty_input(tmp_db: SessionDB) -> None:
    """A turn with empty user_text (e.g. tool-only follow-up) shouldn't
    title the session as empty string."""
    fake = make_text_stream("ok")
    orig = D._run_loop_blocking

    # Pre-create with no title to verify dispatcher doesn't auto-stamp
    tmp_db.create_session("c1", "main")

    def _w(*, req, history, on_event, cancel_event, **_):
        return orig(req=req, history=history, on_event=on_event,
                    cancel_event=cancel_event, stream_fn=fake)

    with patch.object(D, "_run_loop_blocking", _w):
        D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="c1", user_text="   \n  ",  # whitespace only
                          agent_id="main", source="tui"),
        )

    sess = tmp_db.get_session("c1")
    # Title stays whatever the original was (None or default)
    assert sess["extra_meta"].get("_titled") is not True


# ---------------------------------------------------------------------------
# after_turn does not surface a recommend envelope
# ---------------------------------------------------------------------------

def test_after_turn_does_not_emit_compaction_recommended(
    tmp_db: SessionDB, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """High occupancy still feeds usage back without a recommend event."""
    monkeypatch.setattr(D, "_resolve_model",
                        lambda profile, override=None: _stub_model(max_tokens=12000))

    tmp_db.create_session("c1", "main")
    last = None
    for i in range(50):
        mid = f"m{i}"
        tmp_db.append_message("c1", {
            "id": mid, "role": "user" if i % 2 == 0 else "assistant",
            "content": "x" * 200,
            "timestamp": float(i), "predecessor": last,
        })
        last = mid
    tmp_db.set_head("c1", last)

    captured: list[dict] = []
    fake = make_text_stream("ok", input_tokens=10000)
    orig = D._run_loop_blocking

    def _w(*, req, history, on_event, cancel_event, **_):
        return orig(req=req, history=history, on_event=on_event,
                    cancel_event=cancel_event, stream_fn=fake)

    with patch.object(D, "_run_loop_blocking", _w):
        D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="c1", user_text="more",
                          agent_id="main", source="tui"),
            on_event=captured.append,
        )

    recs = [e for e in captured
            if e.get("type") == "chat_response"
            and e["data"].get("type") == "compaction_recommended"]
    assert recs == []


def test_compaction_signal_silent_under_threshold(tmp_db: SessionDB) -> None:
    """Short conversation → no recommend envelope."""
    captured: list[dict] = []
    fake = make_text_stream("ok")
    orig = D._run_loop_blocking

    def _w(*, req, history, on_event, cancel_event, **_):
        return orig(req=req, history=history, on_event=on_event,
                    cancel_event=cancel_event, stream_fn=fake)

    with patch.object(D, "_run_loop_blocking", _w):
        D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="c1", user_text="hi",
                          agent_id="main", source="tui"),
            on_event=captured.append,
        )

    recs = [e for e in captured
            if e.get("type") == "chat_response"
            and e["data"].get("type") == "compaction_recommended"]
    assert recs == []


# ---------------------------------------------------------------------------
# trigger_compaction
# ---------------------------------------------------------------------------

def test_trigger_compaction_inserts_summary_and_keeps_head(
    tmp_db: SessionDB, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User clicks /compact → dispatcher splices a synthesized summary
    node into the DAG without moving head away from the latest message."""
    # Pre-seed a real conversation
    tmp_db.create_session("c1", "main")
    last = None
    for i in range(20):
        mid = f"m{i}"
        tmp_db.append_message("c1", {
            "id": mid, "role": "user" if i % 2 == 0 else "assistant",
            "content": f"turn {i} content " * 20,
            "timestamp": float(i), "predecessor": last,
        })
        last = mid
    tmp_db.set_head("c1", last)
    pre_count = len(tmp_db.get_messages("c1"))

    # Stub the LLM summary call to avoid hitting a real provider
    async def _fake_gen(*args, **kwargs):
        return "compressed summary of earlier discussion"
    monkeypatch.setattr(
        "openprogram.runtime.context.compaction.summarize.Summarizer._llm_summary",
        _fake_gen,
    )

    captured: list[dict] = []
    # keep_recent_tokens=200 → most of the seeded turns get summarized,
    # leaving a small kept tail. Without this, the default 20k-token
    # keep window swallows everything and there's nothing to summarize.
    res = D.trigger_compaction("c1", agent_id="main",
                                 on_event=captured.append,
                                 keep_recent_tokens=200)
    assert res["summary"]
    assert res["summary_id"]

    # SessionDB grew by the spliced summary node while keeping history append-only.
    post_count = len(tmp_db.get_messages("c1"))
    assert post_count > pre_count

    # Mid-chain splice keeps HEAD at the latest message m19.
    sess = tmp_db.get_session("c1")
    assert sess["head_id"] == "m19"

    # Rendered history begins with the spliced compaction summary node.
    from openprogram.runtime.context.compaction.persistence import rendered_history
    rendered = rendered_history(tmp_db, "c1", sess["head_id"])
    assert rendered
    assert rendered[0]["id"] == res["summary_id"]
    assert "compressed summary of earlier discussion" in rendered[0]["content"]
    assert len(rendered) < 20

    # Old messages still findable via get_messages (append-only)
    all_msgs = tmp_db.get_messages("c1")
    old_ids = {m["id"] for m in all_msgs} & {f"m{i}" for i in range(20)}
    assert old_ids == {f"m{i}" for i in range(20)}, "old messages must stay in DB"

    # And one compaction_finished envelope was emitted
    done = [e for e in captured
            if e["data"].get("type") == "compaction_finished"]
    assert len(done) == 1


def test_web_compact_rejects_an_unknown_session(monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.chat import handle_compact

    class EmptyDB:
        def get_session(self, session_id):
            return None

    class FakeWS:
        def __init__(self):
            self.messages = []

        async def send_text(self, payload):
            self.messages.append(json.loads(payload))

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: EmptyDB())
    monkeypatch.setattr(
        server,
        "_get_or_create_session",
        lambda _session_id: pytest.fail("compact must not create an unknown session"),
    )
    ws = FakeWS()

    asyncio.run(handle_compact(ws, {"session_id": "stale-session"}))

    assert len(ws.messages) == 1 and ws.messages[0]["type"] == "chat_response"
    data = ws.messages[0]["data"]
    assert (data["type"], data["session_id"], data["code"], data["content"]) == (
        "error", "stale-session", "unknown_session",
        "compact: unknown session stale-session",
    )
    assert data["msg_id"]


def test_title_supports_provider_without_verified_native_schema(monkeypatch):
    from openprogram.models.providers.structured_output import (
        StructuredOutputCapabilities, negotiate_structured_output,
        parse_and_validate_json,
    )
    model = Model(id='deepseek-flash', name='DeepSeek', provider='deepseek',
                  api='openai-completions', base_url='https://api.deepseek.com')
    class PromptRuntime(_TitleRuntimeSpy):
        def exec(self, **kwargs):
            self.calls.append(kwargs)
            output = kwargs['response_format']
            plan = negotiate_structured_output(model, StructuredOutputCapabilities(), output)
            assert plan.mode == 'prompt'
            assert kwargs['toolset'] == 'none'
            return parse_and_validate_json('{"title":"会话自动命名"}', output)
    runtime = PromptRuntime()
    _install_title_runtime(monkeypatch, runtime)
    assert title_module._generate_llm_title('自动命名功能验收', '已记录') == '会话自动命名'
    assert runtime.closed


def test_trigger_compaction_runs_on_the_model_the_turns_run_on(
    tmp_db: SessionDB, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch with no model of its own follows its Agent or the model the
    person ran last, for /compact exactly as for a reply."""
    tmp_db.create_session("c2", "main")
    last = None
    for i in range(6):
        tmp_db.append_message("c2", {
            "id": f"n{i}", "role": "user" if i % 2 == 0 else "assistant",
            "content": f"turn {i}", "timestamp": float(i), "predecessor": last,
        })
        last = f"n{i}"
    tmp_db.set_head("c2", last)
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.session_model.new_session_chat_model",
        lambda agent_id=None: ("fallback-provider", "fallback-model"),
    )
    seen: list = []

    class _Stop(Exception):
        pass

    def _resolve(profile, override):
        seen.append(override)
        raise _Stop

    monkeypatch.setattr(title_module, "_resolve_model", _resolve)
    with pytest.raises(_Stop):
        D.trigger_compaction("c2", agent_id="main", on_event=lambda event: None)
    assert seen == ["fallback-provider/fallback-model"]
