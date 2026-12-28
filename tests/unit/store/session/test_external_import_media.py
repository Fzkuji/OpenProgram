"""Content and media extraction completeness across external harness importers."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from openprogram.state.store.session.external_import import (
    antigravity, claude_code, codex, cursor, hermes, sanitize,
)


def _jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def test_codex_preserves_tool_output_images_refusals_and_image_generation(tmp_path: Path) -> None:
    rollout = _jsonl(tmp_path / "rollout-media.jsonl", [
        {"type": "session_meta", "timestamp": "2026-10-02T09:00:00Z",
         "payload": {"id": "cx-media", "cwd": "/work/repo"}},
        {"type": "response_item", "timestamp": "2026-10-02T09:00:01Z",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "Generate and inspect"}]}},
        {"type": "response_item", "timestamp": "2026-10-02T09:00:02Z",
         "payload": {"type": "custom_tool_call", "name": "view_image", "call_id": "c1",
                     "input": "shot.png"}},
        {"type": "response_item", "timestamp": "2026-10-02T09:00:03Z",
         "payload": {"type": "custom_tool_call_output", "call_id": "c1",
                     "output": [
                         {"type": "input_text", "text": "Loaded frame"},
                         {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
                     ]}},
        {"type": "response_item", "timestamp": "2026-10-02T09:00:04Z",
         "payload": {"type": "function_call", "name": "screenshot", "call_id": "c2", "arguments": "{}"}},
        {"type": "response_item", "timestamp": "2026-10-02T09:00:05Z",
         "payload": {"type": "function_call_output", "call_id": "c2",
                     "output": [{"type": "input_image", "image_url": "data:image/png;base64,BBBB"}]}},
        {"type": "response_item", "timestamp": "2026-10-02T09:00:06Z",
         "payload": {"type": "image_generation_call", "id": "ig1", "status": "completed", "result": "CCCC"}},
        {"type": "response_item", "timestamp": "2026-10-02T09:00:07Z",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": "Done."},
             {"type": "refusal", "refusal": "Skipped unsafe item."},
             {"type": "output_image", "image_url": "data:image/png;base64,DDDD"},
         ]}},
    ])
    session = codex.parse(rollout)
    turn = session.turns[0]
    tools = turn.tools()
    assert tools[0].result == "Loaded frame\n[image]"
    assert tools[1].result == "[image]"
    assert turn.reply_text() == "[image]\n\nDone.\nSkipped unsafe item.\n[image]"


def test_claude_code_preserves_tool_references_and_documents(tmp_path: Path) -> None:
    def rec(uuid, parent, kind, content, ts):
        return {
            "type": kind, "uuid": uuid, "parentUuid": parent, "sessionId": "cc-m",
            "cwd": "/work/repo", "timestamp": f"2026-10-01T10:00:{ts:02d}Z",
            "message": {"role": kind, "content": content},
        }

    transcript = _jsonl(tmp_path / "cc-m.jsonl", [
        rec("u1", None, "user", "Check tools and docs", 1),
        rec("a1", "u1", "assistant", [{"type": "tool_use", "id": "tu1", "name": "ToolSearch", "input": {}}], 2),
        rec("r1", "a1", "user", [{"type": "tool_result", "tool_use_id": "tu1", "content": [
            {"type": "tool_reference", "tool_name": "mcp__browser__click"},
            {"type": "document", "title": "Spec.pdf"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
        ]}], 3),
        rec("a2", "r1", "assistant", [
            {"type": "image"},
            {"type": "document", "title": "Report.pdf"},
            {"type": "text", "text": "Summary"},
        ], 4),
    ])
    session = claude_code.parse(transcript)
    turn = session.turns[0]
    assert turn.tools()[0].result == "[tool: mcp__browser__click]\n[document: Spec.pdf]\n[image]"
    assert turn.reply_text() == "[image]\n\n[document: Report.pdf]\n\nSummary"


def test_antigravity_preserves_tool_result_media_and_error(tmp_path: Path) -> None:
    home = tmp_path / "antigravity"
    path = home / "brain" / "c1" / antigravity.TRANSCRIPT
    _jsonl(path, [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": "2026-11-30T05:06:00Z", "content": "<USER_REQUEST>\nlook\n</USER_REQUEST>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-11-30T05:06:01Z",
         "tool_calls": [{"name": "read_file", "args": {"Path": "shot.jpg"}},
                        {"name": "run_command", "args": {"CommandLine": "fail"}}]},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
         "created_at": "2026-11-30T05:06:02Z",
         "content": "Created At: 2026-11-30T05:06:02Z\nRead image",
         "media": [{"mime_type": "image/jpeg", "uri": str(home / "brain" / "c1" / ".tempmediaStorage" / "s.jpg")}]},
        {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "DONE",
         "created_at": "2026-11-30T05:06:03Z",
         "content": "", "error": "Permission denied"},
    ])
    [conv] = antigravity.conversations([home])
    session = antigravity.parse(conv)
    tools = session.turns[0].tools()
    assert tools[0].result == "Read image\n[image]"
    assert not tools[0].is_error
    assert tools[1].result == "Permission denied"
    assert tools[1].is_error is True


def test_cursor_editor_and_cli_preserve_assistant_images(tmp_path: Path) -> None:
    editor_db = tmp_path / "User" / "globalStorage" / "state.vscdb"
    editor_db.parent.mkdir(parents=True)
    con = sqlite3.connect(editor_db)
    con.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
    con.execute(
        "INSERT INTO cursorDiskKV VALUES (?, ?)",
        ("composerData:c1", json.dumps({
            "composerId": "c1",
            "fullConversationHeadersOnly": [
                {"bubbleId": "b1", "type": 1},
                {"bubbleId": "b2", "type": 2},
            ],
        })),
    )
    con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)",
                ("bubbleId:c1:b1", json.dumps({"type": 1, "text": "<user_query>show</user_query>"})))
    con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)",
                ("bubbleId:c1:b2", json.dumps({"type": 2, "text": "Here", "images": [{"uuid": "img1"}]})))
    con.commit()
    con.close()

    conv = cursor.Conversation("c1", editor_db, None, "t", 1.0)
    session = cursor.parse(conv)
    assert session.turns[0].reply_text() == "Here\n\n[image]"

    # Cursor CLI store.db assistant image part
    def _len_field(num: int, data: bytes) -> bytes:
        return bytes([(num << 3) | 2, len(data)]) + data

    cli_db = tmp_path / "chats" / "hash" / "cli1" / "store.db"
    cli_db.parent.mkdir(parents=True)
    ccon = sqlite3.connect(cli_db)
    ccon.executescript(
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB);"
    )
    u_blob = json.dumps({"role": "user", "content": [{"type": "text", "text": "<user_query>draw</user_query>"}]}).encode()
    a_blob = json.dumps({
        "role": "assistant",
        "content": [{"type": "text", "text": "Drawn"}, {"type": "image", "image": "AAAA", "mimeType": "image/png"}],
    }).encode()
    u_id = bytes.fromhex("aa" * 32)
    a_id = bytes.fromhex("bb" * 32)
    root_blob = _len_field(1, u_id) + _len_field(1, a_id)
    r_id = "cc" * 32
    ccon.executemany("INSERT INTO blobs VALUES (?, ?)", [(u_id.hex(), u_blob), (a_id.hex(), a_blob), (r_id, root_blob)])
    ccon.execute("INSERT INTO meta VALUES ('0', ?)", (json.dumps({"latestRootBlobId": r_id}),))
    ccon.commit()
    ccon.close()

    cli_session = cursor.parse(cursor.Conversation("cli1", cli_db, None, "t", 1.0))
    assert cli_session.turns[0].reply_text() == "Drawn\n\n[image]"


def test_hermes_preserves_assistant_and_tool_images(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, billing_provider TEXT);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,"
        " tool_calls TEXT, tool_call_id TEXT, tool_name TEXT, display_kind TEXT, display_metadata TEXT,"
        " reasoning TEXT, timestamp REAL);"
    )
    con.execute("INSERT INTO sessions VALUES ('h1', 'gpt-test', 'openai')")
    img_payload = "\x00json:" + json.dumps([
        {"type": "text", "text": "Preview"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ])
    con.executemany(
        "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "h1", "user", "show chart", "", "", "", "", "", "", 1.0),
            (2, "h1", "assistant", "", json.dumps([{"id": "c1", "function": {"name": "render", "arguments": "{}"}}]),
             "", "", "", "", "", 2.0),
            (3, "h1", "tool", img_payload, "", "c1", "render", "", "", "", 3.0),
            (4, "h1", "assistant", img_payload, "", "", "", "", "", "", 4.0),
        ],
    )
    con.commit()
    con.close()

    conv = hermes.Conversation("h1", db, None, "chart", 4.0)
    session = hermes.parse(conv)
    turn = session.turns[0]
    assert turn.tools()[0].result == "Preview\n[image]"
    assert turn.reply_text() == "Preview\n[image]"


def test_identity_text_remains_stable() -> None:
    raw = "hello<system-reminder>x</system-reminder><artifact-view-context>y</artifact-view-context>"
    assert sanitize.identity_text(raw) == "hello<artifact-view-context>y</artifact-view-context>"
