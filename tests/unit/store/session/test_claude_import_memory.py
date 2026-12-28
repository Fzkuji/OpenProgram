"""Memory and fast-path tests for Claude Code listing, summarize, Transcript indexing, and copy detection."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from openprogram.state.store.session.external_import import app_sync, claude_code, claude_copies


def _dump(record: dict) -> bytes:
    return json.dumps(record, separators=(",", ":")).encode("utf-8")


def _write_lines(path: Path, lines: list[bytes], mode: str = "wb") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode) as fh:
        for line in lines:
            fh.write(line if line.endswith(b"\n") else line + b"\n")


# -- app_sync.py: _app_meta slim cache ----------------------------------------------


def test_app_meta_cache_drops_large_unused_fields(tmp_path: Path) -> None:
    app_dir = tmp_path / "Claude"
    claude_home = tmp_path / "claude"
    cli_id = "cli-slim-1"
    transcript = claude_home / "projects" / "-work-repo" / f"{cli_id}.jsonl"
    _write_lines(transcript, [
        _dump({"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": cli_id,
               "cwd": "/work/repo", "entrypoint": "claude-desktop",
               "message": {"role": "user", "content": "hi"}}),
    ])
    meta_path = app_dir / "claude-code-sessions" / "acct" / "org" / f"local_{cli_id}.json"
    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(json.dumps({
        "cliSessionId": cli_id,
        "cwd": "/work/repo",
        "title": "Slim Meta",
        "model": "claude-test",
        "isArchived": False,
        "lastActivityAt": 1_790_000_000_000,
        "remoteMcpServersConfig": {"blob": "M" * 200_000},
        "promptAppendSnapshot": "P" * 50_000,
    }), encoding="utf-8")

    cached = app_sync._app_meta(meta_path)
    assert cached is not None
    assert len(repr(cached)) < 1024, "cached app meta should not retain large unused JSON blobs"

    archived: set[str] = set()
    items = app_sync._claude_items(app_dir, {cli_id: transcript}, archived)
    assert len(items) == 1
    assert (items[0].id, items[0].title, items[0].cwd) == (cli_id, "Slim Meta", "/work/repo")
    assert archived == set()


# -- app_sync.py: _read_entrypoint fast path ----------------------------------------


def test_read_entrypoint_skips_ignored_and_avoids_parsing_large_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stem = "sess-own-1"
    path = tmp_path / f"{stem}.jsonl"
    huge = "x" * 100_000
    _write_lines(path, [
        # Large bookkeeping line without entrypoint
        _dump({"type": "api-request-blob", "sessionId": stem, "message": {"blob": huge}}),
        # Large forked parent line (wrong sessionId, entrypoint at tail)
        _dump({"parentUuid": None, "isSidechain": False, "type": "user",
               "message": {"role": "user", "content": huge},
               "uuid": "u0", "entrypoint": "claude-desktop", "sessionId": "parent-other"}),
        # Large own line (matching sessionId, entrypoint at tail)
        _dump({"parentUuid": "u0", "isSidechain": False, "type": "user",
               "message": {"role": "user", "content": huge},
               "uuid": "u1", "entrypoint": "cli", "sessionId": stem}),
    ])

    real_loads = claude_code._fast_json.loads
    big_parses: list[int] = []

    def spy_loads(raw):
        if len(raw) > 20_000:
            big_parses.append(len(raw))
        return real_loads(raw)

    monkeypatch.setattr(claude_code._fast_json, "loads", spy_loads)

    assert app_sync._read_entrypoint(path) == "cli"
    assert big_parses == [], f"should not have parsed large lines: {big_parses}"


def test_read_entrypoint_unusual_key_orders_and_nested_fields_are_exact(tmp_path: Path) -> None:
    # Nested "entrypoint" inside message must NOT be mistaken for top-level entrypoint
    p1 = tmp_path / "nested-only.jsonl"
    huge = "a" * 30_000
    _write_lines(p1, [
        _dump({"type": "user", "message": {"content": huge, "entrypoint": "cli"}, "sessionId": "nested-only"}),
    ])
    assert app_sync._read_entrypoint(p1) is None

    # Large line with nested "entrypoint":"cli" AND top-level "entrypoint":"sdk-cli"
    p2 = tmp_path / "nested-and-top.jsonl"
    _write_lines(p2, [
        _dump({"type": "user", "message": {"content": huge, "entrypoint": "cli"},
               "entrypoint": "sdk-cli", "sessionId": "nested-and-top"}),
    ])
    assert app_sync._read_entrypoint(p2) == "sdk-cli"

    # Escaped key and escaped value, plus omitted sessionId (defaults to path.stem)
    p3 = tmp_path / "escaped-ep.jsonl"
    _write_lines(p3, [
        b'{"\\u0065ntrypoint":"cl\\u0069","type":"user"}',
    ])
    assert app_sync._read_entrypoint(p3) == "cli"

    # Large line with escaped entrypoint value and matching sessionId
    p4 = tmp_path / "large-escaped.jsonl"
    _write_lines(p4, [
        (b'{"type":"user","message":{"text":"' + (b"b" * 30_000)
         + b'"},"entrypoint":"cl\\u0069","sessionId":"large-escaped"}'),
    ])
    assert app_sync._read_entrypoint(p4) == "cli"


# -- claude_code.py: summarize() ----------------------------------------------------


def test_claude_summarize_skips_false_summary_markers_and_large_bookkeeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sum-fast.jsonl"
    huge_100k = "s" * 100_000
    huge_320k = "b" * 320_000  # larger than 256 KB _CHUNK to exercise end == 0 skip!

    _write_lines(path, [
        # Large ignored bookkeeping before first user message
        _dump({"type": "api-request-blob", "sessionId": "sum-fast", "message": {"blob": huge_100k}}),
        # First real user message with cwd
        _dump({"type": "user", "uuid": "u1", "parentUuid": None, "cwd": "/work/a",
               "timestamp": "2026-10-01T10:00:00Z",
               "message": {"role": "user", "content": "initial prompt"}}),
        # False-positive "summary" key inside prompt_snapshot / attachment / api-request-shape
        _dump({"parentUuid": "u1", "isSidechain": False, "type": "attachment",
               "attachment": {"type": "prompt_snapshot", "summary": "not a title", "blob": huge_100k}}),
        _dump({"type": "api-request-shape", "sessionId": "sum-fast",
               "tools": [{"summary": "tool schema summary", "blob": huge_100k}]}),
        # User line literally quoting '"type":"summary"' inside message text (must still be rejected!)
        _dump({"parentUuid": "u1", "isSidechain": False, "type": "user",
               "timestamp": "2026-10-01T10:00:05Z",
               "message": {"role": "user", "content": '{"type":"summary","summary":"fake"} ' + huge_100k}}),
        # >256 KB line to exercise end == 0 discard without accumulating pending buffer
        _dump({"type": "api-request-blob", "sessionId": "sum-fast", "message": {"blob": huge_320k}}),
        # Real summary, ai-title, custom-title (unusual key order), and relocated (nested obj before type!)
        _dump({"type": "summary", "summary": "Summary Title"}),
        _dump({"type": "ai-title", "aiTitle": "AI Title", "sessionId": "sum-fast"}),
        _dump({"sessionId": "sum-fast", "type": "custom-title", "customTitle": "Custom Title"}),
        _dump({"meta": {"nested": True}, "type": "relocated", "relocatedCwd": "/work/b"}),
    ])

    real_loads = claude_code._fast_json.loads
    big_parses: list[int] = []

    def spy_loads(raw):
        if len(raw) > 20_000:
            big_parses.append(len(raw))
        return real_loads(raw)

    monkeypatch.setattr(claude_code._fast_json, "loads", spy_loads)

    scan: dict = {}
    cand = claude_code.summarize(path, scan)
    assert cand is not None
    assert cand.title == "Custom Title"
    assert cand.cwd == "/work/b"
    assert big_parses == [], f"summarize() should not parse large non-title lines: {big_parses}"

    # Incremental append with incomplete trailing line followed by completion
    partial = _dump({"type": "relocated", "relocatedCwd": "/work/c", "sessionId": "sum-fast"})
    with open(path, "ab") as fh:
        fh.write(partial)  # no newline yet
    cand2 = claude_code.summarize(path, scan)
    assert cand2 is not None and cand2.cwd == "/work/b"

    with open(path, "ab") as fh:
        fh.write(b"\n")
    cand3 = claude_code.summarize(path, scan)
    assert cand3 is not None and cand3.cwd == "/work/c"


# -- claude_code.py: Transcript.feed() and parse_parts() ----------------------------


def test_claude_transcript_and_parse_parts_skip_bookkeeping_with_exact_offsets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "parse-fast.jsonl"
    huge = "z" * 100_000
    lines = [
        _dump({"type": "api-request-blob", "sessionId": "parse-fast", "message": {"blob": huge}}),
        _dump({"type": "user", "uuid": "u1", "parentUuid": None, "cwd": "/work/start",
               "timestamp": "2026-10-01T10:00:00Z",
               "message": {"role": "user", "content": "turn one"}}),
        _dump({"type": "api-request", "sessionId": "parse-fast", "id": "req1"}),
        _dump({"type": "api-request-shape", "sessionId": "parse-fast", "shape": huge}),
        _dump({"type": "prompt_snapshot", "sessionId": "parse-fast", "snapshot": huge}),
        _dump({"type": "deferred_tools_record", "sessionId": "parse-fast", "tools": huge}),
        _dump({"type": "file-history-snapshot", "messageId": "u1", "snapshot": huge}),
        _dump({"type": "data-flow-records", "sessionId": "parse-fast", "records": huge}),
        # Attachment on the parentUuid chain MUST be kept so the chain stays intact!
        _dump({"parentUuid": "u1", "isSidechain": False, "type": "attachment", "uuid": "att1",
               "attachment": {"type": "note"}}),
        _dump({"type": "assistant", "uuid": "a1", "parentUuid": "att1",
               "timestamp": "2026-10-01T10:00:05Z",
               "message": {"role": "assistant", "model": "claude-test",
                           "content": [{"type": "text", "text": "reply one"}]}}),
        # Unusual key order: payload containing "type":"api-request-blob" before top-level "type":"user"
        (b'{"payload":{"type":"api-request-blob"},"type":"user","uuid":"u2","parentUuid":"a1",'
         b'"timestamp":"2026-10-01T10:00:10Z","message":{"role":"user","content":"turn two"}}'),
        _dump({"type": "assistant", "uuid": "a2", "parentUuid": "u2",
               "timestamp": "2026-10-01T10:00:15Z",
               "message": {"role": "assistant", "model": "claude-test",
                           "content": [{"type": "text", "text": "reply two"}]}}),
        _dump({"type": "custom-title", "customTitle": "Parsed Title", "sessionId": "parse-fast"}),
        _dump({"type": "relocated", "relocatedCwd": "/work/end", "sessionId": "parse-fast"}),
    ]
    _write_lines(path, lines)

    real_loads = claude_code._fast_json.loads
    parsed_types: list[str | None] = []

    def spy_loads(raw):
        val = real_loads(raw)
        if isinstance(val, dict):
            parsed_types.append(val.get("type"))
        return val

    monkeypatch.setattr(claude_code._fast_json, "loads", spy_loads)

    session = claude_code.parse(path)
    assert session.title == "Parsed Title"
    assert session.cwd == "/work/end"
    assert session.model == "claude-test"
    assert [t.user_text for t in session.turns] == ["turn one", "turn two"]
    assert [t.reply_text() for t in session.turns] == ["reply one", "reply two"]

    for forbidden in (
        "api-request-blob",
        "api-request-shape",
        "api-request",
        "prompt_snapshot",
        "deferred_tools_record",
        "file-history-snapshot",
        "data-flow-records",
    ):
        assert forbidden not in parsed_types, f"parse() should not have parsed {forbidden}"

    # Default Transcript (used by claude_live._whole) must STILL return api-request records
    # while skipping api-request-blob / file-history-snapshot
    parsed_types.clear()
    tr = claude_code.Transcript()
    returned_types = []
    with open(path, "rb") as fh:
        for raw in fh:
            rec = tr.feed(raw)
            if rec is not None:
                returned_types.append(rec.get("type"))
    assert "api-request" in returned_types
    assert "api-request-blob" not in parsed_types
    assert "file-history-snapshot" not in parsed_types


# -- claude_copies.py ---------------------------------------------------------------


def test_claude_copies_ignores_false_type_matches_in_bookkeeping_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_copies.forget()
    try:
        u1, a1 = str(uuid.uuid4()), str(uuid.uuid4())
        huge = "k" * 60_000
        orig = tmp_path / "orig.jsonl"
        copy = tmp_path / "copy.jsonl"
        common = [
            _dump({"type": "api-request-blob", "sessionId": "orig",
                   "message": {"type": "user", "isCompactSummary": True, "blob": huge}}),
            _dump({"type": "user", "uuid": u1, "parentUuid": None,
                   "message": {"role": "user", "content": "q"}}),
            _dump({"type": "assistant", "uuid": a1, "parentUuid": u1,
                   "message": {"role": "assistant", "content": [{"type": "text", "text": "a"}]}}),
        ]
        _write_lines(orig, common)
        _write_lines(copy, common)

        real_record = claude_copies._record
        parsed_big: list[int] = []

        def spy_record(line: bytes):
            if len(line) > 20_000:
                parsed_big.append(len(line))
            return real_record(line)

        monkeypatch.setattr(claude_copies, "_record", spy_record)

        found = claude_copies.copies([orig, copy])
        assert len(found) == 1
        assert parsed_big == [], f"claude_copies should not parse bookkeeping lines: {parsed_big}"
    finally:
        claude_copies.forget()
