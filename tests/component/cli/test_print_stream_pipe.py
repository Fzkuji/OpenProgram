"""Component tests for bidirectional ``--input-format stream-json`` headless pipe."""
from __future__ import annotations

import asyncio
import io
import json
import os
import threading
import time

import pytest

from openprogram.interfaces.cli import application as cli_app
from openprogram.interfaces.cli.print_mode import stream_pipe, worker_turn
from openprogram.models.providers.catalog import api_registry
from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    Model,
    ModelCost,
    TextContent,
    Usage,
)
from tests.component.cli.test_oneshot_via_worker import _ack, _response, fake_worker
from tests.component.cli.test_print_turn import API, MODEL, MODEL_ID, PROVIDER, provider  # noqa: F401


class _MultiTurnProvider:
    """Fake streaming provider recording conversation history across turns."""

    def __init__(
        self,
        *,
        block_on_text: str | None = None,
        entered: threading.Event | None = None,
        release: threading.Event | None = None,
    ) -> None:
        self.block_on_text = block_on_text
        self.entered = entered
        self.release = release
        self.seen_histories: list[list[str]] = []

    def stream(self, model, context, options=None):
        return self.stream_simple(model, context, options)

    async def stream_simple(self, model, context, options=None):
        user_texts = [
            msg.content if isinstance(msg.content, str) else "".join(
                getattr(b, "text", "") or "" for b in (msg.content or ())
            )
            for msg in (context.messages or ())
            if getattr(msg, "role", None) == "user" and not getattr(msg, "synthetic_note", False)
        ]
        self.seen_histories.append(user_texts)
        latest = user_texts[-1] if user_texts else ""
        # Runtime prepends date/tool-availability notices before the user line in turn 1.
        short_latest = latest.splitlines()[-1].strip() if latest else ""

        msg = AssistantMessage(
            content=[],
            api=model.api,
            provider=model.provider,
            model=model.id,
            stop_reason="stop",
            timestamp=0,
            usage=Usage(input=40, output=10, total_tokens=50, tokens_reported=True),
        )
        yield EventStart(partial=msg)

        if self.block_on_text and self.block_on_text in latest:
            if self.entered is not None:
                self.entered.set()
            signal = getattr(options, "signal", None)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if signal is not None and callable(getattr(signal, "is_set", None)) and signal.is_set():
                    aborted = msg.model_copy(update={"stop_reason": "aborted"})
                    yield EventDone(reason="stop", message=aborted)
                    return
                if self.release is not None and self.release.is_set():
                    break
                await asyncio.sleep(0.02)

        reply = f"echo({len(user_texts)}): {short_latest}"
        text_block = TextContent(text=reply)
        msg.content = [text_block]
        yield EventTextStart(content_index=0, partial=msg)
        yield EventTextDelta(content_index=0, delta=reply, partial=msg)
        yield EventTextEnd(content_index=0, content=reply, partial=msg)
        yield EventDone(reason="stop", message=msg)


def _install_provider(monkeypatch: pytest.MonkeyPatch, fake: _MultiTurnProvider) -> None:
    monkeypatch.setitem(api_registry._registry, API, fake)
    monkeypatch.setitem(
        ENABLED_MODELS,
        MODEL,
        Model(
            id=MODEL_ID,
            name=MODEL_ID,
            api=API,
            provider=PROVIDER,
            base_url="http://stream-pipe.invalid",
            cost=ModelCost(input=1.0, output=2.0, cache_read=0.1, cache_write=0.0, source="configured"),
        ),
    )


def test_standalone_multi_turn_pipe_eof_and_malformed_json(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider(0)
    fake = _MultiTurnProvider()
    _install_provider(monkeypatch, fake)

    # --standalone must NEVER call resolve_worker()
    def _boom():
        raise AssertionError("resolve_worker should not be called in --standalone mode")

    monkeypatch.setattr(worker_turn, "resolve_worker", _boom)

    stdin_payload = "\n".join([
        json.dumps({"type": "user_message", "text": "first question", "request_id": "r1"}),
        "{not valid json",
        json.dumps({"type": "unknown_kind", "request_id": "r-bad"}),
        json.dumps({"type": "user_message", "text": "   ", "request_id": "r-empty"}),
        json.dumps({"type": "user_message", "text": "second question", "request_id": "r2"}),
    ]) + "\n"

    out = io.StringIO()
    code = stream_pipe.run_stream_pipe(
        standalone=True,
        model=MODEL,
        include_partial_messages=True,
        stdin=io.StringIO(stdin_payload),
        stdout=out,
    )
    assert code == 0

    events = [json.loads(line) for line in out.getvalue().splitlines()]
    # Strictly monotonic seq with no holes across input_error + multiple turns.
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))

    input_errors = [e for e in events if e["type"] == "input_error"]
    assert {e["data"]["code"] for e in input_errors} == {"invalid_json", "unknown_type", "empty_message"}

    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 2
    assert results[0]["data"]["ended"] == "completed"
    assert results[0]["data"]["request_id"] == "r1"
    assert results[0]["data"]["turn_index"] == 1
    assert "first question" in results[0]["data"]["reply"]

    assert results[1]["data"]["ended"] == "completed"
    assert results[1]["data"]["request_id"] == "r2"
    assert results[1]["data"]["turn_index"] == 2
    assert "second question" in results[1]["data"]["reply"]
    # Same persistent session across both turns; turn 2 sees turn 1's message.
    assert results[0]["data"]["session_id"] == results[1]["data"]["session_id"]
    assert len(fake.seen_histories) == 2
    assert any("first question" in m for m in fake.seen_histories[0])
    assert any("first question" in m for m in fake.seen_histories[1])
    assert any("second question" in m for m in fake.seen_histories[1])

    # Partial deltas were emitted because include_partial_messages=True.
    assert any(e["type"] == "text_delta" for e in events)


def test_standalone_pipe_shutdown_and_idle_cancel(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider(0)
    fake = _MultiTurnProvider()
    _install_provider(monkeypatch, fake)

    stdin_payload = "\n".join([
        json.dumps({"type": "cancel", "request_id": "c-idle"}),
        json.dumps({"type": "user_message", "text": "only turn", "request_id": "r1"}),
        json.dumps({"type": "shutdown", "request_id": "s1"}),
        json.dumps({"type": "user_message", "text": "ignored after shutdown", "request_id": "r2"}),
    ]) + "\n"

    out = io.StringIO()
    code = stream_pipe.run_stream_pipe(
        standalone=True,
        model=MODEL,
        stdin=io.StringIO(stdin_payload),
        stdout=out,
    )
    assert code == 0

    events = [json.loads(line) for line in out.getvalue().splitlines()]
    cancel_acks = [e for e in events if e["type"] == "cancel_ack"]
    assert len(cancel_acks) == 1
    assert cancel_acks[0]["data"]["status"] == "idle"
    assert cancel_acks[0]["data"]["request_id"] == "c-idle"

    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 1
    assert "only turn" in results[0]["data"]["reply"]

    shutdowns = [e for e in events if e["type"] == "shutdown_ack"]
    assert len(shutdowns) == 1
    assert shutdowns[0]["data"]["turns"] == 1
    assert shutdowns[0]["data"]["request_id"] == "s1"


def test_standalone_pipe_mid_turn_cancel_then_continues_next_turn(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider(0)
    entered = threading.Event()
    fake = _MultiTurnProvider(block_on_text="slow turn", entered=entered)
    _install_provider(monkeypatch, fake)

    r_fd, w_fd = os.pipe()
    in_file = os.fdopen(r_fd, "r", encoding="utf-8", buffering=1)
    writer_file = os.fdopen(w_fd, "w", encoding="utf-8", buffering=1)
    out = io.StringIO()

    result_box: dict[str, int] = {}

    def _run() -> None:
        result_box["code"] = stream_pipe.run_stream_pipe(
            standalone=True,
            model=MODEL,
            stdin=in_file,
            stdout=out,
        )

    runner = threading.Thread(target=_run, daemon=True)
    runner.start()
    try:
        writer_file.write(json.dumps({"type": "user_message", "text": "slow turn", "request_id": "t1"}) + "\n")
        writer_file.flush()
        assert entered.wait(timeout=4.0), "turn 1 never started streaming"

        writer_file.write(json.dumps({"type": "cancel", "request_id": "c1"}) + "\n")
        writer_file.flush()

        # Wait briefly for turn 1's cancelled result, then send turn 2 and shutdown.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            lines = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
            if any(ev["type"] == "result" and ev["data"].get("request_id") == "t1" for ev in lines):
                break
            time.sleep(0.02)

        writer_file.write(json.dumps({"type": "user_message", "text": "after cancel", "request_id": "t2"}) + "\n")
        writer_file.write(json.dumps({"type": "shutdown", "request_id": "s1"}) + "\n")
        writer_file.flush()
        writer_file.close()
        runner.join(timeout=8.0)
        assert not runner.is_alive(), "pipe runner did not exit after shutdown"
    finally:
        if not writer_file.closed:
            writer_file.close()
        if not in_file.closed:
            in_file.close()

    assert result_box.get("code") == 0
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    cancel_acks = [e for e in events if e["type"] == "cancel_ack"]
    assert cancel_acks and cancel_acks[0]["data"]["status"] == "cancelling"

    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 2
    assert results[0]["data"]["request_id"] == "t1"
    assert results[0]["data"]["ended"] == "cancelled"
    assert results[1]["data"]["request_id"] == "t2"
    assert results[1]["data"]["ended"] == "completed"
    assert "after cancel" in results[1]["data"]["reply"]


def test_worker_mode_multi_turn_stream_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    def script(connection, command):
        _ack(connection, command)
        _response(
            connection,
            command["session_id"],
            type="stream_event",
            event={"type": "text_delta", "delta": f"chunk:{command['text']}"},
            msg_id="u1",
            assistant_msg_id="a1",
        )
        _response(
            connection,
            command["session_id"],
            type="result",
            content=f"worker:{command['text']}",
            msg_id="u1",
            assistant_msg_id="a1",
        )

    stdin_payload = "\n".join([
        json.dumps({"type": "user_message", "text": "alpha", "request_id": "w1"}),
        json.dumps({"type": "user_message", "text": "beta", "request_id": "w2"}),
        json.dumps({"type": "shutdown", "request_id": "ws"}),
    ]) + "\n"
    out = io.StringIO()

    with fake_worker(script, capabilities=("turn_overrides", "no_web", "turn_print_controls")) as (endpoint, seen):
        monkeypatch.setattr(worker_turn, "resolve_worker", lambda: endpoint)
        code = stream_pipe.run_stream_pipe(
            standalone=False,
            include_partial_messages=True,
            stdin=io.StringIO(stdin_payload),
            stdout=out,
        )

    assert code == 0
    assert len(seen["commands"]) == 2
    assert seen["commands"][0]["session_id"] == seen["commands"][1]["session_id"]
    assert [c["text"] for c in seen["commands"]] == ["alpha", "beta"]

    events = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 2
    assert [r["data"]["reply"] for r in results] == ["worker:alpha", "worker:beta"]
    assert [r["data"]["transport"] for r in results] == ["worker", "worker"]
    assert any(e["type"] == "shutdown_ack" and e["data"]["turns"] == 2 for e in events)


def test_cli_validation_rejects_incompatible_input_format_combinations(monkeypatch, capsys) -> None:
    monkeypatch.setattr("sys.argv", ["openprogram", "--input-format", "stream-json"])
    with pytest.raises(SystemExit) as exited:
        cli_app.main()
    assert exited.value.code == 2
    assert "--input-format requires --print" in capsys.readouterr().err

    monkeypatch.setattr("sys.argv", ["openprogram", "-p", "--input-format", "stream-json", "--output-format", "text"])
    with pytest.raises(SystemExit) as exited2:
        cli_app.main()
    assert exited2.value.code == 2
    assert "--output-format stream-json" in capsys.readouterr().err


def test_standalone_pipe_invalid_option_types_never_deadlock(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider(0)
    fake = _MultiTurnProvider()
    _install_provider(monkeypatch, fake)

    stdin_payload = "\n".join([
        json.dumps({"type": "user_message", "text": "hi", "allowed_tools": 123, "request_id": "bad1"}),
        json.dumps({"type": "user_message", "text": "hi", "fallback_models": 456, "request_id": "bad2"}),
        json.dumps({"type": "user_message", "text": "hi", "disallowed_tools": {"a": 1}, "request_id": "bad3"}),
        json.dumps({"type": "user_message", "text": "still alive", "request_id": "ok1"}),
    ]) + "\n"

    out = io.StringIO()
    code = stream_pipe.run_stream_pipe(
        standalone=True,
        model=MODEL,
        stdin=io.StringIO(stdin_payload),
        stdout=out,
    )
    assert code == 0

    events = [json.loads(line) for line in out.getvalue().splitlines()]
    errs = [e for e in events if e["type"] == "input_error"]
    assert len(errs) == 3
    assert all(e["data"]["code"] == "invalid_options" for e in errs)
    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 1
    assert results[0]["data"]["request_id"] == "ok1"
    assert results[0]["data"]["ended"] == "completed"


def test_standalone_pipe_force_shutdown_skips_queued_turns(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider(0)
    entered = threading.Event()
    fake = _MultiTurnProvider(block_on_text="turn1", entered=entered)
    _install_provider(monkeypatch, fake)

    r_fd, w_fd = os.pipe()
    in_file = os.fdopen(r_fd, "r", encoding="utf-8", buffering=1)
    writer_file = os.fdopen(w_fd, "w", encoding="utf-8", buffering=1)
    out = io.StringIO()
    result_box: dict[str, int] = {}

    def _run() -> None:
        result_box["code"] = stream_pipe.run_stream_pipe(
            standalone=True,
            model=MODEL,
            stdin=in_file,
            stdout=out,
        )

    runner = threading.Thread(target=_run, daemon=True)
    runner.start()
    try:
        writer_file.write(json.dumps({"type": "user_message", "text": "turn1", "request_id": "t1"}) + "\n")
        writer_file.flush()
        assert entered.wait(timeout=4.0)
        # Queue turn2 followed immediately by force shutdown while turn1 is active.
        writer_file.write(json.dumps({"type": "user_message", "text": "turn2", "request_id": "t2"}) + "\n")
        writer_file.write(json.dumps({"type": "shutdown", "force": True, "request_id": "s-force"}) + "\n")
        writer_file.flush()
        writer_file.close()
        runner.join(timeout=8.0)
        assert not runner.is_alive()
    finally:
        if not writer_file.closed:
            writer_file.close()
        if not in_file.closed:
            in_file.close()

    assert result_box.get("code") == 0
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    results = [e for e in events if e["type"] == "result"]
    assert [r["data"]["request_id"] for r in results] == ["t1"]
    assert results[0]["data"]["ended"] == "cancelled"
    assert len(fake.seen_histories) == 1
    assert any(e["type"] == "shutdown_ack" and e["data"].get("request_id") == "s-force" for e in events)
