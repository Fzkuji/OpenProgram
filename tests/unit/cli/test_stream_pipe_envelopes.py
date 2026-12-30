"""Unit tests for ``--input-format stream-json`` CLI parsing and NDJSON envelopes."""
from __future__ import annotations

import io
import json
import sys

import pytest

from openprogram.host._platform import language
from openprogram.interfaces.cli import language as cli_language
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.parser import INPUT_FORMATS, build_parser
from openprogram.interfaces.cli.print_mode.stream_pipe import (
    PipeInputError,
    PipeWriter,
    parse_pipe_line,
)


def test_parser_accepts_input_format_on_root_and_tui() -> None:
    parser = build_parser()
    assert INPUT_FORMATS == ("text", "stream-json")

    args = parser.parse_args(["-p", "--input-format", "stream-json", "--standalone"])
    assert args.print_prompt == "-"
    assert args.input_format == "stream-json"
    assert args.standalone is True

    args_tui = parser.parse_args(["tui", "-p", "--input-format", "stream-json"])
    assert args_tui.print_prompt == "-"
    assert args_tui.input_format == "stream-json"

    args_text = parser.parse_args(["-p", "hello", "--input-format", "text"])
    assert args_text.print_prompt == "hello"
    assert args_text.input_format == "text"

    with pytest.raises(SystemExit) as exited:
        parser.parse_args(["-p", "--input-format", "yaml"])
    assert exited.value.code == 2


def test_cli_language_forces_english_for_input_format_stream_json(monkeypatch) -> None:
    class _TTY(io.StringIO):
        encoding = "utf-8"

        def isatty(self) -> bool:
            return True

    monkeypatch.setenv("OPENPROGRAM_LANG", "zh")
    monkeypatch.setattr(language, "_process", "")
    monkeypatch.setattr(terminal, "is_tty", lambda stream: getattr(stream, "isatty", lambda: False)())
    monkeypatch.setattr(sys, "stdout", _TTY())

    cli_language.begin(["-p", "--input-format", "stream-json"])
    assert language.current() == "en"


def test_parse_pipe_line_blank_returns_none() -> None:
    assert parse_pipe_line("") is None
    assert parse_pipe_line("   \r\n") is None


def test_parse_pipe_line_user_message_variants_and_overrides() -> None:
    env1 = parse_pipe_line(json.dumps({
        "type": "user_message",
        "text": "hello world",
        "request_id": "req-1",
        "model": "openai/gpt-5-mini",
        "effort": "high",
        "permission_mode": "bypass",
        "no_web": True,
        "max_turns": 4,
        "max_budget_usd": 0.5,
        "fallback_models": ["anthropic/claude-haiku-4-5"],
        "allowed_tools": ["read", "grep"],
        "disallowed_tools": ["bash"],
        "append_system_prompt": "Be concise.",
    }))
    assert env1 is not None
    assert env1.kind == "user_message"
    assert env1.text == "hello world"
    assert env1.request_id == "req-1"
    assert env1.options["model"] == "openai/gpt-5-mini"
    assert env1.options["effort"] == "high"
    assert env1.options["permission_mode"] == "bypass"
    assert env1.options["no_web"] is True
    assert env1.options["max_turns"] == 4
    assert env1.options["max_budget_usd"] == pytest.approx(0.5)
    assert env1.options["fallback_models"] == ["anthropic/claude-haiku-4-5"]
    assert env1.options["allowed_tools"] == ["read", "grep"]
    assert env1.options["disallowed_tools"] == ["bash"]
    assert env1.options["append_system_prompt"] == "Be concise."

    # Claude-style "user" envelope with nested message.content
    env2 = parse_pipe_line(json.dumps({
        "type": "user",
        "id": "u-2",
        "message": {"role": "user", "content": [{"type": "text", "text": "part A "}, {"type": "text", "text": "part B"}]},
    }))
    assert env2 is not None
    assert env2.kind == "user_message"
    assert env2.text == "part A part B"
    assert env2.request_id == "u-2"


def test_parse_pipe_line_cancel_and_shutdown() -> None:
    cancel = parse_pipe_line(json.dumps({"type": "cancel", "request_id": "c-1", "execution_id": "exec-9"}))
    assert cancel is not None
    assert cancel.kind == "cancel"
    assert cancel.request_id == "c-1"
    assert cancel.execution_id == "exec-9"

    shutdown = parse_pipe_line(json.dumps({"type": "shutdown", "request_id": "s-1", "force": True}))
    assert shutdown is not None
    assert shutdown.kind == "shutdown"
    assert shutdown.request_id == "s-1"
    assert shutdown.force is True


@pytest.mark.parametrize(
    ("raw", "expected_code"),
    [
        ("{bad json", "invalid_json"),
        ("[1, 2, 3]", "invalid_envelope"),
        ('{"text": "missing type"}', "unknown_type"),
        ('{"type": "ping"}', "unknown_type"),
        ('{"type": "user_message", "text": "   "}', "empty_message"),
        ('{"type": "user_message", "text": "hi", "max_turns": 0}', "invalid_options"),
        ('{"type": "user_message", "text": "hi", "model": "badmodel"}', "invalid_options"),
        ('{"type": "user_message", "text": "hi", "allowed_tools": 123}', "invalid_options"),
        ('{"type": "user_message", "text": "hi", "fallback_models": 456}', "invalid_options"),
        ('{"type": "user_message", "text": "hi", "disallowed_tools": {"a": 1}}', "invalid_options"),
        ('{"type": "user_message", "text": "hi", "allowed_tools": ["read", 123]}', "invalid_options"),
        ('{"type": "user_message", "text": "hi", "model": 123}', "invalid_options"),
    ],
)
def test_parse_pipe_line_errors(raw: str, expected_code: str) -> None:
    with pytest.raises(PipeInputError) as exc_info:
        parse_pipe_line(raw)
    assert exc_info.value.code == expected_code


def test_pipe_writer_emits_monotonic_ndjson_seq() -> None:
    buf = io.StringIO()
    writer = PipeWriter(buf)
    assert writer.write("init", {"session_id": "s1"}, "e1") == 1
    assert writer.write("result", {"reply": "ok"}, "e1") == 2
    assert writer.write("shutdown_ack", {"turns": 1}) == 3

    lines = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert [row["seq"] for row in lines] == [1, 2, 3]
    assert all(row["schema_version"] == 1 for row in lines)
    assert [row["type"] for row in lines] == ["init", "result", "shutdown_ack"]
