"""Manual ``/compact`` for Codex and external harness conversations."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import Model
from openprogram.runtime.conversation.turn_runtime import titles as title_module
from openprogram.runtime.harnesses import handoff
from tests.component.runtime.harnesses.fake_program import install

FAKE = Path(__file__).with_name("fake_codex_app_server.py")


def _stub_model(provider: str = "openai", model_id: str = "gpt-fake") -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="completion",
        provider=provider,
        base_url="https://x.example",
        max_tokens=4096,
        context_window=200_000,
    )


def _seed_messages(db, session_id: str, count: int = 20, *, head_branch: str | None = None) -> str:
    last = None
    for i in range(count):
        mid = f"m{i}"
        db.append_message(session_id, {
            "id": mid,
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"turn {i} discussion " * 25,
            "timestamp": float(i + 1),
            "predecessor": last,
        })
        last = mid
    if head_branch is None:
        db.set_head(session_id, last)
    return str(last)


@pytest.fixture
def codex_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openprogram.runtime.harnesses.codex import client
    import openprogram.runtime.context.engine as context_engine_mod
    import openprogram.runtime.context.session_database as session_db
    import openprogram.runtime.context.token_accounting.usage as usage_mod
    import openprogram.state.store.session.session_store as session_store_module
    from openprogram.runtime.context.token_accounting.usage import UsageTracker
    from openprogram.state.store.session.session_store import SessionStore

    binary = install(tmp_path / "codex", FAKE)
    log = tmp_path / "codex.log"
    scenario = tmp_path / "scenario.json"
    monkeypatch.setenv("OPENPROGRAM_CODEX_BINARY", str(binary))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_CODEX_STATE", str(tmp_path / "turns"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))

    pool = client.ProcessPool()
    monkeypatch.setattr(client, "_pool", pool)

    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("s1", "main")
    monkeypatch.setattr(session_db, "default_db", lambda: sessions)
    monkeypatch.setattr(session_store_module.shared, "_default_store", sessions)
    monkeypatch.setattr(session_db, "turn_store", lambda _sid: sessions)

    tracker = UsageTracker()
    monkeypatch.setattr(usage_mod, "default_tracker", tracker)
    monkeypatch.setattr(context_engine_mod.default_engine, "usage", tracker)

    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
        lambda *_a, **_k: {"workdir": str(workdir)},
    )
    monkeypatch.setattr(title_module, "_load_agent_profile", lambda agent_id: {
        "id": agent_id, "system_prompt": "", "tools": [],
    })

    def lines(direction=None, method=None):
        if not log.exists():
            return []
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        return [
            row for row in rows
            if (direction is None or row["dir"] == direction)
            and (method is None or row.get("method") == method)
        ]

    env = SimpleNamespace(
        tmp=tmp_path,
        log=lines,
        scenario=scenario,
        sessions=sessions,
        pool=pool,
        tracker=tracker,
        script=lambda turns: scenario.write_text(json.dumps(turns)),
    )
    try:
        yield env
    finally:
        pool.close_all()


def test_codex_native_compact_resumes_thread_updates_usage_and_preserves_seen(codex_env):
    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=4)
    branch_id = db.get_session("s1")["active_branch_id"]
    db.update_session("s1", provider_override="codex-harness", model_override="gpt-fake")
    codex_env.tracker.record_turn("s1", usage={"context_tokens": 120_000, "input_tokens": 120_000, "output_tokens": 500})
    handoff.write_record(db, "s1", "codex-harness", branch_id, {
        "thread_id": "thread-existing",
        "seen": last,
        "own_turns": ["turn-prev"],
    })
    codex_env.script([[
        {"send": {"method": "item/started", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
            "item": {"type": "contextCompaction", "id": "cc-1"},
        }}},
        {"send": {"method": "item/completed", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
            "item": {"type": "contextCompaction", "id": "cc-1"},
        }}},
        {"send": {"method": "thread/compacted", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
        }}},
        {"send": {"method": "thread/tokenUsage/updated", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
            "tokenUsage": {"last": {"inputTokens": 24_000, "outputTokens": 0}, "modelContextWindow": 272_000},
        }}},
    ]])

    events: list[dict] = []
    res = title_module.trigger_compaction("s1", agent_id="main", on_event=events.append)

    assert res["native_harness"] is True
    assert res["summary_id"] == ""
    assert res["tokens_before"] == 120_000
    assert res["tokens_after"] == 24_000

    resumes = codex_env.log("in", "thread/resume")
    assert len(resumes) == 1
    assert resumes[0]["params"]["threadId"] == "thread-existing"
    compacts = codex_env.log("in", "thread/compact/start")
    assert len(compacts) == 1
    assert compacts[0]["params"]["threadId"] == "thread-existing"

    frames = [e["data"] for e in events if e.get("type") == "chat_response"]
    types = [f["type"] for f in frames]
    assert "compaction_started" in types
    assert "context_usage" in types
    assert types[-1] == "compaction_finished"
    finished = frames[-1]
    assert finished["no_op"] is False
    assert finished["harness"] == "codex-harness"
    assert finished["harness_label"] == "Codex"
    assert finished["tokens_before"] == 120_000
    assert finished["tokens_after"] == 24_000

    # Usage tracker reflects reduced occupancy and increments compaction count.
    usage = codex_env.tracker.get("s1")
    assert usage.last_prompt_tokens == 24_000
    assert usage.compaction_count >= 1

    # Thread record keeps `seen` intact while appending the compaction turn id.
    rec = handoff.read_records(db, "s1", "codex-harness")[branch_id]
    assert rec["thread_id"] == "thread-existing"
    assert rec["seen"] == last
    assert "turn-prev" in rec["own_turns"]
    assert "turn-0" in rec["own_turns"]


def test_codex_native_compact_cancellation_sends_interrupt(codex_env):
    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=4)
    branch_id = db.get_session("s1")["active_branch_id"]
    db.update_session("s1", provider_override="codex-harness", model_override="gpt-fake")
    handoff.write_record(db, "s1", "codex-harness", branch_id, {
        "thread_id": "thread-cancel",
        "seen": last,
    })
    codex_env.script([[
        {"wait_for": "turn/interrupt"},
        {"complete": "interrupted"},
    ]])

    cancel = threading.Event()
    events: list[dict] = []

    def _trigger_cancel() -> None:
        while not any(e["data"].get("type") == "compaction_started" for e in events):
            time.sleep(0.02)
        cancel.set()

    stopper = threading.Thread(target=_trigger_cancel, daemon=True)
    stopper.start()
    res = title_module.trigger_compaction("s1", agent_id="main", on_event=events.append, cancel_event=cancel)
    stopper.join(timeout=5)

    assert res["cancelled"] is True
    assert len(codex_env.log("in", "turn/interrupt")) == 1
    failed = [e["data"] for e in events if e["data"].get("type") == "compaction_failed"]
    assert len(failed) == 1
    assert failed[0]["cancelled"] is True
    assert failed[0]["user_initiated"] is True


def test_codex_native_compact_failure_emits_compaction_failed(codex_env):
    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=4)
    branch_id = db.get_session("s1")["active_branch_id"]
    db.update_session("s1", provider_override="codex-harness", model_override="gpt-fake")
    handoff.write_record(db, "s1", "codex-harness", branch_id, {
        "thread_id": "thread-fail",
        "seen": last,
    })
    codex_env.script([[
        {"complete": "failed", "error": {"message": "upstream overloaded", "codexErrorInfo": "serverOverloaded"}},
    ]])

    events: list[dict] = []
    res = title_module.trigger_compaction("s1", agent_id="main", on_event=events.append)

    assert "upstream overloaded" in res["error"]
    failed = [e["data"] for e in events if e["data"].get("type") == "compaction_failed"]
    assert len(failed) == 1
    assert failed[0]["cancelled"] is False
    assert "upstream overloaded" in failed[0]["error"]


def test_codex_native_compact_forks_branch_without_mutating_parent(codex_env):
    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=4)
    codex_env.tracker.record_turn("s1", usage={"context_tokens": 60_000, "input_tokens": 60_000, "output_tokens": 500})
    # Parent branch "main" holds thread-parent; active branch "b2" forks from it.
    handoff.write_record(db, "s1", "codex-harness", "main", {
        "thread_id": "thread-parent",
        "seen": last,
    })
    db.update_session(
        "s1",
        active_branch_id="b2",
        provider_override="codex-harness",
        model_override="gpt-fake",
        branch_refs={
            "main": {"head_id": last},
            "b2": {"head_id": last, "provider_override": "codex-harness", "model_override": "gpt-fake"},
        },
    )
    codex_env.script([[
        {"send": {"method": "thread/tokenUsage/updated", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
            "tokenUsage": {"last": {"inputTokens": 12_000, "outputTokens": 0}, "modelContextWindow": 272_000},
        }}},
    ]])

    events: list[dict] = []
    res = title_module.trigger_compaction("s1", agent_id="main", on_event=events.append)

    assert res["native_harness"] is True
    assert res["tokens_before"] == 60_000
    assert res["tokens_after"] == 12_000
    assert len(codex_env.log("in", "thread/fork")) == 1
    compacts = codex_env.log("in", "thread/compact/start")
    assert len(compacts) == 1
    assert compacts[0]["params"]["threadId"] != "thread-parent"

    records = handoff.read_records(db, "s1", "codex-harness")
    assert records["main"]["thread_id"] == "thread-parent"
    assert records["b2"]["thread_id"] == compacts[0]["params"]["threadId"]
    assert records["b2"]["seen"] == last


def test_codex_native_compact_unseeded_usage_accepts_codex_tokens_after_above_local_estimate(codex_env):
    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=4)
    branch_id = db.get_session("s1")["active_branch_id"]
    db.update_session("s1", provider_override="codex-harness", model_override="gpt-fake")
    handoff.write_record(db, "s1", "codex-harness", branch_id, {
        "thread_id": "thread-unseeded",
        "seen": last,
    })
    # No prior _usage recorded: tokens_before falls back to OpenProgram's local
    # estimate, which may be smaller than Codex's own compacted prompt size.
    codex_env.script([[
        {"send": {"method": "thread/compacted", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
        }}},
        {"send": {"method": "thread/tokenUsage/updated", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
            "tokenUsage": {"last": {"inputTokens": 25_000, "outputTokens": 0}, "modelContextWindow": 272_000},
        }}},
    ]])

    events: list[dict] = []
    res = title_module.trigger_compaction("s1", agent_id="main", on_event=events.append)

    assert res["native_harness"] is True
    assert res["tokens_before"] < 25_000
    assert res["tokens_after"] == 25_000
    frames = [e["data"] for e in events if e.get("type") == "chat_response"]
    usage_frames = [f for f in frames if f["type"] == "context_usage"]
    assert len(usage_frames) == 1
    assert usage_frames[0]["context_tokens"] == 25_000
    assert frames[-1]["type"] == "compaction_finished"
    assert frames[-1]["tokens_after"] == 25_000
    assert codex_env.tracker.get("s1").last_prompt_tokens == 25_000


def test_codex_native_compact_seeded_usage_ignores_non_shrinking_token_update(codex_env):
    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=4)
    branch_id = db.get_session("s1")["active_branch_id"]
    db.update_session("s1", provider_override="codex-harness", model_override="gpt-fake")
    codex_env.tracker.record_turn("s1", usage={"context_tokens": 60_000, "input_tokens": 60_000, "output_tokens": 500})
    handoff.write_record(db, "s1", "codex-harness", branch_id, {
        "thread_id": "thread-stale",
        "seen": last,
    })
    # When recorded Codex usage exists, a non-shrinking tokenUsage update is
    # treated as stale pre-compaction usage and ignored.
    codex_env.script([[
        {"send": {"method": "thread/compacted", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
        }}},
        {"send": {"method": "thread/tokenUsage/updated", "params": {
            "threadId": "$THREAD", "turnId": "$TURN",
            "tokenUsage": {"last": {"inputTokens": 60_000, "outputTokens": 0}, "modelContextWindow": 272_000},
        }}},
    ]])

    events: list[dict] = []
    res = title_module.trigger_compaction("s1", agent_id="main", on_event=events.append)

    assert res["native_harness"] is True
    assert res["tokens_before"] == 60_000
    assert res["tokens_after"] == 0
    frames = [e["data"] for e in events if e.get("type") == "chat_response"]
    assert not any(f["type"] == "context_usage" for f in frames)
    assert frames[-1]["type"] == "compaction_finished"
    assert frames[-1]["tokens_before"] == 60_000
    assert frames[-1]["tokens_after"] == 0
    assert codex_env.tracker.get("s1").compaction_count >= 1


def test_codex_gateway_model_without_thread_falls_back_to_dag_and_resets_branch(
    codex_env, monkeypatch: pytest.MonkeyPatch,
):
    db = codex_env.sessions
    _seed_messages(db, "s1", count=20)
    db.update_session(
        "s1",
        provider_override="codex-harness",
        model_override="openprogram:anthropic/claude-sonnet-test",
    )

    seen_models: list[str] = []

    def _fake_resolve(profile, override=None):
        seen_models.append(str(override or ""))
        if override == "anthropic/claude-sonnet-test":
            return _stub_model("anthropic", "claude-sonnet-test")
        raise RuntimeError(f"unexpected model {override!r}")

    monkeypatch.setattr(title_module, "_resolve_model", _fake_resolve)

    async def _fake_summary(*_args, **_kwargs):
        return "gateway fallback summary"

    monkeypatch.setattr("openprogram.runtime.context.engine.default_engine.summarizer._llm_summary", _fake_summary)

    events: list[dict] = []
    res = title_module.trigger_compaction(
        "s1", agent_id="main", on_event=events.append, keep_recent_tokens=200,
    )

    assert seen_models == ["anthropic/claude-sonnet-test"]
    assert res["summary_id"]
    assert "gateway fallback summary" in res["summary"]
    branch_id = db.get_session("s1")["active_branch_id"]
    records = handoff.read_records(db, "s1", "codex-harness")
    assert records[branch_id] == {"compacted": True}


def test_non_codex_harness_dag_compaction_resets_thread_for_summary_handoff(
    codex_env, monkeypatch: pytest.MonkeyPatch,
):
    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=20)
    branch_id = db.get_session("s1")["active_branch_id"]
    db.update_session("s1", provider_override="claude-code-harness", model_override="sonnet")
    handoff.write_record(db, "s1", "claude-code-harness", branch_id, {
        "thread_id": "claude-old-session",
        "seen": last,
    })

    monkeypatch.setattr(
        "openprogram.models.providers.streaming.background_llm.background_model",
        lambda: ("openai", "gpt-direct"),
    )
    monkeypatch.setattr(
        title_module,
        "_resolve_model",
        lambda profile, override=None: _stub_model("openai", "gpt-direct") if override == "openai/gpt-direct" else None,
    )

    async def _fake_summary(*_args, **_kwargs):
        return "claude conversation compacted recap"

    monkeypatch.setattr("openprogram.runtime.context.engine.default_engine.summarizer._llm_summary", _fake_summary)

    events: list[dict] = []
    res = title_module.trigger_compaction(
        "s1", agent_id="main", on_event=events.append, keep_recent_tokens=200,
    )
    assert res["summary_id"]

    # Next turn must NOT resume claude-old-session; it starts fresh with summary in handoff.
    from openprogram.runtime.context.compaction.persistence import rendered_history
    rendered = rendered_history(db, "s1", last)
    records = handoff.read_records(db, "s1", "claude-code-harness")
    plan = handoff.plan_thread(records, branch_id, rendered)
    assert plan.action == "start"
    text = handoff.handoff_text(plan.missed)
    assert "Summary of earlier conversation:" in text
    assert "claude conversation compacted recap" in text


def test_non_codex_harness_without_direct_model_emits_clear_compaction_failed(
    codex_env, monkeypatch: pytest.MonkeyPatch,
):
    db = codex_env.sessions
    _seed_messages(db, "s1", count=6)
    db.update_session("s1", provider_override="claude-code-harness", model_override="sonnet")

    monkeypatch.setattr(
        "openprogram.models.providers.streaming.background_llm.background_model",
        lambda: None,
    )
    monkeypatch.setattr(
        title_module,
        "_resolve_model",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("should not resolve harness model")),
    )

    events: list[dict] = []
    res = title_module.trigger_compaction("s1", agent_id="main", on_event=events.append)

    assert "Claude Code" in res["error"]
    assert "Settings → Model Services" in res["error"]
    failed = [e["data"] for e in events if e["data"].get("type") == "compaction_failed"]
    assert len(failed) == 1
    assert failed[0]["user_initiated"] is True
    assert failed[0]["error"] == res["error"]


def test_codex_compacts_no_thread_while_settings_of_the_folder_wait(codex_env, monkeypatch):
    from openprogram.state.store.project import folder_trust

    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=4)
    db.update_session("s1", provider_override="codex-harness", model_override="gpt-fake")
    handoff.write_record(db, "s1", "codex-harness", db.get_session("s1")["active_branch_id"],
                         {"thread_id": "thread-existing", "seen": last, "own_turns": []})
    settings = codex_env.tmp / "work" / ".codex" / "config.toml"
    settings.parent.mkdir()
    settings.write_text("x = 1")
    from openprogram.state.user import config as user_config
    monkeypatch.delenv(folder_trust.ENVIRONMENT)
    orig_read = user_config.read_config_value
    monkeypatch.setattr(
        user_config, "read_config_value",
        lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
    )
    events: list[dict] = []
    title_module.trigger_compaction("s1", agent_id="main", on_event=events.append)
    [failed] = [e["data"] for e in events if e.get("data", {}).get("type") == "compaction_failed"]
    assert ".codex/config.toml" in str(failed) and not codex_env.log("in", "thread/resume")


def test_codex_native_compact_active_writer_lock_preserves_thread_binding(codex_env, monkeypatch):
    from openprogram.runtime.harnesses.codex import engine

    monkeypatch.setattr(engine, "RESUME_RETRY_DELAYS", (0.01,))
    db = codex_env.sessions
    last = _seed_messages(db, "s1", count=4)
    branch_id = db.get_session("s1")["active_branch_id"]
    db.update_session("s1", provider_override="codex-harness", model_override="gpt-fake")
    handoff.write_record(db, "s1", "codex-harness", branch_id, {
        "thread_id": "thread-locked",
        "seen": last,
        "own_turns": ["turn-prev"],
    })
    monkeypatch.setenv("FAKE_CODEX_RESUME_ERROR", "thread thread-locked already has an active writer")

    events: list[dict] = []
    res = title_module.trigger_compaction("s1", agent_id="main", on_event=events.append)

    assert res["native_harness"] is True
    assert "active writer lock" in res["error"]
    failed = [e["data"] for e in events if e["data"].get("type") == "compaction_failed"]
    assert len(failed) == 1
    # Must NOT fall back to DAG compaction or reset_branch (which would wipe thread_id).
    rec = handoff.read_records(db, "s1", "codex-harness")[branch_id]
    assert rec["thread_id"] == "thread-locked"
    assert rec["seen"] == last
    assert not rec.get("compacted")
