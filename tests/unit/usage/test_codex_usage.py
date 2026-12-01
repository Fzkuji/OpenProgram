"""Codex's rollouts counted as magpie counts them (``internal/sessions/
codex_usage.go``, ``codex_fork.go``, ``codex.go``, ``codex_resume.go``):
a fork's copied history once, a compaction's call, a subagent under its
lead, and a resume on the provider the thread was saved on."""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from openprogram.models.usage import harnesses as oa
from openprogram.models.usage.harnesses.store import Store


@pytest.fixture
def homes(tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    (codex / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setattr(oa, "_store", Store(tmp_path / "state" / "harnesses.db"))
    monkeypatch.setattr(oa, "_last_scan", 0.0)
    monkeypatch.setattr(oa, "enabled", lambda: True)
    return None, codex


def _report():
    oa.scan()
    return oa.report(since=0, until=time.time() + 10**10)


def _agent(r, agent):
    return next(a for a in r["agents"] if a["agent"] == agent)


def _ts(minute: int) -> str:
    return f"2099-01-01T00:{minute:02d}:00.000Z"


def _codex_file(codex, name, lines):
    path = codex / "sessions" / "2099" / "01" / "01" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in lines))
    return path


def _meta(tid):
    return {"type": "session_meta", "timestamp": _ts(0),
            "payload": {"id": tid, "cwd": "/work/api", "originator": "codex_cli_rs"}}


def _turn(model="gpt-test"):
    return {"type": "turn_context", "timestamp": _ts(0), "payload": {"model": model}}


def _usage(inp, cached, out):
    return {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
            "output_tokens": out, "total_tokens": inp + out}


def _count(minute, last, total):
    return {"type": "event_msg", "timestamp": _ts(minute), "payload": {
        "type": "token_count", "info": {"last_token_usage": last, "total_token_usage": {"total_tokens": total}}}}


def _turn_of(turn_id, model="gpt-test", minute=0):
    return {"type": "turn_context", "timestamp": _ts(minute), "payload": {"turn_id": turn_id, "model": model}}


def test_a_fork_counts_its_copied_history_once_and_its_own_calls(homes):
    _, codex = homes
    _codex_file(codex, "rollout-2099-01-01T00-00-00-p1.jsonl", [
        _meta("p1"), _turn_of("a"), _count(1, _usage(100, 0, 10), 110), _count(2, _usage(200, 0, 20), 330)])
    fork = _meta("f1")
    fork["payload"]["forked_from_id"] = "p1"
    # the copies are stamped when the fork wrote them, not when the parent did
    _codex_file(codex, "rollout-2099-01-01T00-09-00-f1.jsonl", [
        fork, _meta("p1"), _turn_of("a", minute=9), _count(9, _usage(100, 0, 10), 110),
        _count(9, _usage(200, 0, 20), 330),
        _turn_of("b", minute=10), _count(10, _usage(300, 0, 30), 660)])
    a = _agent(_report(), "codex")
    assert a["calls"] == 3 and a["output_tokens"] == 60


def test_a_compaction_counts_its_call_once_with_its_record(homes):
    _, codex = homes
    record = {"response_id": "cmp1", "usage": _usage(1000, 0, 50)}
    _codex_file(codex, "rollout-2099-01-01T00-00-00-c1.jsonl", [
        _meta("c1"), _turn(),
        {"type": "token_usage_record", "timestamp": _ts(1), "payload": {"response_id": "r1", "usage": _usage(10, 0, 1)}},
        {"type": "compacted", "timestamp": _ts(2), "payload": {
            "message": "", "compaction_response_id": "cmp1", "latest_token_usage_record": record}},
        {"type": "token_usage_record", "timestamp": _ts(2), "payload": record}])
    a = _agent(_report(), "codex")
    assert a["calls"] == 2 and a["output_tokens"] == 51


def test_each_call_is_its_turns_model_and_a_subagent_counts_under_its_lead(homes):
    _, codex = homes
    _codex_file(codex, "rollout-2099-01-01T00-00-00-l1.jsonl", [
        _meta("l1"), _turn("gpt-test"),
        {"type": "token_usage_record", "timestamp": _ts(1), "payload": {"response_id": "r1", "usage": _usage(10, 0, 1)}},
        _turn("gpt-other"),
        {"type": "token_usage_record", "timestamp": _ts(2), "payload": {"response_id": "r2", "usage": _usage(10, 0, 1)}}])
    sub = _meta("s1")
    sub["payload"]["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": "l1", "depth": 1}}}
    _codex_file(codex, "rollout-2099-01-01T00-01-00-s1.jsonl", [
        sub, _turn(),
        {"type": "token_usage_record", "timestamp": _ts(3), "payload": {"response_id": "r3", "usage": _usage(10, 0, 1)}}])
    r = _report()
    assert _agent(r, "codex")["calls"] == 3
    assert [s["id"] for s in r["sessions"] if s["agent"] == "codex"] == ["l1"]
    models = {m["model"] for m in r["by_model"] if m["agent"] == "codex"}
    assert models == {"gpt-test", "gpt-other"}


def test_a_resume_names_the_provider_the_thread_was_saved_on(homes):
    from openprogram.models.usage.harnesses import codex as reader
    _, codex = homes
    with sqlite3.connect(codex / "state_5.sqlite") as connection:
        connection.execute("CREATE TABLE threads (id TEXT, model_provider TEXT)")
        connection.executemany("INSERT INTO threads VALUES (?,?)",
                               [("t1", "openprogram"), ("t2", "openai"), ("t3", "gone")])
    (codex / "config.toml").write_text('model_provider = "openai"\n[model_providers.openprogram]\nname = "x"\n')
    assert reader.resume_command("t1", "/w") == "cd /w && codex resume -c model_provider=openprogram t1"
    assert reader.resume_command("t2", None) == "codex resume t2"
    assert reader.resume_command("t3", None) == "codex resume t3"
