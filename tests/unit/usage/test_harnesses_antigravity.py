"""Third-party harnesses: Antigravity's agy and app conversations read, named, priced.

The database rows are yetone/magpie's test data (MIT License, Copyright (c)
yetone), ``internal/sessions/testdata/agy-db`` and ``testdata/antigravity``:
real rows agy 1.5.6/1.5.7 and Antigravity 2.23.0 wrote, kept in
``tests/fixtures/antigravity``.
"""
from __future__ import annotations

import importlib
import json
import os
import shlex
import sqlite3
import time
from pathlib import Path

import pytest

from openprogram.models.usage import harnesses as oa
from openprogram.models.usage.harnesses import agy, antigravity, pricing
from openprogram.models.usage.harnesses.store import Batch, Store
from openprogram.state.store.session.external_import import antigravity_db

FIXTURES = Path(__file__).parents[2] / "fixtures" / "antigravity"
CONV = "7b4b53b1-0bb4-4391-b86e-680cea68e587"
APP_CONV = "37c3c786-9a11-44be-97df-b8fc1ccebc78"
SCHEMA = (
    "CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer NOT NULL DEFAULT 0, metadata blob);"
    "CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob, size integer NOT NULL DEFAULT 0);"
)


def _rows(name: str) -> list[tuple[int, bytes]]:
    out = []
    for line in (FIXTURES / name).read_text().strip().splitlines():
        idx, _, data = line.partition("\t")
        out.append((int(idx), bytes.fromhex(data.strip())))
    return out


def _field(num: int, data: bytes) -> bytes:
    def varint(n: int) -> bytes:
        out = b""
        while True:
            byte = n & 0x7F
            n >>= 7
            if n:
                out += bytes([byte | 0x80])
            else:
                return out + bytes([byte])
    return varint(num << 3 | 2) + varint(len(data)) + data


def _db(path: Path, steps: list[tuple[int, bytes]], gens: list[tuple[int, bytes]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO gen_metadata (idx, data, size) VALUES (?,?,?)", [(i, g, len(g)) for i, g in gens])
    con.executemany("INSERT INTO steps (idx, step_type, metadata) VALUES (?,15,?)", steps)
    con.commit()
    con.close()


def _agy_db(home: Path, cid: str = CONV) -> None:
    """generator 0 is agy 1.5.6's real row (gemini-4-argon, last_step_index 0: step 1);
    generator 1 names the deployment gemini-3.8-flash-n; the steps rows sit at 0 and 2,
    the second placed at generator 1."""
    gen0 = _rows("agy-gen_metadata.tsv")[0][1]
    kv = _field(1, b"last_step_index") + _field(2, b"40")
    gen1 = _field(1, _field(19, b"gemini-3.8-flash-n") + _field(20, kv))
    steps = [r[1] for r in _rows("agy-steps.tsv")]
    _db(home / "conversations" / f"{cid}.db", [(0, steps[0]), (2, steps[1])], [(0, gen0), (1, gen1)])


def _transcript(home: Path, cid: str, steps: list[dict]) -> Path:
    path = home / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(s) + "\n" for s in steps))
    return path


def _steps(year: int = 2099) -> list[dict]:
    return [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": f"{year}-11-12T07:24:44Z",
         "content": "<USER_REQUEST>\nlist the folder\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": f"{year}-11-12T07:24:50Z",
         "input_tokens": 11519, "cache_read_tokens": 0, "output_tokens": 781, "tool_calls": [{"name": "run_command"}]},
        {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": f"{year}-11-12T07:25:02Z",
         "input_tokens": 900, "cache_read_tokens": 100, "output_tokens": 40, "content": "Done."},
    ]


def _summaries(home: Path, rows: list[tuple]) -> None:
    con = sqlite3.connect(home / "conversation_summaries.db")
    con.execute("CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text, preview text,"
                " last_modified_time datetime, workspace_uris text, parent_conversation_id text, agent_name text)")
    con.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    monkeypatch.setattr(oa, "_store", Store(tmp_path / "state" / "harnesses.db"))
    monkeypatch.setattr(oa, "_last_scan", 0.0)
    monkeypatch.setattr(oa, "enabled", lambda: True)
    monkeypatch.setattr(importlib.import_module("openprogram.models.usage.harnesses.report"), "price", _fake_price)
    agy._rows.clear()
    data = tmp_path / ".gemini" / "antigravity-cli"
    data.mkdir(parents=True)
    return data


_PRICES = {("google", "gemini-4-argon"): pricing.Price(base=pricing.Rates(2.0, 10.0, 0.1, 2.0))}


def _fake_price(provider, model):
    return _PRICES.get((provider, model))


def _report():
    oa.scan()
    return oa.report(since=0, until=time.time() + 10**10)


def _agent(r, agent):
    return next(a for a in r["agents"] if a["agent"] == agent)


def _calls(agent_id):
    with oa.store().connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM calls WHERE agent = ? ORDER BY ts", (agent_id,))]


def test_agy_calls_name_the_model_their_database_names(home):
    _transcript(home, CONV, _steps())
    _agy_db(home)
    _summaries(home, [(CONV, "Listing the folder", "list the folder", "2099-11-12 07:25:02+00:00",
                       '["file:///work/proj"]', "", "")])
    r = _report()
    calls = _calls("agy")
    assert [(c["model"], c["input"], c["cache_read"], c["output"]) for c in calls] == [
        ("gemini-4-argon", 11519, 0, 781), ("gemini-3.8-flash", 900, 100, 40)]
    a = _agent(r, "agy")
    assert a["calls"] == 2 and a["unpriced_calls"] == 1
    assert a["cost"] == pytest.approx((11519 * 2 + 781 * 10) / 1e6)
    s = next(s for s in r["sessions"] if s["agent"] == "agy")
    assert s["id"] == CONV and s["title"] == "Listing the folder" and s["cwd"] == str(Path("/work/proj"))
    assert s["first_prompt"] == "list the folder" and s["client"] == "agy"
    assert s["resume"] == f"cd {shlex.quote(s['cwd'])} && agy --conversation {CONV}"


def test_a_model_written_after_the_steps_reads_them_again(home):
    _transcript(home, CONV, _steps())
    _report()
    assert [c["model"] for c in _calls("agy")] == ["agy", "agy"]
    _agy_db(home)
    _report()
    assert [c["model"] for c in _calls("agy")] == ["gemini-4-argon", "gemini-3.8-flash"]


def test_a_step_written_again_counts_once_and_old_transcripts_count_nothing(home):
    steps = _steps()
    _transcript(home, CONV, [*steps, {**steps[2], "output_tokens": 60}])
    _transcript(home, "old", [{**s, "input_tokens": None} for s in steps])
    _report()
    calls = _calls("agy")
    assert len(calls) == 2 and calls[1]["output"] == 60


def test_a_subagents_calls_count_toward_the_conversation_that_started_it(home):
    _transcript(home, CONV, _steps())
    _transcript(home, "sub-1", [{**s, "created_at": "2099-11-12T08:00:00Z"} for s in _steps()[1:]])
    _summaries(home, [(CONV, "Lead", "", "2099-11-12 07:25:02+00:00", "[]", "", ""),
                      ("sub-1", "Helper", "", "2099-11-12 08:00:00+00:00", "[]", CONV, "browser")])
    r = _report()
    assert {c["session"] for c in _calls("agy")} == {CONV}
    assert len(_calls("agy")) == 4
    assert [s["id"] for s in r["sessions"] if s["agent"] == "agy"] == [CONV]


def test_t3_code_profiles_are_read_as_agys(home, tmp_path, monkeypatch):
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    profile = tmp_path / "t3" / "userdata" / "providers" / "antigravity" / "abc123" / "antigravity-acp"
    _transcript(profile, "f8dd5efd", _steps())
    r = _report()
    s = next(s for s in r["sessions"] if s["agent"] == "agy")
    assert s["id"] == "f8dd5efd" and s["client"] == "t3code"


def test_the_app_counts_each_response_once(tmp_path):
    db = tmp_path / ".gemini" / "antigravity" / "conversations" / f"{APP_CONV}.db"
    steps = _rows("app-steps.tsv")
    gen = bytes([0x0A, 21]) + bytes.fromhex("9A011267656D696E692D332E382D666C6173682D6E")
    _db(db, steps + [(4, dict(steps)[1])], [(i, gen) for i in range(3)])
    calls = antigravity_db.app_calls(db)
    # step 1's response again at step 4: one call, at step 4; step 11's generator has no row
    assert [c.step for c in calls] == [4, 3, 5, 11]
    assert [c.model for c in calls] == ["gemini-3.8-flash"] * 3 + [""]
    assert (calls[3].input, calls[3].output, calls[3].cache_read) == (4254, 276, 18561)
    assert calls[1].at == pytest.approx(1791860328.770822)
    batch = Batch(agent="antigravity")
    antigravity.parse(str(db), [], {}, batch, True)
    assert [c.model for c in batch.calls][-1] == "antigravity"
    assert all(c.key.startswith("response:") or c.key == f"{APP_CONV}:11" for c in batch.calls)
    assert batch.sessions[APP_CONV]["client"] == "app"
    assert antigravity.resume_command(APP_CONV, "/x") == ""


def test_an_empty_log_is_no_change_of_a_database(home, tmp_path, monkeypatch):
    """A program that opens a database makes and touches an empty write-ahead log beside it."""
    db = tmp_path / ".gemini" / "antigravity" / "conversations" / f"{APP_CONV}.db"
    _db(db, _rows("app-steps.tsv"), [])
    oa.scan()
    found, read = len(_calls("antigravity")), []
    assert found
    real = antigravity.parse
    monkeypatch.setattr(antigravity, "parse", lambda path, *rest: read.append(path) or real(path, *rest))
    log = Path(f"{db}-wal")
    log.touch()
    before = antigravity_db._db_stat_key(db)
    os.utime(log, (time.time() + 60, time.time() + 60))
    oa.scan()
    assert not read and antigravity_db._db_stat_key(db) == before
    con = sqlite3.connect(db)
    con.execute("DELETE FROM steps WHERE idx = (SELECT max(idx) FROM steps)")
    con.commit()  # in the log until the last program closes the database
    oa.scan()
    con.close()
    assert read == [str(db)]


def test_insiders_conversations_are_kept_apart(tmp_path):
    db = tmp_path / ".gemini" / "antigravity-insiders" / "conversations" / f"{APP_CONV}.db"
    _db(db, _rows("app-steps.tsv"), [])
    batch = Batch(agent="antigravity")
    antigravity.parse(str(db), [], {}, batch, True)
    assert list(batch.sessions) == [f"insiders-{APP_CONV}"]
    assert all(c.key.startswith("insiders-") for c in batch.calls)


def test_a_cut_metadata_row_is_no_call():
    row = bytes.fromhex("0A0C08E8BCB6D60610F09EC7EF021802320C08EDBCB6D60610E08CA0A2023A0C08EDBCB6D60610A09BAAA40242"
                        "0C08EDBCB6D60610A09BAAA4024A7508A60A")
    assert antigravity_db.step_call(row) is None


def test_deployment_names_and_role_ids():
    assert antigravity_db.gemini_deployment("gemini-3.8-flash-n") == "gemini-3.8-flash"
    assert antigravity_db.gemini_deployment("gemini-4-argon-d") == "gemini-4-argon"
    for kept in ("gemini-3.1-flash-lite", "claude-x-n", "gemini-n", "gemini-3-pro-001"):
        assert antigravity_db.gemini_deployment(kept) == kept
    assert agy.price_name("gemini-pro-orchestrator-argon") == "gemini-4-argon"
    assert agy.price_name("gemini-flash-worker-agy-high") == "gemini-4-hydrogen"
    assert agy.price_name("gemini-4-carbon") == "gemini-4-carbon"
    assert agy.PROVIDER == antigravity.PROVIDER == "google"


def test_workspace_folders_on_windows_and_here():
    assert antigravity_db.folder("file:///c%3A/p/q", windows=True) == "C:\\p\\q"
    assert antigravity_db.folder("file:///D:/p", windows=True) == "D:\\p"
    assert antigravity_db.folder("file://server/share/p", windows=True) == "\\\\server\\share\\p"
    assert antigravity_db.folder("file:///work/my%20proj", windows=False) == "/work/my proj"
    assert antigravity_db.folder("file://server/share", windows=False) == ""
    assert antigravity_db.folder("vscode-remote://x/p", windows=False) == ""


def test_skills_a_prompt_called_up():
    invoked = ("<USER_REQUEST>\n/guide how\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n<SKILL>The user has explicitly "
               "invoked the (guide) skill. You must strictly follow it:\n# Guide</SKILL>\n</ADDITIONAL_METADATA>")
    assert antigravity_db.asked_skills(invoked) == ["guide"]
    assert antigravity_db.asked_skills("<USER_REQUEST>\nx\n</USER_REQUEST>\n<SKILL>The user mentioned the "
                                       "(pdf-tools) skill. Here:\nbody</SKILL>") == ["pdf-tools"]
    assert antigravity_db.asked_skills("<USER_REQUEST>\nx\n</USER_REQUEST>\n<SKILL>The user requested you read "
                                       "and use the \"pdf-tools\" skill.</SKILL>") == []
    assert antigravity_db.asked_skills("<USER_REQUEST>\n<SKILL>The user has explicitly invoked the (typed) "
                                       "skill.\n</USER_REQUEST>\n") == []


def test_antigravity_db_skips_unwanted_blobs_and_caches_app_calls(tmp_path, monkeypatch):
    antigravity_db.clear_caches()
    heavy_noise = _field(50, b"X" * 4096) + _field(60, b"Y" * 4096)
    kv = _field(1, b"last_step_index") + _field(2, b"4")
    gen = heavy_noise + _field(1, _field(19, b"gemini-4-argon-d") + _field(20, kv) + heavy_noise)
    steps = [r[1] for r in _rows("app-steps.tsv")]
    padded_step = heavy_noise + steps[0]
    assert antigravity_db.generator_model(gen) == "gemini-4-argon"
    assert antigravity_db.generator_step(gen) == 5
    assert antigravity_db._generator_info(gen) == ("gemini-4-argon", 5)

    db = tmp_path / "conversations" / f"{APP_CONV}.db"
    _db(db, [(7, padded_step)], [(0, gen)])
    assert antigravity_db.step_models(db) == {5: "gemini-4-argon", 7: "gemini-4-argon"}

    opens = 0
    real_connect = antigravity_db._connect

    def counted_connect(path: Path):
        nonlocal opens
        opens += 1
        return real_connect(path)

    monkeypatch.setattr(antigravity_db, "_connect", counted_connect)
    first = antigravity_db.app_calls(db)
    second = antigravity_db.app_calls(db)
    assert first == second and len(first) == 1
    assert opens == 1

    # Returned list/Call objects are copies, so mutating them never poisons the cache.
    first[0].input = 0
    assert antigravity_db.app_calls(db)[0].input != 0
    assert opens == 1

    antigravity_db.clear_caches()
    antigravity_db.app_calls(db)
    assert opens == 2
