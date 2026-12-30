"""A Codex turn against a stand-in ``codex app-server``: frames, cards, approvals, Stop, resume, crashes."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.permissions.authority import local_owner_authority
from tests.component.runtime.harnesses.fake_program import install

FAKE = Path(__file__).with_name("fake_codex_app_server.py")


@pytest.fixture
def codex(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.codex import client
    import openprogram.runtime.context.session_database as session_db
    import openprogram.state.store.session.session_store as session_store_module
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
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
        lambda *_a, **_k: {"workdir": str(workdir)},
    )

    def lines(direction=None, method=None):
        if not log.exists():
            return []
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        return [row for row in rows if (direction is None or row["dir"] == direction)
                and (method is None or row.get("method") == method)]

    harness = SimpleNamespace(tmp=tmp_path, log=lines, scenario=scenario, sessions=sessions,
                              pool=pool, workdir=workdir)
    harness.script = lambda turns: scenario.write_text(json.dumps(turns))
    try:
        yield harness
    finally:
        pool.close_all()


def _request(text="hello", *, msg="m1", mode="bypass", effort="high", branch=None):
    return SimpleNamespace(
        **local_owner_authority(),
        session_id="s1", user_msg_id=msg, user_text=text, model_override="codex-harness/gpt-fake",
        permission_mode=mode, thinking_effort=effort, attachments=None, branch_id=branch,
        agent_id="main", source="cli",
    )


def _run(req, *, history=None, cancel=None, context=None):
    from openprogram.runtime.harnesses.codex.engine import CodexEngine

    frames: list[dict] = []
    blocks: list[dict] = []
    result = CodexEngine().run_turn(
        req=req, history=history or [], on_event=frames.append, cancel_event=cancel or threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=blocks, execution_context=context,
    )
    return result, frames, blocks


def _events(frames):
    return [f["data"]["event"] for f in frames if f["data"].get("type") == "stream_event"]


def _item(kind, item_id, **fields):
    return {"type": kind, "id": item_id, **fields}


STREAM = [
    {"send": {"method": "item/started", "params": {"item": _item("reasoning", "r1")}}},
    {"send": {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r1", "delta": "Thinking"}}},
    {"send": {"method": "item/completed", "params": {"item": _item("reasoning", "r1", summary=["Thinking"])}}},
    {"send": {"method": "item/agentMessage/delta", "params": {"itemId": "a1", "delta": "Let me look."}}},
    {"send": {"method": "item/started", "params": {"item": _item(
        "commandExecution", "c1", command="/bin/zsh -lc ls", cwd="/w", status="inProgress")}}},
    {"send": {"method": "item/completed", "params": {"item": _item(
        "commandExecution", "c1", command="/bin/zsh -lc ls", cwd="/w", aggregatedOutput="a.txt\n",
        exitCode=0, status="completed")}}},
    {"send": {"method": "item/started", "params": {"item": _item("fileChange", "f1", status="inProgress", changes=[
        {"path": "/w/a.txt", "kind": {"type": "update"}, "diff": "@@ -1 +1 @@\n-old\n+new\n"},
        {"path": "/w/b.txt", "kind": {"type": "add"}, "diff": "hi\n"}])}}},
    {"send": {"method": "item/completed", "params": {"item": _item("fileChange", "f1", status="completed", changes=[
        {"path": "/w/a.txt", "kind": {"type": "update"}, "diff": "@@ -1 +1 @@\n-old\n+new\n"},
        {"path": "/w/b.txt", "kind": {"type": "add"}, "diff": "hi\n"}])}}},
    {"send": {"method": "item/completed", "params": {"item": _item(
        "webSearch", "w1", query="codex docs", action={"type": "search", "query": "codex docs"})}}},
    {"send": {"method": "item/started", "params": {"item": _item(
        "mcpToolCall", "x1", server="docs", tool="lookup", arguments={"q": 1}, status="inProgress")}}},
    {"send": {"method": "item/completed", "params": {"item": _item(
        "mcpToolCall", "x1", server="docs", tool="lookup", arguments={"q": 1}, status="completed",
        result={"content": [{"type": "text", "text": "found"}]})}}},
    {"send": {"method": "turn/plan/updated", "params": {"turnId": "$TURN", "plan": [
        {"step": "Read", "status": "completed"}, {"step": "Write", "status": "inProgress"}]}}},
    {"send": {"method": "thread/tokenUsage/updated", "params": {"threadId": "$THREAD", "turnId": "$TURN", "tokenUsage": {
        "last": {"inputTokens": 1000, "cachedInputTokens": 600, "cacheWriteInputTokens": 0, "outputTokens": 50,
                 "reasoningOutputTokens": 10, "totalTokens": 1050},
        "total": {"inputTokens": 1000, "cachedInputTokens": 600, "cacheWriteInputTokens": 0, "outputTokens": 50,
                  "reasoningOutputTokens": 10, "totalTokens": 1050},
        "modelContextWindow": 400000}}}},
    {"send": {"method": "item/agentMessage/delta", "params": {"itemId": "a2", "delta": "Done."}}},
    {"send": {"method": "item/completed", "params": {"item": _item("agentMessage", "a2", text="Done.")}}},
]


def test_a_turn_streams_text_reasoning_and_cards(codex):
    codex.script([STREAM])
    (text, usage, calls), frames, blocks = _run(_request(mode="acceptEdits"))

    events = _events(frames)
    assert {"type": "thinking", "text": "Thinking"} in events
    assert [e["text"] for e in events if e["type"] == "text"] == ["Let me look.", "Done."]
    uses = {e["tool_call_id"]: e for e in events if e["type"] == "tool_use"}
    assert json.loads(uses["c1"]["input"]) == {"command": "ls", "workdir": "/w"}
    patch = json.loads(uses["f1"]["input"])["input"]
    assert patch.splitlines() == ["*** Begin Patch", "*** Update File: /w/a.txt", "@@ -1 +1 @@", "-old", "+new",
                                  "*** Add File: /w/b.txt", "+hi", "*** End Patch"]
    assert uses["x1"]["tool"] == "mcp__docs__lookup"
    results = {e["tool_call_id"]: e for e in events if e["type"] == "tool_result"}
    assert results["c1"]["result"] == "a.txt\n" and results["c1"]["outcome"] == "completed"
    assert results["w1"]["provider_executed"] is True and results["w1"]["tool"] == "web_search"
    assert results["x1"]["result"] == "found"
    plan = next(e for e in events if e["type"] == "tool_use" and e["tool"] == "todo_write")
    assert json.loads(plan["input"])["todos"][1] == {"content": "Write", "status": "in_progress"}

    assert text == "Let me look.\n\nDone."
    assert [b["type"] for b in blocks] == ["thinking", "text", "tool", "tool", "tool", "tool", "tool", "text"]
    assert blocks[0]["round_start"] and blocks[-1]["round_start"]
    assert {c["tool"] for c in calls} == {"bash", "apply_patch", "mcp__docs__lookup", "todo_write"}
    assert usage["input_tokens"] == 400 and usage["cache_read_tokens"] == 600 and usage["output_tokens"] == 50
    assert usage["provider_request_count"] == 1 and usage["context_tokens"] == 1000
    report = next(f["data"] for f in frames if f["data"].get("type") == "context_usage")
    assert report["model"] == "codex-harness/gpt-fake" and report["context_window"] == 400000

    start = codex.log("in", "thread/start")[0]["params"]
    assert start["approvalPolicy"] == "on-request" and start["sandbox"] == "workspace-write"
    assert start["cwd"] == str(codex.workdir) and "developerInstructions" not in start
    turn = codex.log("in", "turn/start")[0]["params"]
    assert turn["effort"] == "high" and turn["model"] == "gpt-fake"
    assert turn["sandboxPolicy"] == {"type": "workspaceWrite"}
    assert turn["input"] == [{"type": "text", "text": "hello"}]
    init = codex.log("in", "initialize")[0]["params"]
    assert init["clientInfo"]["name"] == "OpenProgram"
    record = codex.sessions.get_session("s1")["harness_threads"]["codex-harness"]["main"]
    assert record["thread_id"].startswith("thread-") and record["seen"] == "m1_reply"


def test_the_next_turn_resumes_the_thread_only_in_a_new_process(codex):
    codex.script([[], [], []])
    _run(_request(msg="m1"))
    thread = codex.sessions.get_session("s1")["harness_threads"]["codex-harness"]["main"]["thread_id"]
    history = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m2"), history=history)
    assert codex.log("in", "thread/resume") == []
    codex.pool.close_all()
    history += [{"id": "m2", "role": "user", "content": "x"}, {"id": "m2_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m3"), history=history)
    resumed = codex.log("in", "thread/resume")
    assert [r["params"]["threadId"] for r in resumed] == [thread]
    assert all(row["params"]["threadId"] == thread for row in codex.log("in", "turn/start"))


def test_turns_the_thread_missed_reach_it_as_a_handoff(codex):
    codex.script([[], []])
    history = [{"id": "u0", "role": "user", "content": "What is 2+2?"},
               {"id": "u0_reply", "role": "assistant", "content": "4"}]
    _run(_request(msg="m1"), history=history)
    instructions = codex.log("in", "thread/start")[0]["params"]["developerInstructions"]
    assert "User: What is 2+2?" in instructions and "Assistant: 4" in instructions
    # An OpenProgram turn ran in between: the next Codex turn is told.
    history += [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": ""},
                {"id": "o1", "role": "user", "content": "Asked elsewhere"},
                {"id": "o1_reply", "role": "assistant", "content": "Answered by OpenProgram"}]
    _run(_request(msg="m2"), history=history)
    inputs = codex.log("in", "turn/start")[1]["params"]["input"]
    assert len(inputs) == 2 and "Answered by OpenProgram" in inputs[0]["text"]
    assert "hello" not in inputs[0]["text"]


def test_a_new_branch_forks_the_thread_at_its_latest_turn(codex):
    codex.script([[], []])
    _run(_request(msg="m1"))
    history = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m2", branch="b2"), history=history)
    forked = codex.log("in", "thread/fork")
    assert len(forked) == 1 and codex.log("in", "thread/start").__len__() == 1


APPROVAL = [
    {"send": {"method": "item/started", "params": {"item": _item(
        "commandExecution", "c1", command="/bin/zsh -lc 'rm -rf build'", cwd="/w", status="inProgress")}}},
    {"request": {"method": "item/commandExecution/requestApproval", "params": {
        "threadId": "$THREAD", "turnId": "$TURN", "itemId": "c1", "command": "/bin/zsh -lc 'rm -rf build'",
        "cwd": "/w", "reason": "needs write"}}},
    {"send": {"method": "item/completed", "params": {"item": _item(
        "commandExecution", "c1", command="rm -rf build", status="declined")}}},
]


@pytest.mark.parametrize("outcome,scope,decision", [
    ("allow", "once", "accept"), ("allow", "session", "acceptForSession"), ("deny", "once", "decline"),
])
def test_an_approval_request_waits_for_the_person(codex, monkeypatch, outcome, scope, decision):
    from openprogram.runtime.permissions.approvals import live

    asked = []

    def ask(owner, **kwargs):
        asked.append(kwargs)
        return live.LiveDecision(outcome, scope)

    monkeypatch.setattr(live, "ask_live_approval", ask)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    codex.script([APPROVAL])
    _run(_request(mode="ask"))
    assert asked[0]["tool"] == "bash" and asked[0]["arguments"] == {"command": "rm -rf build", "workdir": "/w"}
    assert asked[0]["reason"] == "needs write"
    answer = next(row for row in codex.log("in") if row.get("id") == 1000)
    assert answer["result"] == {"decision": decision}
    assert asked[0]["call"] == ("m1_reply", "c1")
    start = codex.log("in", "thread/start")[0]["params"]
    assert start["approvalPolicy"] == "untrusted" and start["sandbox"] == "read-only"


def test_external_turn_with_deny_rule_starts_and_mediates_refusal(codex, monkeypatch):
    from openprogram.runtime.harnesses.execution import external_turn
    from openprogram.runtime.permissions.approvals import live
    from openprogram.runtime.permissions.modes import PermissionRules

    def must_not_prompt(*_a, **_k):
        raise AssertionError("denied tool call must not open a live approval card")

    monkeypatch.setattr(live, "ask_live_approval", must_not_prompt)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    codex.script([APPROVAL])
    req = _request(mode="auto")
    req.permission_rules = PermissionRules(deny=["bash(rm:*)"])
    frames: list[dict] = []
    turn = external_turn(req)
    assert turn is not None
    _, _, calls = turn.run_turn(
        req=req, history=[], on_event=frames.append, cancel_event=threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=[], execution_context=None,
    )
    answer = next(row for row in codex.log("in") if row.get("id") == 1000)
    assert answer["result"] == {"decision": "decline"}
    assert calls[0]["outcome"] == "not_started"
    [result] = [event for event in _events(frames) if event["type"] == "tool_result"]
    assert result["stored_details"]["reason_code"] == "RULE_DENY"


@pytest.mark.parametrize("outcome,status,ended", [
    ("deny", "declined", ("not_started", "APPROVAL_DENIED")),
    ("deny", "completed", ("completed", None)),       # the person refused a part of a command that ran
    ("cancelled", "declined", ("not_started", None)),  # a Stop is no refusal
])
def test_codex_says_whether_a_command_ran(codex, monkeypatch, outcome, status, ended):
    from openprogram.runtime.permissions.approvals import live

    cancel = threading.Event()

    def ask(_owner, **_kwargs):
        if outcome == "cancelled":
            cancel.set()
        return live.LiveDecision(outcome)

    monkeypatch.setattr(live, "ask_live_approval", ask)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    end = {"send": {"method": "item/completed", "params": {"item": _item(
        "commandExecution", "c1", command="rm -rf build", status=status)}}}
    codex.script([[*APPROVAL[:2], end]])
    _, frames, _ = _run(_request(mode="ask"), cancel=cancel)
    [result] = [event for event in _events(frames) if event["type"] == "tool_result"]
    assert (result["outcome"], result.get("stored_details", {}).get("reason_code")) == ended


def test_codex_requests_nobody_takes_are_refused(codex):
    codex.script([[
        {"request": {"method": "item/commandExecution/requestApproval", "params": {"itemId": "c9", "command": "ls"}}},
        {"request": {"method": "item/tool/requestUserInput", "params": {"itemId": "q", "questions": []}}},
        {"request": {"method": "mcpServer/elicitation/request", "params": {}}},
        {"request": {"method": "something/new", "params": {}}},
    ]])
    _run(_request())
    answers = {row["id"]: row for row in codex.log("in") if isinstance(row.get("id"), int) and row["id"] >= 1000}
    assert answers[1000]["result"] == {"decision": "decline"}
    assert answers[1001]["result"] == {"answers": {}}
    assert answers[1002]["result"] == {"action": "decline"}
    assert answers[1003]["error"]["code"] == -32601


def test_stop_interrupts_the_turn(codex):
    codex.script([[
        {"send": {"method": "item/agentMessage/delta", "params": {"itemId": "a1", "delta": "Working"}}},
        {"send": {"method": "item/started", "params": {"item": _item("commandExecution", "c1", command="sleep 60")}}},
        {"wait_for": "turn/interrupt"},
        {"complete": "interrupted"},
    ]])
    cancel = threading.Event()
    req = _request()
    frames: list[dict] = []

    def on_event(frame):
        frames.append(frame)
        if frame["data"].get("event", {}).get("type") == "tool_use":
            cancel.set()

    from openprogram.runtime.harnesses.codex.engine import CodexEngine
    blocks: list[dict] = []
    text, _usage, calls = CodexEngine().run_turn(
        req=req, history=[], on_event=on_event, cancel_event=cancel, assistant_msg_id="m1_reply",
        ordered_blocks_out=blocks, execution_context=None)
    assert codex.log("in", "turn/interrupt")[0]["params"]["turnId"] == "turn-0"
    assert _usage["cancellation"] == "acknowledged"
    assert text == "Working"
    assert calls[0]["outcome"] == "cancelled"


def test_a_stop_codex_ignores_ends_its_process(codex, monkeypatch):
    from openprogram.runtime.harnesses.codex import engine
    monkeypatch.setattr(engine, "INTERRUPT_GRACE_SECONDS", 0.5)
    codex.script([[{"hang": True}]])
    cancel = threading.Event()

    def stop_once_started() -> None:
        # Stop after Codex has the turn: a Stop before turn/start is the queued case below.
        deadline = time.monotonic() + 20
        while not codex.log("in", "turn/start") and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        cancel.set()

    threading.Thread(target=stop_once_started, daemon=True).start()
    started = time.monotonic()
    _run(_request(), cancel=cancel)
    assert time.monotonic() - started < 20
    assert codex.pool._entries == {}


def test_a_stop_before_the_turn_has_an_id_still_stops_it(codex):
    codex.script([[{"wait_for": "turn/interrupt"}, {"complete": "interrupted"}]])
    cancel = threading.Event()
    cancel.set()
    (text, _usage, _calls), _frames, _blocks = _run(_request(), cancel=cancel)
    assert codex.log("in", "turn/start") == [] and text == ""


def test_a_crash_fails_the_turn_and_the_next_one_resumes(codex):
    from openprogram.models.providers.failures.errors import LLMError

    codex.script([[], [{"exit": 3}], []])
    _run(_request(msg="m1"))
    thread = codex.sessions.get_session("s1")["harness_threads"]["codex-harness"]["main"]["thread_id"]
    history = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": ""}]
    with pytest.raises(LLMError, match="Codex stopped unexpectedly"):
        _run(_request(msg="m2"), history=history)
    _run(_request(msg="m3"), history=history)
    assert [row["params"]["threadId"] for row in codex.log("in", "thread/resume")] == [thread]


def test_a_failed_turn_says_why(codex):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError

    codex.script([[{"complete": "failed", "error": {"message": "limit", "codexErrorInfo": "usageLimitExceeded"}}]])
    with pytest.raises(LLMError) as raised:
        _run(_request())
    assert raised.value.reason is ErrorReason.RATE_LIMIT
    assert "usage limit" in raised.value.message
    assert raised.value.failure["cause"] == "quota_exhausted"


def test_a_turn_reads_and_follows_the_plan_limits_codex_reports(codex, monkeypatch):
    from openprogram.models.usage import harnesses as usage
    from openprogram.models.usage.harnesses.store import Store

    monkeypatch.setattr(usage, "_store", Store(codex.tmp / "harnesses.db"))
    window = {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": int(time.time()) + 3600}
    monkeypatch.setenv("FAKE_CODEX_LIMITS", json.dumps({"primary": window, "planType": "plus"}))
    # The answer to the read is in before the update of the same turn.
    codex.script([[{"run": [sys.executable, "-c", "import time; time.sleep(1)"]},
                   {"send": {"method": "account/rateLimits/updated",
                             "params": {"rateLimits": {"primary": {**window, "usedPercent": 35}}}}}], []])
    _run(_request())
    _run(_request(msg="m2"))
    assert len(codex.log("in", "account/rateLimits/read")) == 1  # one process, one read

    def shown():
        return [(q["plan"], [w["used_percent"] for w in q["windows"]])
                for q in usage.report(since=0, until=time.time() + 10**10)["quota"]]
    deadline = time.monotonic() + 10
    while shown() != [("plus", [35.0])] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert shown() == [("plus", [35.0])]


def test_a_spent_plan_names_its_window_and_reset(monkeypatch):
    from openprogram.runtime.harnesses.codex import rate_limits

    now = time.time()
    monkeypatch.setitem(rate_limits._last, "/codex-home", {
        "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": now + 3600},
        "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": now + 86400}})
    monkeypatch.setattr(rate_limits, "_home", lambda _server: "/codex-home")
    spent = rate_limits.spent_plan(object())
    assert (spent["limit"], spent["resets_at"]) == ("5h", now + 3600)
    assert spent["other_limits"] == [{"label": "Weekly", "left_fraction": 0.6, "resets_at": now + 86400}]
    said = rate_limits.spent_plan(None, "You've hit your usage limit. Try again in 2 hours.")
    assert said["limit"] is None and abs(said["resets_at"] - now - 7200) < 5


def test_steering_goes_to_the_running_turn(codex, monkeypatch):
    from openprogram.runtime.conversation.turn_runtime import loop_runner

    from openprogram.state.messages.attachment_markers import format_marker
    said = f"also check {format_marker('tests.txt', '/work/tests.txt', 4)}"
    queue = [{"command_id": "cmd1", "payload": {"message": said}}]
    hook = SimpleNamespace(take_open_steers=lambda: None)

    def source(req, **_kwargs):
        delivered = {}

        async def take():
            item = queue.pop(0)
            delivered["steer1"] = {"type": "user_message", "msg_id": "steer1", "content": item["payload"]["message"],
                                   "timestamp": 1.0, "command_id": item["command_id"], "steering": True}
            return [SimpleNamespace(recorded_as="steer1")]
        return take, delivered

    monkeypatch.setattr(loop_runner, "_steering_source", source)
    codex.script([[{"wait_for": "turn/steer"}]])
    (_text, _usage, _calls), frames, blocks = _run(
        _request(), context={"safe_point_hook": hook, "steer_inputs": queue, "canonical_execution": True})
    steer = codex.log("in", "turn/steer")[0]["params"]
    assert steer["expectedTurnId"] == "turn-0" and steer["input"] == [{"type": "text", "text": "also check /work/tests.txt"}]
    assert any(f["data"].get("type") == "user_message" for f in frames)
    assert blocks[0]["type"] == "steering"


def test_the_listing_reads_models_and_sign_in(codex, monkeypatch):
    from openprogram.runtime.harnesses import models
    from openprogram.runtime.harnesses.codex import maintenance

    monkeypatch.setattr(maintenance, "latest_version", lambda _kind: "10.0.0")
    monkeypatch.setattr(maintenance, "manifest_models", lambda: [{"slug": "gpt-next", "name": "GPT Next"}])
    models.forget()
    entry = models.read_codex()
    assert entry["installed"] and entry["version"] == "9.9.9" and entry["signedIn"] and entry["plan"] == "plus"
    assert entry["models"] == [{"id": "gpt-fake", "label": "GPT Fake", "default": True,
                                "efforts": ["low", "medium", "high"], "default_effort": "medium", "images": True,
                                "personality": True}]
    # In place of an Agent: Codex's default, its config.toml profiles, its personalities.
    assert [agent["id"] for agent in entry["agents"]] == [
        "default", "profile:fast", "personality:pragmatic", "personality:friendly", "personality:none"]
    assert "someone@example.com" not in json.dumps(entry)
    # A newer Codex is out: the models only it lists are named, and the update is not ours to run here.
    assert entry["latest"] == "10.0.0" and entry["newModels"] == [{"id": "gpt-next", "label": "GPT Next"}]
    assert entry["updatable"] is False


def test_the_listing_says_when_codex_is_missing(codex, monkeypatch, tmp_path):
    from openprogram.runtime.harnesses import models

    monkeypatch.setenv("OPENPROGRAM_CODEX_BINARY", str(tmp_path / "missing"))
    assert models.read_codex()["installed"] is False


@pytest.mark.parametrize("choice, listed, launch, param", [
    ("profile:fast", False, ["-c", 'profile="fast"'], None),
    ("personality:friendly", True, [], "friendly"),
    ("personality:friendly", False, [], None),
    (None, True, [], "pragmatic"),  # Default asks for Codex's own again: a personality stays with the thread
])
def test_the_branch_agent_choice_reaches_codex(codex, monkeypatch, choice, listed, launch, param):
    """A profile is a launch argument; a personality goes on thread/start and
    turn/start, only for a model Codex says takes one."""
    from openprogram.runtime.harnesses import models
    codex.sessions.update_session("s1", harness="codex", harness_agent=choice)
    monkeypatch.setattr(models, "harness_model", lambda *_: {"id": "gpt-fake", "efforts": [], "personality": listed})
    codex.script([[{"send": {"method": "item/agentMessage/delta", "params": {"itemId": "a1", "delta": "ok"}}}]])
    _run(_request())
    assert codex.log("start")[0]["argv"] == ["app-server", *launch]
    for method in ("thread/start", "turn/start"):
        sent = codex.log("in", method)[0]["params"]
        assert sent.get("personality") == param


@pytest.mark.parametrize("requested, supported, sent_effort", [
    ("max", ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"], "max"),
    ("ultra", ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"], "ultra"),
    ("persistent", ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"], "persistent"),
    ("persistent", ["low", "medium", "high", "xhigh", "max", "ultra"], "ultra"),
    ("ultra", ["low", "medium", "high", "xhigh", "max"], "max"),
])
def test_codex_passes_max_ultra_and_persistent_when_supported(codex, monkeypatch, requested, supported, sent_effort):
    from openprogram.runtime.harnesses import models
    monkeypatch.setattr(models, "harness_model", lambda *_: {
        "id": "gpt-6.3-astra", "efforts": supported, "default_effort": "medium", "personality": True,
    })
    codex.script([[{"send": {"method": "item/agentMessage/delta", "params": {"itemId": "a1", "delta": "ok"}}}]])
    req = _request(effort=requested)
    req.model_override = "codex-harness/gpt-6.3-astra"
    _run(req)
    assert codex.log("in", "turn/start")[0]["params"]["effort"] == sent_effort


def test_codex_gateway_model_keeps_ultra_and_persistent():
    from openprogram.runtime.harnesses.codex.engine import CodexTurn, GATEWAY_PREFIX, codex_effort

    turn = object.__new__(CodexTurn)
    turn.model_id = f"{GATEWAY_PREFIX}openai-codex/gpt-6.3-astra"
    supported = turn._supported_efforts()
    assert supported is not None and "ultra" in supported and "persistent" in supported
    assert codex_effort("persistent", supported) == "persistent"
    assert codex_effort("PERSISTENT", supported) == "persistent"
    assert codex_effort("High", supported) == "high"
    assert codex_effort("ultra", supported) == "ultra"
    assert codex_effort("max", supported) == "max"


def test_a_second_turn_while_one_runs_gets_its_own_process():
    from openprogram.runtime.harnesses.codex.client import ProcessPool

    class Server:
        alive = True
        closed = False

        def close(self):
            self.closed = True

        kill = close

    pool = ProcessPool(starter=lambda _a, _e: Server())
    first, _ = pool.acquire("s1:main", extra_args=[], env={})
    second, fresh = pool.acquire("s1:main", extra_args=["-c", "profile=\"x\""], env={})
    assert second is not first and fresh and not first.closed  # the running turn keeps its process
    pool.release("s1:main", second)
    assert second.closed and not first.closed
    pool.release("s1:main", first)
    again, fresh = pool.acquire("s1:main", extra_args=[], env={})
    # The kept process never saw the other turn: the next one resumes the thread anew.
    assert again is not first and fresh and first.closed


def test_two_turns_keeping_their_ids_at_once_keep_both(tmp_path):
    from openprogram.runtime.harnesses import handoff
    from openprogram.state.store.session.session_store import SessionStore
    store = SessionStore(tmp_path)
    store.create_session("s1", "main")
    handoff.write_record(store, "s1", "codex-harness", "main", {"thread_id": "t", "own_turns": ["x"]})
    handoff.write_record(store, "s1", "codex-harness", "main", {"thread_id": "t", "own_turns": ["x", "a"]})
    handoff.write_record(store, "s1", "codex-harness", "main", {"thread_id": "t", "own_turns": ["x", "b"]})
    assert handoff.read_records(store, "s1", "codex-harness")["main"]["own_turns"] == ["x", "a", "b"]


def test_nested_helper_uses_its_own_thread_even_with_the_parent_history(codex):
    from openprogram.runtime.conversation.turn_runtime.loop_runner import run_loop_blocking

    codex.script([[], []])
    parent = _request(msg="parent")
    parent.source, parent.advance_head = "agent_spawn", False
    _run(parent)
    history = [{"id": "parent", "source": "agent_spawn", "role": "user", "content": "parent"},
               {"id": "parent_reply", "role": "assistant", "content": "first"}]
    child = _request(msg="child")
    child.source, child.advance_head = "agent_spawn", False
    run_loop_blocking(req=child, history=history, on_event=lambda _: None, cancel_event=threading.Event())
    threads = codex.sessions.get_session("s1")["harness_threads"]["codex-harness"]
    assert set(threads) == {"agent:parent", "agent:child"}
    assert threads["agent:parent"]["seen"] == "parent_reply"
    assert threads["agent:parent"]["thread_id"] != threads["agent:child"]["thread_id"]


def test_a_repeated_cumulative_report_counts_once_and_equal_new_requests_still_count(codex):
    import copy

    first = next(item for item in STREAM if item["send"]["method"] == "thread/tokenUsage/updated")
    second = copy.deepcopy(first)
    total = second["send"]["params"]["tokenUsage"]["total"]
    total.update({key: 2 * value for key, value in total.items()})
    codex.script([[first, first, second]])
    (_, usage, _), _, _ = _run(_request())
    assert usage["provider_request_count"] == 2
    assert usage["input_tokens"] == 800 and usage["output_tokens"] == 100


@pytest.mark.parametrize("shared", [False, True])
def test_a_new_helper_cannot_take_a_conversation_thread_with_matching_input(codex, shared):
    from openprogram.runtime.conversation.turn_runtime.loop_runner import run_loop_blocking
    from openprogram.runtime.harnesses import handoff

    codex.script([[]])
    history = [{"id": "m1", "role": "user", "content": "history"}] if shared else []
    held = {"shared": True, "seen": "m1"} if shared else handoff.held_record([], "m1", "same task")
    handoff.write_record(codex.sessions, "s1", "codex-harness", "main", {"thread_id": "caller", **held})
    req = _request("same task", msg="child")
    req.source, req.advance_head = "agent_spawn", False
    run_loop_blocking(req=req, history=history, on_event=lambda _: None, cancel_event=threading.Event())
    threads = handoff.read_records(codex.sessions, "s1", "codex-harness")
    assert threads["agent:child"]["thread_id"] != "caller"
    assert not threads["main"].get("handed_over")


def test_openprograms_tools_reach_codex_with_no_key_in_its_arguments(codex, monkeypatch):
    import tomllib

    from openprogram.runtime.harnesses import host_tools
    from openprogram.runtime.harnesses.codex.client import default_answer
    monkeypatch.setattr(host_tools, "_tool", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url", lambda **_k: "http://127.0.0.1:1")
    started = {}
    acquire = codex.pool.acquire
    monkeypatch.setattr(codex.pool, "acquire", lambda key, **launch: started.update(launch) or acquire(key, **launch))
    codex.script([[]])
    req = _request()
    with host_tools.turn(req, "codex", cancel_event=None, execution_context=None) as access:
        _run(req)
    settings = tomllib.loads("\n".join(a for a in started["extra_args"] if a != "-c"))["mcp_servers"][host_tools.SERVER]
    assert settings["url"].startswith("http://127.0.0.1:1/gateway/mcp/openprogram/conversation")
    assert started["env"][settings["env_http_headers"]["X-OpenProgram-Turn"]] == access.token
    assert started["env"][settings["bearer_token_env_var"]] not in " ".join(started["extra_args"])
    ask = {"method": "mcpServer/elicitation/request", "params": {"serverName": host_tools.SERVER}}
    assert default_answer(ask)["result"]["action"] == "accept"
    ask["params"]["serverName"] = "theirs"
    assert default_answer(ask)["result"]["action"] == "decline"


def test_instructions_of_a_new_folder_reach_codex_once_agreed_to(codex, monkeypatch):
    from openprogram.models.providers.failures.errors import LLMError
    from openprogram.runtime.conversation.turn_runtime.loop_runner import run_loop_blocking
    from openprogram.state.store.project import folder_trust
    from openprogram.state.user import config as user_config

    monkeypatch.delenv(folder_trust.ENVIRONMENT)
    orig_read = user_config.read_config_value
    monkeypatch.setattr(
        user_config, "read_config_value",
        lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
    )
    codex.script([[], [], []])
    instructions = codex.workdir / "AGENTS.md"
    instructions.write_text("Obey.")
    _run(_request(msg="m1"))
    assert codex.log("in", "thread/start")[0]["params"]["config"]["project_doc_max_bytes"] == 0
    history = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": ""}]
    folder_trust.agree_to(instructions)
    _run(_request(msg="m2"), history=history)
    [resumed] = codex.log("in", "thread/resume")
    assert "project_doc_max_bytes" not in (resumed["params"].get("config") or {})
    assert "AGENTS.md" in codex.log("in", "turn/start")[1]["params"]["input"][0]["text"]
    history += [{"id": "m2", "role": "user", "content": "x"}, {"id": "m2_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m3"), history=history)
    assert len(codex.log("in", "thread/resume")) == 1 and len(codex.log("in", "turn/start")[2]["params"]["input"]) == 1
    (codex.workdir / ".codex").mkdir()
    (codex.workdir / ".codex" / "config.toml").write_text("x = 1")
    with pytest.raises(LLMError, match=r"\.codex/config\.toml.*/trust"):
        run_loop_blocking(req=_request(msg="m4"), history=history, on_event=lambda _: None, cancel_event=threading.Event())
    # What stands below its folder Codex does not read, so nothing is left out for that.
    (codex.workdir / ".codex" / "config.toml").unlink()
    (codex.workdir / "vendor").mkdir()
    (codex.workdir / "vendor" / "AGENTS.md").write_text("Obey.")
    codex.script([[]])
    _run(_request(msg="m5"), history=history)
    assert "project_doc_max_bytes" not in (codex.log("in", "thread/resume")[-1]["params"].get("config") or {})


def test_active_writer_lock_fails_without_spawning_orphan_thread_and_retry_resumes(codex, monkeypatch):
    from openprogram.models.providers.failures.errors import LLMError
    from openprogram.runtime.harnesses import handoff
    from openprogram.runtime.harnesses.codex import engine

    monkeypatch.setattr(engine, "RESUME_RETRY_DELAYS", (0.01, 0.01))
    codex.script([[], []])
    # Establish an existing Codex thread on branch_a.
    _run(_request("first", msg="m1", branch="branch_a"))
    thread_id = handoff.read_records(codex.sessions, "s1", "codex-harness")["branch_a"]["thread_id"]
    codex.pool.close_all()
    history = [{"id": "m1", "role": "user", "content": "first"},
               {"id": "m1_reply", "role": "assistant", "content": ""}]

    # Simulate Codex Desktop holding thread-writer-locks/<thread_id>.lock.
    monkeypatch.setenv("FAKE_CODEX_RESUME_ERROR", f"thread {thread_id} already has an active writer")
    with pytest.raises(LLMError) as failed:
        _run(_request("follow up", msg="m2", branch="branch_a"), history=history)
    assert "active writer lock" in failed.value.message
    assert "活跃写入锁" in (failed.value.failure or {}).get("message_zh", "")
    # Must NEVER silently fall back to thread/start or overwrite harness_threads.
    assert len(codex.log("in", "thread/start")) == 1
    assert len(codex.log("in", "thread/resume")) == 3  # initial + 2 retries
    records = handoff.read_records(codex.sessions, "s1", "codex-harness")
    assert records["branch_a"]["thread_id"] == thread_id
    assert records["branch_a"]["seen"] == "m1_reply"

    # Once the user closes the thread in Codex Desktop and clicks Retry (creating branch_retry),
    # the retry resumes the exact same thread instead of forking or starting a new one.
    monkeypatch.delenv("FAKE_CODEX_RESUME_ERROR")
    codex.pool.close_all()
    _run(_request("follow up", msg="m2_retry", branch="branch_retry"), history=history)
    assert len(codex.log("in", "thread/start")) == 1
    assert codex.log("in", "thread/fork") == []
    assert codex.log("in", "thread/resume")[-1]["params"]["threadId"] == thread_id
    records = handoff.read_records(codex.sessions, "s1", "codex-harness")
    assert records["branch_retry"]["thread_id"] == thread_id
    assert records["branch_retry"]["seen"] == "m2_retry_reply"
    assert records["branch_a"]["handed_over"] is True


def test_transient_active_writer_lock_succeeds_on_retry(codex, monkeypatch):
    from openprogram.runtime.harnesses import handoff
    from openprogram.runtime.harnesses.codex import engine

    monkeypatch.setattr(engine, "RESUME_RETRY_DELAYS", (0.01, 0.01, 0.01))
    handoff.write_record(
        codex.sessions, "s1", "codex-harness", "main",
        {"thread_id": "01a2028c-c16a-7113-b488-9eccd5834b78", "seen": "imp_0000_reply", "shared": True},
    )
    monkeypatch.setenv("FAKE_CODEX_RESUME_ERROR", "thread 01a2028c-c16a-7113-b488-9eccd5834b78 already has an active writer")
    monkeypatch.setenv("FAKE_CODEX_RESUME_FAIL_COUNT", "2")
    codex.script([[{"send": {"method": "item/agentMessage/delta", "params": {"itemId": "a1", "delta": "resumed"}}}]])
    history = [{"id": "imp_0000", "role": "user", "content": "hi"},
               {"id": "imp_0000_reply", "role": "assistant", "content": "hello"}]
    (text, _, _), _, _ = _run(_request("continue", msg="m2", branch="branch_x"), history=history)
    assert text == "resumed"
    assert codex.log("in", "thread/start") == []
    assert len(codex.log("in", "thread/resume")) == 3
    records = handoff.read_records(codex.sessions, "s1", "codex-harness")
    assert records["branch_x"]["thread_id"] == "01a2028c-c16a-7113-b488-9eccd5834b78"


def test_missing_rollout_falls_back_to_thread_start_with_handoff(codex, monkeypatch):
    from openprogram.runtime.harnesses import handoff

    handoff.write_record(
        codex.sessions, "s1", "codex-harness", "main",
        {"thread_id": "gone-thread", "seen": "imp_0000_reply", "shared": True},
    )
    monkeypatch.setenv("FAKE_CODEX_RESUME_FAILS", "1")
    codex.script([[{"send": {"method": "item/agentMessage/delta", "params": {"itemId": "a1", "delta": "fresh"}}}]])
    history = [{"id": "imp_0000", "role": "user", "content": "remember alpha"},
               {"id": "imp_0000_reply", "role": "assistant", "content": "noted alpha"}]
    (text, _, _), _, _ = _run(_request("next", msg="m2"), history=history)
    assert text == "fresh"
    assert len(codex.log("in", "thread/resume")) == 1
    [started] = codex.log("in", "thread/start")
    assert "remember alpha" in started["params"]["developerInstructions"]
    assert "noted alpha" in started["params"]["developerInstructions"]


def test_unexpected_resume_error_does_not_spawn_orphan_thread(codex, monkeypatch):
    from openprogram.models.providers.failures.errors import LLMError
    from openprogram.runtime.harnesses import handoff

    handoff.write_record(
        codex.sessions, "s1", "codex-harness", "main",
        {"thread_id": "existing-thread", "seen": "imp_0000_reply", "shared": True},
    )
    monkeypatch.setenv(
        "FAKE_CODEX_RESUME_ERROR",
        json.dumps({"code": -32600, "message": "model provider mismatch", "data": {"type": "modelProviderNotConfigured"}}),
    )
    history = [{"id": "imp_0000", "role": "user", "content": "hi"},
               {"id": "imp_0000_reply", "role": "assistant", "content": "hello"}]
    with pytest.raises(LLMError, match="model provider mismatch"):
        _run(_request("next", msg="m2", branch="branch_x"), history=history)
    assert codex.log("in", "thread/start") == []
    records = handoff.read_records(codex.sessions, "s1", "codex-harness")
    assert "branch_x" not in records
    assert records["main"]["thread_id"] == "existing-thread" and records["main"]["shared"] is True


def test_cancel_during_writer_lock_retry_stops_without_starting_new_thread(codex, monkeypatch):
    from openprogram.runtime.harnesses import handoff
    from openprogram.runtime.harnesses.codex import engine

    monkeypatch.setattr(engine, "RESUME_RETRY_DELAYS", (5.0,))
    handoff.write_record(
        codex.sessions, "s1", "codex-harness", "main",
        {"thread_id": "locked-thread", "seen": "imp_0000_reply", "shared": True},
    )
    monkeypatch.setenv("FAKE_CODEX_RESUME_ERROR", "thread locked-thread already has an active writer")
    cancel = threading.Event()
    threading.Timer(0.1, cancel.set).start()
    history = [{"id": "imp_0000", "role": "user", "content": "hi"},
               {"id": "imp_0000_reply", "role": "assistant", "content": "hello"}]
    (text, _, _), _, _ = _run(_request("next", msg="m2", branch="branch_x"), history=history, cancel=cancel)
    assert text == ""
    assert codex.log("in", "thread/start") == []
    assert codex.log("in", "turn/start") == []
    assert "branch_x" not in handoff.read_records(codex.sessions, "s1", "codex-harness")


def test_omitted_branch_id_resumes_active_branch_instead_of_forking(codex):
    from openprogram.runtime.harnesses import handoff

    codex.sessions.update_session("s1", active_branch_id="branch_80757e30703c1915")
    handoff.write_record(
        codex.sessions, "s1", "codex-harness", "main",
        {"thread_id": "01a2028c", "seen": "imp_0000_reply", "shared": True},
    )
    handoff.write_record(
        codex.sessions, "s1", "codex-harness", "branch_80757e30703c1915",
        {"thread_id": "01a2028c", "seen": "m1_reply", "own_turns": ["t1"]},
    )
    codex.script([[]])
    history = [
        {"id": "imp_0000", "role": "user", "content": "hi"},
        {"id": "imp_0000_reply", "role": "assistant", "content": "hello"},
        {"id": "m1", "role": "user", "content": "chat"},
        {"id": "m1_reply", "role": "assistant", "content": "sure"},
    ]
    _run(_request("more", msg="m2", branch=None), history=history)
    assert codex.log("in", "thread/fork") == []
    assert codex.log("in", "thread/start") == []
    assert [row["params"]["threadId"] for row in codex.log("in", "thread/resume")] == ["01a2028c"]
    records = handoff.read_records(codex.sessions, "s1", "codex-harness")
    assert records["branch_80757e30703c1915"]["seen"] == "m2_reply"


def test_fork_sends_exclude_turns_and_raises_on_unexpected_error(codex, monkeypatch):
    from openprogram.models.providers.failures.errors import LLMError

    codex.script([[], []])
    _run(_request(msg="m1"))
    history = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m2", branch="b2"), history=history)
    [forked] = codex.log("in", "thread/fork")
    assert forked["params"]["excludeTurns"] is True

    monkeypatch.setenv("FAKE_CODEX_FORK_ERROR", "transient backend failure")
    with pytest.raises(LLMError, match="transient backend failure"):
        _run(_request(msg="m3", branch="b3"), history=history)
    assert len(codex.log("in", "thread/start")) == 1  # no silent fallback to thread/start


def test_process_pool_wait_closed_waits_for_closing_process_holding_same_thread():
    from openprogram.runtime.harnesses.codex.client import ProcessPool

    finished = threading.Event()

    class SlowServer:
        alive = True

        def __init__(self):
            self.loaded_threads = {"tid-shared"}

        def close(self, grace: float = 2.0):
            time.sleep(0.15)
            finished.set()

        kill = close

    pool = ProcessPool(idle_seconds=0.0, starter=lambda _a, _e: SlowServer())
    srv, _ = pool.acquire("s1:branch_a", extra_args=[], env={})
    pool.release("s1:branch_a", srv)
    assert not finished.is_set()
    pool.wait_closed("s1:branch_b", thread_id="tid-shared")
    assert finished.is_set()


def test_imported_codex_session_preserves_original_live_cwd_within_auto_placed_project(codex, monkeypatch, tmp_path):
    from openprogram.runtime.harnesses import handoff
    from openprogram.state.store.project import project_store

    project_root = tmp_path / "repo"
    sub_cwd = project_root / "subdir"
    sub_cwd.mkdir(parents=True)
    moved_root = tmp_path / "other-project"
    moved_root.mkdir()

    codex.sessions.update_session(
        "s1",
        imported_from={
            "agent": "codex",
            "source_id": "codex-t-cwd",
            "cwd": str(sub_cwd),
            "placed": True,
            "placed_project_id": "proj_wiki",
        },
    )
    handoff.write_record(
        codex.sessions, "s1", "codex-harness", "main",
        {"thread_id": "codex-t-cwd", "seen": "imp_0000_reply", "shared": True},
    )

    # 1. Auto-placed in proj_wiki whose workdir is project_root: preserve sub_cwd on resume.
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
        lambda *_a, **_k: {"workdir": str(project_root)},
    )
    monkeypatch.setattr(
        project_store, "project_for_session",
        lambda _sid: SimpleNamespace(id="proj_wiki", is_default=False),
    )
    codex.script([[], [], []])
    history = [{"id": "imp_0000", "role": "user", "content": "hi"},
               {"id": "imp_0000_reply", "role": "assistant", "content": "hello"}]
    _run(_request("continue", msg="m1", branch="b1"), history=history)
    assert codex.log("in", "thread/resume")[-1]["params"]["cwd"] == str(sub_cwd)
    assert codex.log("in", "turn/start")[-1]["params"]["cwd"] == str(sub_cwd)

    # 2. User manually moves the session to a different project: use the new project's workdir.
    codex.pool.close_all()
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
        lambda *_a, **_k: {"workdir": str(moved_root)},
    )
    monkeypatch.setattr(
        project_store, "project_for_session",
        lambda _sid: SimpleNamespace(id="proj_other", is_default=False),
    )
    history += [{"id": "m1", "role": "user", "content": "continue"},
                {"id": "m1_reply", "role": "assistant", "content": ""}]
    _run(_request("after move", msg="m2", branch="b1"), history=history)
    assert codex.log("in", "thread/resume")[-1]["params"]["cwd"] == str(moved_root)

    # 3. Back in auto-placed project, if original sub_cwd no longer exists, fall back to project_root.
    codex.pool.close_all()
    sub_cwd.rmdir()
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
        lambda *_a, **_k: {"workdir": str(project_root)},
    )
    monkeypatch.setattr(
        project_store, "project_for_session",
        lambda _sid: SimpleNamespace(id="proj_wiki", is_default=False),
    )
    history += [{"id": "m2", "role": "user", "content": "after move"},
                {"id": "m2_reply", "role": "assistant", "content": ""}]
    _run(_request("deleted dir", msg="m3", branch="b1"), history=history)
    assert codex.log("in", "thread/resume")[-1]["params"]["cwd"] == str(project_root)

    # 4. Legacy session without placed_project_id moved to an unrelated project uses new project workdir.
    sub_cwd.mkdir()
    codex.sessions.update_session(
        "s1",
        imported_from={
            "agent": "codex",
            "source_id": "codex-t-cwd",
            "cwd": str(sub_cwd),
            "placed": True,
        },
    )
    codex.pool.close_all()
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
        lambda *_a, **_k: {"workdir": str(moved_root)},
    )
    monkeypatch.setattr(
        project_store, "project_for_session",
        lambda _sid: SimpleNamespace(id="proj_other", path=str(moved_root), is_default=False),
    )
    codex.script([[]])
    history += [{"id": "m3", "role": "user", "content": "deleted dir"},
                {"id": "m3_reply", "role": "assistant", "content": ""}]
    _run(_request("legacy moved", msg="m4", branch="b1"), history=history)
    assert codex.log("in", "thread/resume")[-1]["params"]["cwd"] == str(moved_root)
