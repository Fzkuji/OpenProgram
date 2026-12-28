"""Security and correctness tests for _media_guard, document preservation, app_sync, and follow coalescing."""
from __future__ import annotations

import base64
import json
import sqlite3
import time
from pathlib import Path

import pytest
import zstandard

from openprogram.state.store.session.external_import import (
    _media_guard,
    antigravity,
    app_sync,
    claude_code,
    codex,
    cursor,
    deepseek_harness,
    feed,
    hermes,
    live,
)
from openprogram.state.store.session.external_import.model import CLAUDE_CODE

_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
_MINIMAL_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_MINIMAL_PDF = b"%PDF-1.4\n%test\n%%EOF\n"


def _jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


# -- P0 Antigravity exfiltration & _media_guard ----------------------------------------


def test_antigravity_blocks_arbitrary_local_files_symlinks_and_spoofed_mimes(tmp_path: Path) -> None:
    home = tmp_path / "antigravity"
    session_dir = home / "brain" / "sess-1"
    sibling_dir = home / "brain" / "sess-10"
    session_dir.mkdir(parents=True)
    sibling_dir.mkdir(parents=True)

    secret_file = tmp_path / "id_rsa"
    secret_file.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nTOPSECRET\n", encoding="utf-8")
    sibling_png = sibling_dir / "other.png"
    sibling_png.write_bytes(_MINIMAL_PNG)

    symlink_escape = session_dir / "escape.png"
    symlink_escape.symlink_to(secret_file)

    spoofed_plain = session_dir / "plain.png"
    spoofed_plain.write_text("not really a png", encoding="utf-8")

    spoofed_jpeg = session_dir / "actually_jpeg.png"
    spoofed_jpeg.write_bytes(_MINIMAL_JPEG)

    valid_pdf = session_dir / "doc.pdf"
    valid_pdf.write_bytes(_MINIMAL_PDF)

    valid_png = session_dir / "ok.png"
    valid_png.write_bytes(_MINIMAL_PNG)

    oversized_png = session_dir / "big.png"
    oversized_png.write_bytes(_MINIMAL_PNG + b"\x00" * (antigravity.PICTURE_BYTES + 1))

    # Default _pictures() with no allowed_roots must deny every local file read.
    assert antigravity._pictures([{"mime_type": "image/png", "uri": "~/.ssh/id_rsa"}]) == [("", "", "[image]")]
    assert antigravity._pictures([{"mime_type": "image/png", "uri": str(valid_png)}]) == [("", "", "[image]")]

    traversal = str(session_dir / "subdir" / ".." / ".." / ".." / ".." / "id_rsa")
    transcript = session_dir / antigravity.TRANSCRIPT
    _jsonl(transcript, [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-01T00:00:00Z",
            "content": "<USER_REQUEST>\ninspect\n</USER_REQUEST>",
            "media": [
                {"mime_type": "image/png", "uri": "~/.ssh/id_rsa"},
                {"mime_type": "image/png", "uri": str(secret_file)},
                {"mime_type": "image/png", "uri": f"file://{secret_file}"},
                {"mime_type": "image/png", "uri": traversal},
                {"mime_type": "image/png", "uri": str(sibling_png)},
                {"mime_type": "image/png", "uri": str(symlink_escape)},
                {"mime_type": "image/png", "uri": str(spoofed_plain)},
                {"mime_type": "image/png", "uri": str(spoofed_jpeg)},
                {"mime_type": "application/pdf", "uri": str(valid_pdf)},
                {"mime_type": "image/png", "uri": str(oversized_png)},
                {"mime_type": "image/png", "uri": str(valid_png)},
            ],
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-01T00:00:01Z",
            "content": "checked",
        },
    ])

    [conv] = antigravity.conversations([home])
    session = antigravity.parse(conv)
    images = session.turns[0].images
    assert len(images) == 11

    # First 6: blocked paths must carry zero bytes.
    for idx in range(6):
        data, mime, _label = images[idx]
        assert data == "" and mime == "", f"index {idx} leaked data"

    # Spoofed MIME files: zero bytes and not mislabeled as [image].
    assert images[6] == ("", "", "[file]")
    assert images[7] == ("", "", "[file]")

    # PDF: zero image bytes and labeled [pdf], never [image].
    assert images[8] == ("", "", "[pdf]")

    # Oversized PNG: rejected without loading bytes.
    assert images[9] == ("", "", "[image]")

    # Valid PNG inside brain/<id>: allowed and verified.
    assert images[10] == (base64.b64encode(_MINIMAL_PNG).decode("ascii"), "image/png", "[image]")

    # Verify PDF-only user turn is preserved in Antigravity.
    pdf_home = tmp_path / "ag-pdf"
    pdf_dir = pdf_home / "brain" / "p1"
    pdf_dir.mkdir(parents=True)
    pdf_file = pdf_dir / "spec.pdf"
    pdf_file.write_bytes(_MINIMAL_PDF)
    _jsonl(pdf_dir / antigravity.TRANSCRIPT, [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-01T00:00:00Z",
            "content": "<USER_REQUEST>\n\n</USER_REQUEST>",
            "media": [{"mime_type": "application/pdf", "uri": str(pdf_file)}],
        },
    ])
    [pdf_conv] = antigravity.conversations([pdf_home])
    pdf_session = antigravity.parse(pdf_conv)
    assert len(pdf_session.turns) == 1
    assert pdf_session.turns[0].user_text == "[pdf]"
    assert pdf_session.turns[0].images == [("", "", "[pdf]")]


def test_media_guard_labels_and_magic_detection() -> None:
    assert _media_guard.media_label("image/png") == "[image]"
    assert _media_guard.media_label("application/pdf") == "[pdf]"
    assert _media_guard.media_label("video/mp4") == "[video]"
    assert _media_guard.media_label("audio/mpeg") == "[audio]"
    assert _media_guard.media_label("text/plain") == "[file]"
    assert _media_guard.media_label("") == "[file]"
    assert _media_guard.detect_media_mime(_MINIMAL_PNG) == "image/png"
    assert _media_guard.detect_media_mime(_MINIMAL_JPEG) == "image/jpeg"
    assert _media_guard.detect_media_mime(_MINIMAL_PDF) == "application/pdf"
    assert _media_guard.detect_media_mime(b"ssh-rsa AAAAB3") is None


def test_antigravity_artifacts_reject_symlink_escape(tmp_path: Path) -> None:
    brain = tmp_path / "brain" / "s1"
    brain.mkdir(parents=True)
    secret = tmp_path / "secret.md"
    secret.write_text("SECRET ARTIFACT", encoding="utf-8")
    link = brain / "leak.md"
    link.symlink_to(secret)
    (brain / "leak.md.metadata.json").write_text("{}", encoding="utf-8")

    turns = [
        antigravity.Turn(
            user_text="show",
            blocks=[antigravity.ToolBlock(call_id="1", name="write_file", arguments={"TargetFile": str(link)}, result="ok")],
        ),
    ]
    antigravity._artifacts(brain, turns)
    texts = [b["text"] for b in turns[0].blocks if isinstance(b, dict) and b.get("type") == "text"]
    assert texts == []


# -- Document / PDF preservation across importers --------------------------------------


def test_claude_code_preserves_pdf_only_user_turn(tmp_path: Path) -> None:
    transcript = _jsonl(tmp_path / "cc-doc.jsonl", [
        {
            "type": "user", "uuid": "u1", "parentUuid": None, "sessionId": "cc-doc",
            "cwd": "/work/repo", "timestamp": "2026-12-01T10:00:00Z",
            "message": {"role": "user", "content": [
                {"type": "document", "title": "Spec.pdf", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERg=="}},
            ]},
        },
        {
            "type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": "cc-doc",
            "cwd": "/work/repo", "timestamp": "2026-12-01T10:00:01Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Read it."}]},
        },
    ])
    session = claude_code.parse(transcript)
    assert len(session.turns) == 1
    assert session.turns[0].user_text == "[document: Spec.pdf]"


def test_codex_preserves_input_file_and_document_blocks(tmp_path: Path) -> None:
    rollout = _jsonl(tmp_path / "rollout-doc.jsonl", [
        {"type": "session_meta", "timestamp": "2026-12-01T09:00:00Z",
         "payload": {"id": "cx-doc", "cwd": "/work/repo"}},
        {"type": "response_item", "timestamp": "2026-12-01T09:00:01Z",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_file", "filename": "report.pdf"},
         ]}},
        {"type": "response_item", "timestamp": "2026-12-01T09:00:02Z",
         "payload": {"type": "function_call", "name": "fetch_doc", "call_id": "c1", "arguments": "{}"}},
        {"type": "response_item", "timestamp": "2026-12-01T09:00:03Z",
         "payload": {"type": "function_call_output", "call_id": "c1", "output": [
             {"type": "document", "title": "Appendix.pdf"},
             {"type": "input_text", "text": "Loaded."},
         ]}},
        {"type": "response_item", "timestamp": "2026-12-01T09:00:04Z",
         "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done."}]}},
    ])
    session = codex.parse(rollout)
    assert len(session.turns) == 1
    assert session.turns[0].user_text == "[document: report.pdf]"
    assert session.turns[0].tools()[0].result == "[document: Appendix.pdf]\nLoaded."


def test_hermes_preserves_documents_and_labels_pdf_media(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, billing_provider TEXT);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,"
        " tool_calls TEXT, tool_call_id TEXT, tool_name TEXT, display_kind TEXT, display_metadata TEXT,"
        " reasoning TEXT, timestamp REAL);"
    )
    con.execute("INSERT INTO sessions VALUES ('h1', 'gpt-test', 'openai')")
    user_doc = "\x00json:" + json.dumps([{"type": "document", "title": "Design.pdf"}])
    tool_doc = "\x00json:" + json.dumps([
        {"type": "input_file", "filename": "data.pdf"},
        {"type": "image_url", "image_url": {"url": "data:application/pdf;base64,JVBERg=="}},
    ])
    assistant_media = "\x00json:" + json.dumps([
        {"type": "document", "title": "Summary.pdf"},
        {"type": "audio", "mime_type": "audio/mpeg"},
    ])
    con.executemany(
        "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "h1", "user", user_doc, "", "", "", "", "", "", 1.0),
            (2, "h1", "assistant", "", json.dumps([{"id": "c1", "function": {"name": "read", "arguments": "{}"}}]),
             "", "", "", "", "", 2.0),
            (3, "h1", "tool", tool_doc, "", "c1", "read", "", "", "", 3.0),
            (4, "h1", "assistant", assistant_media, "", "", "", "", "", "", 4.0),
        ],
    )
    con.commit()
    con.close()

    session = hermes.parse(hermes.Conversation("h1", db, None, "doc", 4.0))
    assert len(session.turns) == 1
    turn = session.turns[0]
    assert turn.user_text == "[document: Design.pdf]"
    assert turn.tools()[0].result == "[document: data.pdf]\n[pdf]"
    assert turn.reply_text() == "[document: Summary.pdf]\n[audio]"


def test_deepseek_harness_preserves_image_and_document_blocks(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    log = dsh_home / "sessions" / "--work--" / "s1" / deepseek_harness.LOG_NAME
    log.parent.mkdir(parents=True)
    events = [
        {"type": "session", "version": 4, "id": "s1", "createdAt": 1, "cwd": "/work"},
        {"seq": 0, "time": 1_793_954_000_000, "type": "user/message", "data": {
            "role": "user", "source": {"kind": "user"},
            "content": [{"type": "document", "title": "Brief.pdf"}, {"type": "image", "mimeType": "image/png"}],
        }},
        {"seq": 1, "time": 1_793_954_001_000, "type": "assistant/message", "data": {
            "turn": 0, "step": 0, "message": {
                "id": "m1", "role": "assistant", "source": {"kind": "model", "model": "ds"},
                "content": [
                    {"type": "tool-call", "id": "c1", "name": "read", "arguments": "{}"},
                    {"type": "document", "filename": "out.pdf"},
                    {"type": "image", "mimeType": "application/pdf"},
                ],
            },
        }},
        {"seq": 2, "time": 1_793_954_002_000, "type": "tool/result", "data": {
            "turn": 0, "step": 0, "message": {
                "role": "user", "source": {"kind": "tool", "callId": "c1"},
                "content": [{"type": "tool-result", "toolCallId": "c1", "content": [
                    {"type": "input_file", "filename": "table.pdf"},
                    {"type": "image", "mimeType": "image/jpeg"},
                ]}],
            },
        }},
    ]
    log.write_bytes(zstandard.ZstdCompressor().compress("".join(json.dumps(e) + "\n" for e in events).encode()))
    session = deepseek_harness.parse(deepseek_harness.Conversation("s1", log, "/work", 1.0))
    assert len(session.turns) == 1
    turn = session.turns[0]
    assert turn.user_text == "[document: Brief.pdf]\n\n[image]"
    assert turn.tools()[0].result == "[document: table.pdf]\n\n[image]"
    assert turn.reply_text() == "[document: out.pdf]\n\n[pdf]"


# -- app_sync atomic snapshot + SQLite post-checkpoint detection -----------------------


def test_app_sync_claude_archived_is_replaced_atomically(tmp_path: Path, monkeypatch) -> None:
    app_dir = tmp_path / "Claude"
    claude_home = tmp_path / "claude"
    meta_dir = app_dir / "claude-code-sessions" / "acct" / "org"
    meta_dir.mkdir(parents=True)
    for idx in range(5):
        (meta_dir / f"local_arch-{idx}.json").write_text(
            json.dumps({"cliSessionId": f"arch-{idx}", "cwd": "/work", "isArchived": True, "lastActivityAt": 1000}),
            encoding="utf-8",
        )

    previous = frozenset({"prev-0", "prev-1", "arch-0"})
    monkeypatch.setattr(app_sync, "_entrypoint", lambda _p: "cli")
    monkeypatch.setattr(app_sync, "claude_archived", previous)

    observed_mid_scan: list[frozenset[str]] = []
    real_app_meta = app_sync._app_meta

    def spying_app_meta(path: Path):
        # Every mid-scan observation from a watcher thread must see the complete previous snapshot.
        observed_mid_scan.append(app_sync.claude_archived)
        assert not app_sync.may_be_listed_now(Path("/work/arch-0.jsonl"))
        return real_app_meta(path)

    monkeypatch.setattr(app_sync, "_app_meta", spying_app_meta)
    app_sync.listing(CLAUDE_CODE, claude_app=app_dir, claude_homes=[claude_home])

    assert len(observed_mid_scan) == 5
    assert all(snap is previous for snap in observed_mid_scan)
    assert isinstance(app_sync.claude_archived, frozenset)
    assert app_sync.claude_archived == frozenset(f"arch-{i}" for i in range(5))


def test_app_sync_cursor_and_hermes_track_both_db_and_wal_across_checkpoint(tmp_path: Path, monkeypatch) -> None:
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    hdb = hermes_home / "state.db"
    hdb.write_bytes(b"db-v1")
    hwal = hermes_home / "state.db-wal"
    hwal.write_bytes(b"wal-v1")

    cursor_home = tmp_path / "cursor"
    cdb = cursor_home / cursor.EDITOR_DB
    cdb.parent.mkdir(parents=True)
    cdb.write_bytes(b"cdb-v1")
    cwal = Path(f"{cdb}-wal")
    cwal.write_bytes(b"cwal-v1")

    monkeypatch.setattr(hermes, "conversations", lambda _h: [hermes.Conversation("h1", hdb, None, "t", 1.0)])
    monkeypatch.setattr(cursor, "conversations", lambda _h: [cursor.Conversation("c1", cdb, None, "t", 1.0)])
    app_sync._lists.clear()

    [h_item] = app_sync._hermes_items([hermes_home])
    [c_item] = app_sync._cursor_items([cursor_home])
    assert h_item.log == hdb and h_item.extra_logs == (hwal,)
    assert c_item.log == cdb and c_item.extra_logs == (cwal,)

    # Simulate SQLite checkpoint removing -wal and updating main DB file.
    before = h_item.stamp(running=True)
    hwal.unlink()
    hdb.write_bytes(b"db-v2-after-checkpoint")
    after = h_item.stamp(running=True)
    assert before != after

    # Subsequent write directly to main DB (with no -wal) must still be detected.
    hdb.write_bytes(b"db-v3-no-wal-at-all")
    assert after != h_item.stamp(running=True)


# -- follow.next coalescing & cooldown escalation -------------------------------------


def test_background_expensive_reads_escalate_cooldown_and_reset_on_priority(tmp_path: Path, monkeypatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(live.time, "thread_time", lambda: clock[0])
    cost = [0.5]
    monkeypatch.setattr(live.bring, "sync", lambda _found, **_kw: (clock.__setitem__(0, clock[0] + cost[0]) or []))

    follower = live.Follower(
        claude_homes=[tmp_path / "c"],
        claude_app=tmp_path / "ca",
        dsh_home=tmp_path / "dsh",
        codex_home=tmp_path / "codex",
        antigravity_homes=[],
        cursor_homes=[],
        hermes_homes=[],
    )
    from openprogram.state.store.session.external_import.model import ExternalSession
    key = (CLAUDE_CODE, "heavy-bg")
    log_path = tmp_path / "heavy.jsonl"
    log_path.touch()
    item = app_sync.Item(
        CLAUDE_CODE, "heavy-bg", "", None, 1.0,
        read=lambda: ExternalSession(CLAUDE_CODE, "heavy-bg", log_path),
        log=log_path,
    )

    rests = []
    for _ in range(6):
        follower._sync({key: item}, {})
        rests.append(round(follower._rests[key] - time.monotonic(), 1))
    # First 2 expensive reads stay at 0.0 / 5.0; 3rd+ escalate up to BG_MAX_REST_SECONDS (30.0).
    assert rests == [0.0, 5.0, 10.0, 20.0, 30.0, 30.0]

    # Priority (opened conversation) resets escalation streak.
    follower._sync({key: item}, {}, priority={key})
    assert follower._dear_streak[key] == 0
    assert round(follower._rests[key] - time.monotonic(), 1) == 5.0


def test_feed_coalesces_resting_background_file_events(tmp_path: Path, monkeypatch) -> None:
    log = tmp_path / "c" / "projects" / "-w" / "bg.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("{}\n", encoding="utf-8")

    follower = live.Follower(
        claude_homes=[tmp_path / "c"],
        claude_app=tmp_path / "ca",
        dsh_home=tmp_path / "dsh",
        codex_home=tmp_path / "codex",
        antigravity_homes=[],
        cursor_homes=[],
        hermes_homes=[],
    )
    key = (CLAUDE_CODE, "bg")
    follower._by_file[CLAUDE_CODE] = {str(log): {key}}
    follower._rests[key] = time.monotonic() + 20.0

    f = feed.Feed(follower)
    now = time.monotonic()
    f._last_full = now
    f._last_pass = now - 0.5  # passed MIN_WAKE_INTERVAL_SECONDS? wait using 1.1 below
    f._last_pass = now - 1.1
    f._moved.add(str(log))

    assert follower.resting_until(f._moved, now) is not None
    # With resting background file and no opened/asked/full pass due, _wait times out coalescing instead of waking immediately.
    monkeypatch.setattr(live, "HOT_WARM_SECONDS", 5.0)
    assert f._wait(now + 0.05) is False

    # Opening the conversation bypasses coalescing immediately.
    f.tell(opened=["s-open"])
    assert f._wait(now + 0.05) is True
