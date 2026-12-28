"""Memory and fast-path tests for Codex rollouts, live rollout tracking, and Cursor editor listing."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
import zstandard

from openprogram.state.store.session.external_import import codex, codex_live, cursor
from openprogram.state.store.session.external_import.model import Activity


def _write_lines(path: Path, lines: list[bytes | str], mode: str = "wb") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode) as fh:
        for line in lines:
            raw = line if isinstance(line, bytes) else line.encode("utf-8")
            if not raw.endswith(b"\n"):
                raw += b"\n"
            fh.write(raw)


def _dump(record: dict) -> bytes:
    return json.dumps(record, separators=(",", ":")).encode("utf-8")


# -- codex.py -----------------------------------------------------------------------


@pytest.mark.parametrize("compressed", [False, True])
def test_codex_parse_skips_compacted_and_bookkeeping_without_json_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compressed: bool
) -> None:
    huge = "x" * 60_000
    records = [
        {"timestamp": "2026-10-02T09:00:00Z", "ordinal": 0, "type": "session_meta",
         "payload": {"id": "cx-fast", "cwd": "/work/repo"}},
        {"timestamp": "2026-10-02T09:00:01Z", "ordinal": 1, "type": "world_state",
         "payload": {"full": True, "state": {"blob": huge}}},
        {"timestamp": "2026-10-02T09:00:02Z", "ordinal": 2, "type": "turn_context",
         "payload": {"turn_id": "t1", "model": "gpt-test"}},
        {"timestamp": "2026-10-02T09:00:02Z", "ordinal": 3, "type": "event_msg",
         "payload": {"type": "task_started", "turn_id": "t1", "started_at": 100}},
        {"timestamp": "2026-10-02T09:00:03Z", "ordinal": 4, "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "check memory"}]}},
        {"timestamp": "2026-10-02T09:00:04Z", "ordinal": 5, "type": "event_msg",
         "payload": {"type": "item_completed", "turn_id": "t1", "item": {"blob": huge}}},
        {"timestamp": "2026-10-02T09:00:05Z", "ordinal": 6, "type": "event_msg",
         "payload": {"type": "token_count", "info": {"total": 999}}},
        {"timestamp": "2026-10-02T09:00:06Z", "ordinal": 7, "type": "token_usage_record",
         "payload": {"thread_id": "cx-fast", "usage": {"input": 10}}},
        {"timestamp": "2026-10-02T09:00:07Z", "ordinal": 8, "type": "event_msg",
         "payload": {"type": "thread_settings_applied", "thread_settings": {"model": "gpt-test"}}},
        {"timestamp": "2026-10-02T09:00:08Z", "ordinal": 9, "type": "compacted",
         "payload": {"message": "", "replacement_history": [{"blob": huge}]}},
        {"timestamp": "2026-10-02T09:00:09Z", "ordinal": 10, "type": "inter_agent_communication_metadata",
         "payload": {"trigger_turn": False}},
        {"timestamp": "2026-10-02T09:00:10Z", "ordinal": 11, "type": "response_item",
         "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "think"}]}},
        {"timestamp": "2026-10-02T09:00:11Z", "ordinal": 12, "type": "response_item",
         "payload": {"type": "function_call", "call_id": "c1", "name": "exec_command",
                     "arguments": json.dumps({"cmd": "ls"})}},
        {"timestamp": "2026-10-02T09:00:12Z", "ordinal": 13, "type": "response_item",
         "payload": {"type": "function_call_output", "call_id": "c1", "output": "ok"}},
        {"timestamp": "2026-10-02T09:00:13Z", "ordinal": 14, "type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "done"}]}},
        {"timestamp": "2026-10-02T09:00:14Z", "ordinal": 15, "type": "event_msg",
         "payload": {"type": "task_complete", "turn_id": "t1"}},
        {"timestamp": "2026-10-02T09:00:15Z", "ordinal": 16, "type": "event_msg",
         "payload": {"type": "turn_aborted", "turn_id": "t1"}},
    ]
    raw_bytes = b"".join(_dump(r) + b"\n" for r in records)
    if compressed:
        path = tmp_path / "rollout-cx-fast.jsonl.zst"
        path.write_bytes(zstandard.ZstdCompressor().compress(raw_bytes))
    else:
        path = tmp_path / "rollout-cx-fast.jsonl"
        path.write_bytes(raw_bytes)

    parsed_payloads: list[tuple[str | None, str | None]] = []
    real_loads = codex._fast_json.loads

    def spy_loads(raw):
        val = real_loads(raw)
        if isinstance(val, dict) and "type" in val:
            payload = val.get("payload")
            parsed_payloads.append((val.get("type"), payload.get("type") if isinstance(payload, dict) else None))
        return val

    monkeypatch.setattr(codex._fast_json, "loads", spy_loads)
    session = codex.parse(path)

    assert session.source_id == "cx-fast"
    assert session.cwd == "/work/repo"
    assert session.model == "gpt-test"
    assert len(session.turns) == 1
    turn = session.turns[0]
    assert turn.user_text == "check memory"
    assert turn.turn_id == "t1"
    assert turn.blocks[0] == {"type": "thinking", "text": "think"}
    assert [(t.call_id, t.name, t.arguments, t.result) for t in turn.tools()] == [
        ("c1", "exec_command", {"cmd": "ls"}, "ok"),
    ]
    assert turn.reply_text() == "done"

    parsed_kinds = set(parsed_payloads)
    for forbidden in (
        ("compacted", None),
        ("world_state", None),
        ("token_usage_record", None),
        ("inter_agent_communication_metadata", None),
        ("event_msg", "item_completed"),
        ("event_msg", "token_count"),
        ("event_msg", "thread_settings_applied"),
        ("event_msg", "task_complete"),
        ("event_msg", "turn_aborted"),
    ):
        assert forbidden not in parsed_kinds, f"should not have parsed {forbidden}"


def test_codex_parse_unusual_key_orders_and_escapes_fall_back_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: list[bytes] = [
        # payload before type: unusual key order must fall back to full JSON parse
        b'{"payload":{"id":"cx-odd","cwd":"/work/odd"},"type":"session_meta","timestamp":"2026-10-02T09:00:00Z"}',
        # nested payload.type == "compacted" before top-level type must NOT be falsely skipped
        b'{"payload":{"type":"compacted"},"type":"response_item","timestamp":"2026-10-02T09:00:01Z"}',
        # string value containing '"type":"compacted"' must NOT fool the grammar scanner, and payload.type at end
        (b'{"note":"\\"type\\":\\"compacted\\"","type":"response_item","timestamp":"2026-10-02T09:00:02Z",'
         b'"payload":{"role":"user","content":[{"type":"input_text","text":"first turn"}],"type":"message"}}'),
        # event_msg with nested object before payload.type must fall back and perform rollback
        (b'{"type":"event_msg","timestamp":"2026-10-02T09:00:03Z",'
         b'"payload":{"meta":{"nested":true},"type":"thread_rolled_back","num_turns":1}}'),
        # escaped top-level key name for compacted should still be recognized & skipped
        b'{"\\u0074ype":"compacted","payload":{"replacement_history":["' + (b"z" * 10_000) + b'"]}}',
        # pretty-spaced JSON with valid whitespace
        (b'  { "timestamp" : "2026-10-02T09:01:00Z" , "type" : "response_item" , '
         b'"payload" : { "type" : "message" , "role" : "user" , '
         b'"content" : [ { "type" : "input_text" , "text" : "after rollback" } ] } }  '),
        # malformed JSON line must be safely ignored
        b'{"type":"response_item","payload":BROKEN',
        # final line without trailing newline
        (b'{"timestamp":"2026-10-02T09:01:05Z","type":"response_item",'
         b'"payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"kept"}]}}'),
    ]
    path = tmp_path / "rollout-odd.jsonl"
    path.write_bytes(b"\n".join(lines))  # intentionally no final \n

    parsed_raw: list[bytes | str] = []
    real_loads = codex._fast_json.loads

    def spy_loads(raw):
        parsed_raw.append(raw)
        return real_loads(raw)

    monkeypatch.setattr(codex._fast_json, "loads", spy_loads)
    session = codex.parse(path)

    assert session.source_id == "cx-odd"
    assert session.cwd == "/work/odd"
    assert [t.user_text for t in session.turns] == ["after rollback"]
    assert session.turns[0].reply_text() == "kept"
    assert all(b"z" * 1000 not in (r if isinstance(r, bytes) else r.encode()) for r in parsed_raw)


def test_codex_summarize_skips_compacted_before_first_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollout-sum.jsonl"
    _write_lines(path, [
        _dump({"type": "session_meta", "payload": {"id": "s-sum", "cwd": "/work/s"}}),
        _dump({"type": "compacted", "payload": {"replacement_history": ["a" * 50_000]}}),
        _dump({"type": "event_msg", "payload": {"type": "item_completed", "blob": "b" * 50_000}}),
        _dump({"type": "response_item", "timestamp": "2026-10-02T09:00:05Z",
               "payload": {"type": "message", "role": "user",
                           "content": [{"type": "input_text", "text": "hello summary"}]}}),
    ])

    real_loads = codex._fast_json.loads
    seen_types: list[str | None] = []

    def spy_loads(raw):
        val = real_loads(raw)
        if isinstance(val, dict):
            seen_types.append(val.get("type"))
        return val

    monkeypatch.setattr(codex._fast_json, "loads", spy_loads)
    cand = codex.summarize(path)
    assert cand is not None
    assert cand.source_id == "s-sum"
    assert cand.title == "hello summary"
    assert "compacted" not in seen_types
    assert "event_msg" not in seen_types


# -- codex_live.py ------------------------------------------------------------------


def test_codex_live_activity_skips_ignored_and_avoids_parsing_large_tool_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollout-live.jsonl"
    live = codex_live.LiveRollouts()
    huge_enc = "gAAAA" + ("A" * 6000)
    huge_payload = "line with \\\"quotes\\\" and data\n" * 4000

    parsed_lines: list[bytes] = []
    real_loads = codex_live._fast_json.loads

    def spy_loads(raw):
        if isinstance(raw, (bytes, bytearray)) and len(raw) > 20:
            parsed_lines.append(bytes(raw))
        return real_loads(raw)

    monkeypatch.setattr(codex_live._fast_json, "loads", spy_loads)
    monkeypatch.setattr(codex._fast_json, "loads", spy_loads)

    _write_lines(path, [
        _dump({"timestamp": "2026-10-02T09:00:00Z", "ordinal": 0, "type": "session_meta",
               "payload": {"id": "live-1", "cwd": "/work"}}),
        _dump({"timestamp": "2026-10-02T09:00:01Z", "ordinal": 1, "type": "compacted",
               "payload": {"replacement_history": [huge_payload]}}),
        _dump({"timestamp": "2026-10-02T09:00:02Z", "ordinal": 2, "type": "event_msg",
               "payload": {"type": "task_started", "turn_id": "t1", "started_at": 100}}),
        _dump({"timestamp": "2026-10-02T09:00:03Z", "ordinal": 3, "type": "response_item",
               "payload": {"type": "message", "role": "user",
                           "content": [{"type": "input_text", "text": huge_payload}]}}),
        _dump({"timestamp": "2026-10-02T09:00:04Z", "ordinal": 4, "type": "response_item",
               "payload": {"type": "reasoning", "summary": [], "encrypted_content": huge_enc}}),
        _dump({"timestamp": "2026-10-02T09:00:05Z", "ordinal": 5, "type": "event_msg",
               "payload": {"type": "item_completed", "blob": huge_payload}}),
        _dump({"timestamp": "2026-10-02T09:00:06Z", "ordinal": 6, "type": "event_msg",
               "payload": {"type": "token_count", "info": {"total": 1}}}),
        _dump({"timestamp": "2026-10-02T09:00:07Z", "ordinal": 7, "type": "response_item",
               "payload": {"type": "custom_tool_call", "encrypted_content": huge_enc,
                           "id": "ctc_1", "status": "completed", "call_id": "call_1",
                           "name": "exec_command", "input": huge_payload}}),
    ])
    assert live.activity(path) == Activity("tool", "exec_command", 100.0)

    # Tool output with giant output payload after call_id
    _write_lines(path, [
        _dump({"timestamp": "2026-10-02T09:00:08Z", "ordinal": 8, "type": "response_item",
               "payload": {"type": "custom_tool_call_output", "id": "ctco_1", "call_id": "call_1",
                           "output": [{"type": "input_text", "text": huge_payload}]}}),
    ], mode="ab")
    assert live.activity(path) == Activity("thinking", None, 100.0)

    # function_call with giant JSON-encoded arguments BEFORE call_id (real Codex field order)
    _write_lines(path, [
        _dump({"timestamp": "2026-10-02T09:00:09Z", "ordinal": 9, "type": "response_item",
               "payload": {"type": "function_call", "encrypted_content": huge_enc,
                           "status": "completed", "id": "fc_2", "name": "write_file",
                           "arguments": json.dumps({"content": huge_payload}),
                           "call_id": "call_2"}}),
    ], mode="ab")
    assert live.activity(path) == Activity("tool", "write_file", 100.0)

    # function_call_output + local_shell_call
    _write_lines(path, [
        _dump({"timestamp": "2026-10-02T09:00:10Z", "ordinal": 10, "type": "response_item",
               "payload": {"type": "function_call_output", "id": "fco_2", "call_id": "call_2",
                           "output": huge_payload}}),
        _dump({"timestamp": "2026-10-02T09:00:11Z", "ordinal": 11, "type": "response_item",
               "payload": {"type": "local_shell_call", "call_id": "call_3",
                           "action": {"command": ["ls", huge_payload]}}}),
    ], mode="ab")
    assert live.activity(path) == Activity("tool", "shell", 100.0)

    # Close turn
    _write_lines(path, [
        _dump({"timestamp": "2026-10-02T09:00:12Z", "ordinal": 12, "type": "event_msg",
               "payload": {"type": "task_complete", "turn_id": "t1"}}),
    ], mode="ab")
    assert live.activity(path) is None

    # Only task_started and task_complete should have needed full JSON parsing
    parsed_types = [
        (json.loads(raw).get("type"), (json.loads(raw).get("payload") or {}).get("type"))
        for raw in parsed_lines
    ]
    assert parsed_types == [("event_msg", "task_started"), ("event_msg", "task_complete")]


def test_codex_live_activity_unusual_key_orders_and_edges_fall_back_safely(tmp_path: Path) -> None:
    path = tmp_path / "rollout-edge.jsonl"
    live = codex_live.LiveRollouts()

    # payload before type for task_started
    _write_lines(path, [
        b'{"payload":{"type":"task_started","started_at":200},"type":"event_msg"}',
    ])
    assert live.activity(path) == Activity("thinking", None, 200.0)

    # object arguments before call_id and payload.type at the end
    _write_lines(path, [
        b'{"type":"response_item","payload":{"arguments":{"k":1},"call_id":"c1","name":"fn1","type":"function_call"}}',
    ], mode="ab")
    assert live.activity(path) == Activity("tool", "fn1", 200.0)

    # output array before call_id
    _write_lines(path, [
        b'{"type":"response_item","payload":{"type":"custom_tool_call_output","output":[{"text":"x"}],"call_id":"c1"}}',
    ], mode="ab")
    assert live.activity(path) == Activity("thinking", None, 200.0)

    # local_shell_call with id only (no call_id) and action object
    _write_lines(path, [
        b'{"type":"response_item","payload":{"type":"local_shell_call","id":"lsc_1","action":{"command":["ls"]}}}',
    ], mode="ab")
    assert live.activity(path) == Activity("tool", "shell", 200.0)

    # empty call_id falls back to id, empty name defaults to "tool"
    _write_lines(path, [
        b'{"type":"response_item","payload":{"type":"custom_tool_call","call_id":"","id":"ctc_2","name":"","input":"{}"}}',
    ], mode="ab")
    assert live.activity(path) == Activity("tool", "tool", 200.0)

    # escaped call_id and name
    _write_lines(path, [
        b'{"type":"response_item","payload":{"type":"function_call","call_id":"c\\u0033","name":"esc\\u005ftool","arguments":"{}"}}',
    ], mode="ab")
    assert live.activity(path) == Activity("tool", "esc_tool", 200.0)

    # truncated/corrupt tool call line must NOT mutate tools
    _write_lines(path, [
        b'{"type":"response_item","payload":{"type":"custom_tool_call","call_id":"bad","name":"bad","input":"unterminated',
    ], mode="ab")
    assert live.activity(path) == Activity("tool", "esc_tool", 200.0)

    # turn_aborted closes turn
    _write_lines(path, [
        b'{"payload":{"type":"turn_aborted"},"type":"event_msg"}',
    ], mode="ab")
    assert live.activity(path) is None


def test_codex_live_read_skips_compacted_and_stays_in_sync_with_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollout-sync.jsonl"
    live = codex_live.LiveRollouts()
    huge = "m" * 50_000

    parsed_kinds: list[tuple[str | None, str | None]] = []
    real_loads = codex_live._fast_json.loads

    def spy_loads(raw):
        val = real_loads(raw)
        if isinstance(val, dict) and "type" in val:
            payload = val.get("payload")
            parsed_kinds.append((val.get("type"), payload.get("type") if isinstance(payload, dict) else None))
        return val

    monkeypatch.setattr(codex_live._fast_json, "loads", spy_loads)

    _write_lines(path, [
        _dump({"type": "session_meta", "timestamp": "2026-10-02T09:00:00Z", "payload": {"id": "s1", "cwd": "/w"}}),
        _dump({"type": "compacted", "timestamp": "2026-10-02T09:00:01Z", "payload": {"replacement_history": [huge]}}),
        _dump({"type": "event_msg", "timestamp": "2026-10-02T09:00:02Z",
               "payload": {"type": "task_started", "turn_id": "t1", "started_at": 100}}),
        _dump({"type": "event_msg", "timestamp": "2026-10-02T09:00:02Z",
               "payload": {"type": "item_completed", "blob": huge}}),
        _dump({"type": "response_item", "timestamp": "2026-10-02T09:00:03Z",
               "payload": {"type": "message", "role": "user",
                           "content": [{"type": "input_text", "text": "turn one"}]}}),
        _dump({"type": "response_item", "timestamp": "2026-10-02T09:00:04Z",
               "payload": {"type": "message", "role": "assistant",
                           "content": [{"type": "output_text", "text": "reply one"}]}}),
        _dump({"type": "event_msg", "timestamp": "2026-10-02T09:00:05Z",
               "payload": {"type": "task_complete", "turn_id": "t1"}}),
    ])
    news1 = live.read(path, {})
    assert news1 is not None
    assert [t.text for t in news1.turns] == ["turn one"]
    assert ("compacted", None) not in parsed_kinds
    assert ("event_msg", "item_completed") not in parsed_kinds

    # Append turn 2, call activity() FIRST (while rollout.fold is already active!), then read()
    _write_lines(path, [
        _dump({"type": "event_msg", "timestamp": "2026-10-02T09:01:00Z",
               "payload": {"type": "task_started", "turn_id": "t2", "started_at": 200}}),
        _dump({"type": "response_item", "timestamp": "2026-10-02T09:01:01Z",
               "payload": {"type": "message", "role": "user",
                           "content": [{"type": "input_text", "text": "turn two"}]}}),
        _dump({"type": "response_item", "timestamp": "2026-10-02T09:01:02Z",
               "payload": {"type": "custom_tool_call", "call_id": "c9", "name": "shell", "input": "{}"}}),
    ], mode="ab")
    assert live.activity(path) == Activity("tool", "shell", 200.0)
    news2 = live.read(path, news1.position)
    assert news2 is not None
    assert [t.text for t in news2.turns] == ["turn one", "turn two"]


def test_codex_live_chunked_prefix_waits_for_newline_before_mutating_tools(tmp_path: Path) -> None:
    path = tmp_path / "rollout-partial.jsonl"
    live = codex_live.LiveRollouts()
    _write_lines(path, [
        _dump({"type": "event_msg", "payload": {"type": "task_started", "started_at": 300}}),
    ])
    assert live.activity(path) == Activity("thinking", None, 300.0)

    # Write a >8KB custom_tool_call line WITHOUT its trailing newline yet: must NOT apply yet.
    partial = _dump({
        "type": "response_item",
        "payload": {"type": "custom_tool_call", "call_id": "c_part", "name": "exec_command",
                    "input": "p" * 20_000},
    })
    with open(path, "ab") as fh:
        fh.write(partial)
    assert live.activity(path) == Activity("thinking", None, 300.0)

    # Once the trailing newline arrives, the tool becomes active on the incremental read.
    with open(path, "ab") as fh:
        fh.write(b"\n")
    assert live.activity(path) == Activity("tool", "exec_command", 300.0)

    # Write a >8KB corrupt tool_call_output ending in \n but missing closing '}': must NOT pop c_part.
    with open(path, "ab") as fh:
        fh.write(
            b'{"type":"response_item","payload":{"type":"custom_tool_call_output","call_id":"c_part","output":"'
            + (b"q" * 20_000)
            + b'\n'
        )
    assert live.activity(path) == Activity("tool", "exec_command", 300.0)


# -- cursor.py ----------------------------------------------------------------------


def _make_cursor_db(home: Path) -> sqlite3.Connection:
    db = home / cursor.EDITOR_DB
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    con.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    return con


def _put_composer(con: sqlite3.Connection, key: str, value: dict | list | bytes | str) -> None:
    raw = value if isinstance(value, (bytes, str)) else json.dumps(value)
    con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (key, raw))


def test_cursor_editor_conversations_filters_non_own_in_sql_and_matches_full_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "CursorUser"
    con = _make_cursor_db(home)
    t0 = int((time.time() - 3600) * 1000)

    # Own chats covering all valid representations
    _put_composer(con, "composerData:own1", {
        "composerId": "own1", "name": "Named Chat", "createdAt": t0, "lastUpdatedAt": t0 + 1000,
        "workspaceIdentifier": {"uri": {"fsPath": "/work/a"}},
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1, "createdAt": "2026-10-02T09:00:00Z"}],
    })
    _put_composer(con, "composerData:own_preview", {
        "composerId": "own_preview", "name": "New Agent", "createdAt": t0, "lastUpdatedAt": t0 + 2000,
        "fullConversationHeadersOnly": [
            {"bubbleId": "b1", "type": 1, "grouping": {"textPreview": "Preview title\nsecond line"}},
        ],
    })
    _put_composer(con, "composerData:own_inline", {
        "composerId": "own_inline", "name": "Inline Legacy", "createdAt": t0, "lastUpdatedAt": t0 + 3000,
        "fullConversationHeadersOnly": [],
        "conversation": [{"type": 1, "text": "legacy"}],
        "workspaceIdentifier": {"uri": {"fsPath": "/work/inline"}},
    })
    _put_composer(con, "composerData:own_blob", json.dumps({
        "composerId": "own_blob", "name": "Blob Chat", "createdAt": t0, "lastUpdatedAt": t0 + 4000,
        "subagentInfo": {},  # empty dict is falsy in Python -> still own!
        "isBestOfNSubcomposer": False,
        "isArchived": False,
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}],
        "workspaceIdentifier": {"uri": {"fsPath": "/work/blob"}},
    }).encode("utf-8"))
    _put_composer(con, "composerData:0", {
        "composerId": "0", "name": "Zero String ID", "createdAt": t0, "lastUpdatedAt": t0 + 5000,
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}],
        "workspaceIdentifier": {"uri": {"fsPath": "/work/zero"}},
    })

    # Provably non-own rows that SQL must filter BEFORE cursor._json ever sees them
    _put_composer(con, "composerData:sub1", {
        "composerId": "sub1", "name": "Subagent", "createdAt": t0,
        "subagentInfo": {"parentComposerId": "own1"},
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}],
        "junk": "S" * 50_000,
    })
    _put_composer(con, "composerData:best1", {
        "composerId": "best1", "name": "BestOfN", "createdAt": t0,
        "isBestOfNSubcomposer": True,
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}],
        "junk": "B" * 50_000,
    })
    _put_composer(con, "composerData:arch1", {
        "composerId": "arch1", "name": "Archived", "createdAt": t0,
        "isArchived": True,
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}],
        "junk": "A" * 50_000,
    })
    _put_composer(con, "composerData:empty1", {
        "composerId": "empty1", "name": "Empty Draft", "createdAt": t0,
        "fullConversationHeadersOnly": [], "conversation": [],
        "junk": "E" * 50_000,
    })
    _put_composer(con, "composerData:empty2", {
        "composerId": "empty2", "createdAt": t0,
    })
    _put_composer(con, "composerData:nocid", {
        "composerId": "", "createdAt": t0,
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}],
    })
    _put_composer(con, "composerData:nondict", [1, 2, 3])
    _put_composer(con, "composerData:badjson", b"{not valid json")
    # Non-empty headers with no type==1 message: passes SQL, rejected by Python _is_own
    _put_composer(con, "composerData:type2only", {
        "composerId": "type2only", "createdAt": t0,
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 2}],
    })
    con.commit()

    # Workspace folder fallback for own_preview
    space = home / "workspaceStorage" / "ws1"
    space.mkdir(parents=True)
    (space / "workspace.json").write_text(json.dumps({"folder": "file:///work/from_ws"}))
    ws = sqlite3.connect(space / "state.vscdb")
    ws.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    ws.execute("INSERT INTO ItemTable VALUES ('composer.composerData', ?)",
               (json.dumps({"allComposers": [{"composerId": "own_preview"}]}),))
    ws.commit()
    ws.close()

    parsed_ids: list[str] = []
    real_json = cursor._json

    def spy_json(raw):
        val = real_json(raw)
        if isinstance(val, dict) and "composerId" in val:
            parsed_ids.append(str(val["composerId"]))
        return val

    monkeypatch.setattr(cursor, "_json", spy_json)

    found = cursor._editor_conversations(home)
    by_id = {c.id: c for c in found}
    assert sorted(by_id) == ["0", "own1", "own_blob", "own_inline", "own_preview"]
    assert by_id["own1"].title == "Named Chat" and by_id["own1"].cwd == "/work/a"
    assert by_id["own_preview"].title == "Preview title" and by_id["own_preview"].cwd == str(Path("/work/from_ws"))
    assert by_id["own_inline"].title == "Inline Legacy" and by_id["own_inline"].cwd == "/work/inline"
    assert by_id["own_blob"].title == "Blob Chat" and by_id["own_blob"].cwd == "/work/blob"
    assert by_id["0"].title == "Zero String ID" and by_id["0"].cwd == "/work/zero"

    # Provably non-own rows must NEVER have been loaded/parsed by cursor._json
    for skipped in ("sub1", "best1", "arch1", "empty1", "empty2", ""):
        assert skipped not in parsed_ids, f"non-own row {skipped!r} should have been filtered in SQL"

    # Second call with no DB changes must parse ZERO rows
    parsed_ids.clear()
    assert {c.id for c in cursor._editor_conversations(home)} == set(by_id)
    assert parsed_ids == []

    # Archiving own1 removes it; adding a message to empty1 brings it in!
    _put_composer(con, "composerData:own1", {
        "composerId": "own1", "name": "Named Chat", "createdAt": t0, "lastUpdatedAt": t0 + 9000,
        "isArchived": True,
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}],
    })
    _put_composer(con, "composerData:empty1", {
        "composerId": "empty1", "name": "Promoted Draft", "createdAt": t0, "lastUpdatedAt": t0 + 9500,
        "workspaceIdentifier": {"uri": {"fsPath": "/work/promoted"}},
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}],
    })
    con.commit()
    con.close()

    found2 = {c.id: c for c in cursor._editor_conversations(home)}
    assert "own1" not in found2
    assert "empty1" in found2 and found2["empty1"].title == "Promoted Draft"
    assert parsed_ids == ["empty1"]
