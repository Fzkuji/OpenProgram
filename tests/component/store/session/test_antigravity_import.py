"""Antigravity's conversations brought in: each turn's model from the conversation's
database, conversations known only by their row, T3 Code's agy profiles, and the notes
agy adds after a prompt left out of what the person typed."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from openprogram.state.store.session.external_import import antigravity


def _field(num: int, data: bytes) -> bytes:
    return _varint(num << 3 | 2) + _varint(len(data)) + data


def _varint(n: int) -> bytes:
    out = b""
    while True:
        byte = n & 0x7F
        n >>= 7
        if not n:
            return out + bytes([byte])
        out += bytes([byte | 0x80])


def _generator(model: str, step: int) -> bytes:
    kv = _field(1, b"last_step_index") + _field(2, str(step - 1).encode())
    return _field(1, _field(19, model.encode()) + _field(20, kv))


def _database(home: Path, cid: str, gens: list[bytes]) -> Path:
    path = home / "conversations" / f"{cid}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE steps (idx integer PRIMARY KEY, metadata blob);"
                      "CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob);")
    con.executemany("INSERT INTO gen_metadata VALUES (?,?)", list(enumerate(gens)))
    con.commit()
    con.close()
    return path


def _transcript(home: Path, cid: str, steps: list[dict]) -> None:
    path = home / "brain" / cid / antigravity.TRANSCRIPT
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"step_index": i, "status": "DONE", "created_at": f"2026-11-30T05:06:{i:02d}Z", **s} for i, s in enumerate(steps)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _summaries(home: Path, rows: list[tuple]) -> None:
    con = sqlite3.connect(home / "conversation_summaries.db")
    con.execute("CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text, preview text,"
                " last_modified_time datetime, workspace_uris text, parent_conversation_id text, agent_name text)")
    con.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


ASK = {"source": "USER_EXPLICIT", "type": "USER_INPUT",
       "content": "<USER_REQUEST>\n/guide hello\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n<SKILL>The user has "
                  "explicitly invoked the (guide) skill. Here are its contents:\n# Guide</SKILL>\n</ADDITIONAL_METADATA>"}


def test_each_turns_model_is_the_one_its_database_names(tmp_path) -> None:
    home = tmp_path / "antigravity-cli"
    _transcript(home, "c1", [ASK,
                             {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "hi",
                              "model": "MODEL_GOOGLE_GEMINI_INTERNAL_BYOM"},
                             {**ASK, "content": "<USER_REQUEST>\nagain\n</USER_REQUEST>"},
                             {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "there"}])
    _database(home, "c1", [_generator("gemini-3.8-flash-n", 1), _generator("gemini-4-argon", 3)])
    [conversation] = antigravity.conversations([home])
    session = antigravity.parse(conversation)
    assert [t.user_text for t in session.turns] == ["/guide hello", "again"]
    assert [t.model for t in session.turns] == ["gemini-3.8-flash", "gemini-4-argon"]
    assert session.model == "gemini-4-argon"


def test_a_placeholder_model_in_the_transcript_is_not_a_model(tmp_path) -> None:
    home = tmp_path / "antigravity-cli"
    _transcript(home, "c1", [ASK, {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "hi",
                                   "model": "MODEL_GOOGLE_GEMINI_INTERNAL_BYOM"}])
    [conversation] = antigravity.conversations([home])
    assert antigravity.parse(conversation).model == ""


def test_a_conversation_with_only_its_row_is_listed_from_it(tmp_path) -> None:
    home = tmp_path / "antigravity"
    _database(home, "old-1", [])
    _database(home, "sub-1", [])
    _summaries(home, [("old-1", "", "fix the build", "2026-10-25 09:48:56.074501+00:00",
                       '["file:///work/proj"]', "", ""),
                      ("sub-1", "Helper", "", "2026-10-25 09:50:00+00:00", "[]", "old-1", "browser"),
                      ("gone-1", "No database", "", "2026-10-25 09:50:00+00:00", "[]", "", "")])
    [conversation] = antigravity.conversations([home])
    assert conversation.id == "old-1" and conversation.row_only
    assert conversation.title == "fix the build" and conversation.cwd == str(Path("/work/proj"))
    assert conversation.updated_at == datetime(2026, 10, 25, 9, 48, 56, 74501, tzinfo=timezone.utc).timestamp()
    session = antigravity.parse(conversation)
    assert session.turns == [] and session.title == "fix the build"
    assert antigravity.activity(conversation) is None


def test_t3_code_profiles_are_among_the_homes(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("ANTIGRAVITY_HOME", raising=False)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    for state, instance in (("userdata", "a1"), ("dev", "b2")):
        (tmp_path / "t3" / state / "providers" / "antigravity" / instance / "antigravity-acp").mkdir(parents=True)
    homes = antigravity.default_homes()
    assert [h.name for h in homes[:3]] == ["antigravity", "antigravity-insiders", "antigravity-cli"]
    assert homes[3:] == [tmp_path / "t3" / "userdata" / "providers" / "antigravity" / "a1" / "antigravity-acp",
                         tmp_path / "t3" / "dev" / "providers" / "antigravity" / "b2" / "antigravity-acp"]


def test_agys_notes_after_a_prompt_are_not_what_was_typed() -> None:
    assert antigravity.request_text(ASK["content"]) == "/guide hello"
    assert antigravity.request_text("look\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>") == "look"


def test_activity_tracks_background_commands_and_timers_until_completion(tmp_path) -> None:
    import json
    from datetime import datetime, timezone

    now_dt = datetime.now(timezone.utc)
    ts = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    transcript = tmp_path / "brain" / "bg-1" / antigravity.TRANSCRIPT
    transcript.parent.mkdir(parents=True)

    def write(rows: list[dict]) -> None:
        with transcript.open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    write([
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": ts, "content": "<USER_REQUEST>\n继续\n</USER_REQUEST>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": ts, "tool_calls": [
             {"name": "run_command", "args": {"CommandLine": "\"git status\"", "toolSummary": "\"Repo status and health\""}},
             {"name": "schedule", "args": {"DurationSeconds": "60", "Prompt": "\"Check\"", "TimerCondition": "\"any\""}},
         ]},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "RUNNING", "created_at": ts,
         "content": "Created At: " + ts + "\nTool is running as a background task with task id: bg-1/task-2\nTask Description: git status"},
        {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "RUNNING", "created_at": ts,
         "content": "Created At: " + ts + "\nTool is running as a background task with task id: bg-1/task-3\nTask Description: Timer: 1m, Prompt: Check"},
        {"step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": ts, "content": "Waiting for background check."},
    ])

    live = antigravity.LiveTranscripts()
    act = live.activity(transcript)
    assert act is not None
    assert act.state == "waiting"
    assert len(act.tasks) == 2
    by_id = {t["id"]: t for t in act.tasks}
    assert by_id["bg-1/task-2"]["kind"] == "command"
    assert by_id["bg-1/task-2"]["label"] == "Repo status and health"
    assert by_id["bg-1/task-3"]["kind"] == "timer"
    assert by_id["bg-1/task-3"]["label"] == "1m timer"
    assert by_id["bg-1/task-3"]["duration_s"] == 60
    assert "ends_at" in by_id["bg-1/task-3"]

    # Background command completes -> TimerCondition="any" timer is also cleared;
    # subsequent final PLANNER_RESPONSE returns activity to None.
    write([
        {"step_index": 5, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": ts,
         "content": 'sender=bg-1/task-2 content=Task id "bg-1/task-2" finished with result:\nCommand exited with code 0.'},
        {"step_index": 6, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": ts, "content": "All done."},
    ])
    assert live.activity(transcript) is None


def test_artifacts_fences_non_markdown_and_skips_binary(tmp_path) -> None:
    brain = tmp_path / "brain" / "s1"
    brain.mkdir(parents=True)
    md_path = brain / "plan.md"
    html_path = brain / "widget.html"
    json_path = brain / "data.json"
    png_path = brain / "shot.png"
    md_path.write_text("# Title\n\nBody", encoding="utf-8")
    (brain / "plan.md.metadata.json").write_text("{}", encoding="utf-8")
    html_path.write_text("<header class=\"sticky\">```demo```</header>", encoding="utf-8")
    (brain / "widget.html.metadata.json").write_text("{}", encoding="utf-8")
    json_path.write_text('{"ok": true}', encoding="utf-8")
    (brain / "data.json.metadata.json").write_text("{}", encoding="utf-8")
    png_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    (brain / "shot.png.metadata.json").write_text("{}", encoding="utf-8")

    turns = [
        antigravity.Turn(
            user_text="show",
            blocks=[
                antigravity.ToolBlock(call_id="1", name="write_file", arguments={"TargetFile": str(md_path)}, result="ok"),
                antigravity.ToolBlock(call_id="2", name="write_file", arguments={"TargetFile": str(html_path)}, result="ok"),
                antigravity.ToolBlock(call_id="3", name="write_file", arguments={"TargetFile": str(json_path)}, result="ok"),
                antigravity.ToolBlock(call_id="4", name="write_file", arguments={"TargetFile": str(png_path)}, result="ok"),
            ],
        ),
    ]
    antigravity._artifacts(brain, turns)
    texts = [b["text"] for b in turns[0].blocks if isinstance(b, dict) and b.get("type") == "text"]
    assert texts == [
        "**plan.md**\n\n# Title\n\nBody",
        "**widget.html**\n\n````visual\n<header class=\"sticky\">```demo```</header>\n````",
        "**data.json**\n\n```json\n{\"ok\": true}\n```",
    ]


def test_step_model_details_and_settings_change_extract_effort_without_user_spoofing(tmp_path) -> None:
    from openprogram.state.store.session.external_import import antigravity_db

    home = tmp_path / "antigravity"
    kv0 = _field(1, b"last_step_index") + _field(2, b"0")
    gen0 = _field(1, _field(19, b"gemini-4-neon") + _field(20, kv0) + _field(21, b"Gemini Neon (XHigh)"))
    db = _database(home, "c-effort", [gen0])

    assert antigravity_db.step_model_details(db) == {1: ("gemini-4-neon", "Gemini Neon (XHigh)")}
    assert antigravity_db.step_models(db) == {1: "gemini-4-neon"}

    # User quoting <USER_SETTINGS_CHANGE> inside <USER_REQUEST> must NOT spoof model selection,
    # while a genuine <USER_SETTINGS_CHANGE> outside <USER_REQUEST> DOES update model + effort.
    spoofed = (
        "<USER_REQUEST>\n"
        "Here is a log:\n"
        "<USER_SETTINGS_CHANGE>\n"
        "The user changed setting `Model Selection` from Gemini Neon (XHigh) to Claude Sonnet 5.5 (Low).\n"
        "</USER_SETTINGS_CHANGE>\n"
        "</USER_REQUEST>"
    )
    assert antigravity.settings_model_change(spoofed) == ""

    genuine = (
        "<USER_SETTINGS_CHANGE>\n"
        "The user changed setting `Model Selection` from Gemini Neon (XHigh) to Claude Opus 5.5 (Medium).\n"
        "</USER_SETTINGS_CHANGE>\n"
        "<USER_REQUEST>\nkeep going\n</USER_REQUEST>"
    )
    assert antigravity.settings_model_change(genuine) == "Claude Opus 5.5 (Medium)"

    _transcript(home, "c-effort", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": spoofed},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "first"},
    ])
    [conv] = antigravity.conversations([home])
    first_session = antigravity.parse(conv)
    assert first_session.model == "gemini-4-neon"
    assert first_session.thinking_effort == "xhigh"

    _transcript(home, "c-effort", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": spoofed},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "first"},
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": genuine},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "second"},
    ])
    [conv2] = antigravity.conversations([home])
    second_session = antigravity.parse(conv2)
    assert second_session.model == "claude-opus-5-5"
    assert second_session.thinking_effort == "medium"


def test_antigravity_items_watch_conversation_db_for_late_model_writes(tmp_path) -> None:
    from openprogram.state.store.session.external_import import app_sync

    home = tmp_path / "antigravity"
    _transcript(home, "c-watch", [
        ASK,
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ok"},
    ])
    db = _database(home, "c-watch", [_generator("gemini-4-neon", 1)])
    [item] = app_sync._antigravity_items([home])
    assert db in item.extra_logs
