"""Claude Code in every config folder, copies of a conversation listed once, and ``/cd`` moves."""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest

from openprogram.state.store.session.external_import import app_sync, claude_code, claude_copies
from openprogram.state.store.session.external_import.claude_live import LiveTranscripts


@pytest.fixture(autouse=True)
def _fresh_reads():
    claude_copies.forget()
    yield
    claude_copies.forget()


def _ids(count: int) -> list[str]:
    return [str(uuid.uuid4()) for _ in range(count)]


def _records(session: str, ids: list[str], *, entrypoint: str = "cli", cwd: str = "/work/repo",
             compact: set[str] = frozenset()) -> list[dict]:
    out, parent = [], None
    for index, record_id in enumerate(ids):
        kind = "user" if index % 2 == 0 else "assistant"
        content = f"question {index}" if kind == "user" else [{"type": "text", "text": f"answer {index}"}]
        record = {"type": kind, "uuid": record_id, "parentUuid": parent, "sessionId": session, "cwd": cwd,
                  "timestamp": f"2026-10-01T10:00:{index:02d}Z", "entrypoint": entrypoint,
                  "message": {"role": kind, "content": content}}
        if record_id in compact:
            record["isCompactSummary"] = True
        out.append(record)
        parent = record_id
    return out


def _write(home: Path, session: str, records: list[dict], *, append: bool = False) -> Path:
    path = home / "projects" / "-work-repo" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a" if append else "w", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in records))
    return path


def _listed(home: Path, tmp_path: Path) -> list[str]:
    found = app_sync.items(claude_app=tmp_path / "no-app", claude_homes=[home], dsh_home=tmp_path / "none",
                           antigravity_homes=[], cursor_homes=[], hermes_homes=[])
    return sorted(item.id for item in found)


# -- every config folder ------------------------------------------------------

def test_every_claude_config_folder_is_found_the_main_one_first(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for folder in (".claude", ".claude-work", "claude2", ".Claude-Profiles/work", ".claude-profiles2/none"):
        (home / folder).mkdir(parents=True)
    for folder in (".claude", ".claude-work", "claude2", ".Claude-Profiles/work"):
        (home / folder / "projects").mkdir()
    (home / ".claude.json").write_text("{}")
    (home / "ClaudeBackups").mkdir()  # holds no sessions
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    found = claude_code.default_homes(home)
    assert found[0] == home / ".claude"
    assert set(found) == {home / ".claude", home / ".claude-work", home / "claude2", home / ".Claude-Profiles" / "work"}

    # CLAUDE_CONFIG_DIR names the main folder; the folders beside it are looked in too
    elsewhere = tmp_path / "configs"
    (elsewhere / "claude-main" / "projects").mkdir(parents=True)
    (elsewhere / "claude-other" / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(elsewhere / "claude-main"))
    found = claude_code.default_homes(home)
    assert found[0] == elsewhere / "claude-main"
    assert elsewhere / "claude-other" in found and home / ".claude" in found


def test_a_session_in_two_config_folders_is_one_its_newest_file(tmp_path):
    main, work = tmp_path / ".claude", tmp_path / ".claude-work"
    ids = _ids(2)
    older = _write(main, "same", _records("same", ids))
    newer = _write(work, "same", _records("same", ids + _ids(2)))
    os.utime(older, (1_000, 1_000))
    _write(work, "work-only", _records("work-only", _ids(2)))
    found = claude_code.transcripts([main, work])
    assert found["same"] == newer and set(found) == {"same", "work-only"}
    assert claude_code.home_of("work-only", [main, work]) == work
    assert claude_code.home_of("missing", [main, work]) is None
    listed = app_sync.items(claude_app=tmp_path / "no-app", claude_homes=[main, work], dsh_home=tmp_path / "none",
                            antigravity_homes=[], cursor_homes=[], hermes_homes=[])
    assert sorted(item.id for item in listed) == ["same", "work-only"]


# -- copies -------------------------------------------------------------------

def test_a_copy_of_a_conversation_is_not_listed_and_a_branch_is(tmp_path):
    home = tmp_path / "claude"
    ids = _ids(4)
    _write(home, "original", _records("original", ids))
    _write(home, "copy", _records("copy", ids))                 # a fork that went no further
    _write(home, "shorter", _records("shorter", ids[:2]))       # a copy from an earlier point
    _write(home, "branch", _records("branch", ids[:2] + _ids(2)))  # a fork that went on
    _write(home, "other", _records("other", _ids(2)))
    listed = _listed(home, tmp_path)
    assert "branch" in listed and "other" in listed
    assert "shorter" not in listed
    # of two files that hold each other, one stays
    assert len({"original", "copy"} & set(listed)) == 1


def test_a_copy_made_after_a_compaction_is_judged_with_the_file_that_holds_the_summary(tmp_path):
    home = tmp_path / "claude"
    before, summary, after = _ids(4), str(uuid.uuid4()), _ids(3)
    _write(home, "long", _records("long", before + [summary] + after, compact={summary}))
    # the copy starts with the compaction's summary and ends where the conversation ends
    _write(home, "copy", _records("copy", [summary] + after, compact={summary}))
    assert _listed(home, tmp_path) == ["long"]


def test_a_copy_is_judged_again_as_the_files_grow(tmp_path):
    home = tmp_path / "claude"
    ids = _ids(4)
    _write(home, "original", _records("original", ids))
    _write(home, "copy", _records("copy", ids[:2]))  # forked from an earlier point
    assert _listed(home, tmp_path) == ["original"]
    _write(home, "copy", _records("copy", _ids(2)), append=True)  # the fork went on: a branch now
    assert _listed(home, tmp_path) == ["copy", "original"]


def test_a_copy_of_a_conversation_the_claude_app_lists_is_not_listed(tmp_path):
    home = tmp_path / "claude"
    app = tmp_path / "Claude"
    ids = _ids(4)
    _write(home, "app-1", _records("app-1", ids, entrypoint="claude-desktop"))
    _write(home, "term-copy", _records("term-copy", ids[:2]))
    meta = app / "claude-code-sessions" / "acct" / "org" / "local_app-1.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({"cliSessionId": "app-1", "cwd": "/work/repo", "title": "t"}))
    found = app_sync.items(claude_app=app, claude_homes=[home], dsh_home=tmp_path / "none",
                           antigravity_homes=[], cursor_homes=[], hermes_homes=[])
    assert [item.id for item in found] == ["app-1"]


def test_numbered_message_ids_tell_no_copy(tmp_path):
    home = tmp_path / "claude"
    ids = ["u1", "a1", "u2", "a2"]
    _write(home, "one", _records("one", ids))
    _write(home, "two", _records("two", ids))
    assert _listed(home, tmp_path) == ["one", "two"]


# -- /cd ----------------------------------------------------------------------

def _moved(tmp_path: Path) -> Path:
    home = tmp_path / "claude"
    ids = _ids(4)
    records = _records("moved", ids[:2], cwd="/old/place")
    records.append({"type": "relocated", "relocatedCwd": "/new/place", "sessionId": "moved",
                    "timestamp": "2026-10-01T10:00:30Z"})
    records += _records("moved", ids[2:], cwd="/new/place")
    return _write(home, "moved", records)


def test_a_session_moved_with_cd_is_the_new_folders(tmp_path):
    path = _moved(tmp_path)
    assert claude_code.parse(path).cwd == "/new/place"
    scan: dict = {}
    assert claude_code.summarize(path, scan).cwd == "/new/place"
    assert LiveTranscripts().read(path, {}).cwd == "/new/place"


def test_a_move_written_later_is_read_on(tmp_path):
    home = tmp_path / "claude"
    path = _write(home, "later", _records("later", _ids(2), cwd="/old/place"))
    scan: dict = {}
    live = LiveTranscripts()
    assert claude_code.summarize(path, scan).cwd == "/old/place"
    assert live.read(path, {}).cwd == "/old/place"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "relocated", "relocatedCwd": "/new/place", "sessionId": "later"}) + "\n")
    assert claude_code.summarize(path, scan).cwd == "/new/place"
    assert live.read(path, {}).cwd == "/new/place"
