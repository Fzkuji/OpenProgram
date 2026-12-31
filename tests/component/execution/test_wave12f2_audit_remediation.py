"""Wave 12F-2 tests: P1/P2 audit remediations across gateways, adapters, PR gates, index, SDK, prompts, and waits."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from openprogram.interfaces.sdk.middleware import _strip_json_fences
from openprogram.interfaces.sdk.sync import _Loop, Session
from openprogram.interfaces.server.replay_buffer import (
    CrossWorkerBroadcastBridge,
    FrameReplayBuffer,
)
from openprogram.interfaces.server.routes import (
    anthropic_compatible,
    openai_compatible,
)
from openprogram.interfaces.server.websocket_actions.folder_git import (
    handle_git_create_pr,
)
from openprogram.runtime.context.prompt_assembly import components as prompt_components
from openprogram.runtime.execution import AttemptStore, ExecutionStore
from openprogram.runtime.execution import waits as waits_mod
from openprogram.runtime.execution.model import CommandKind
from openprogram.runtime.execution.waits import (
    DurableWaitStore,
    WaitStatus,
)
from openprogram.runtime.verification.gates import verify_repo_for_pr
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
)
from openprogram.state.code_index import RepoCodeIndex


class _MockWS:
    def __init__(self, scope: dict | None = None) -> None:
        self.scope = scope or {}
        self.frames: list[dict] = []

    async def send_text(self, raw: str) -> None:
        self.frames.append(json.loads(raw))


class _FakeTurnRun:
    def __init__(self, session_id: str, events: list[tuple[str, object]]) -> None:
        self.session_id = session_id
        self.execution_id = "exec_wave12f2"
        self._events = events
        self.left = False

    async def events(self):
        for item in self._events:
            yield item

    def leave(self) -> None:
        self.left = True


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))


def test_wave12f2_anthropic_non_double_count_and_responses_output_index() -> None:
    turn_res = SimpleNamespace(
        final_text="done",
        failed=False,
        error=None,
        error_reason=None,
        usage={
            "input_tokens": 100,
            "output_tokens": 25,
            "cache_read_tokens": 500,
            "cache_write_tokens": 50,
        },
    )
    payload_u = anthropic_compatible._anthropic_usage_payload(turn_res, include_input=True)
    assert payload_u["input_tokens"] == 100
    assert payload_u["output_tokens"] == 25
    assert payload_u["cache_read_input_tokens"] == 500
    assert payload_u["cache_creation_input_tokens"] == 50

    # Streaming /v1/messages includes input_tokens in message_delta
    ant_run = _FakeTurnRun("s_ant", [("text", "done"), ("done", turn_res)])

    async def _collect_ant() -> str:
        chunks = [c.decode("utf-8") async for c in anthropic_compatible._anthropic_stream(ant_run, "main", "msg_1")]
        return "".join(chunks)

    sse_ant = asyncio.run(_collect_ant())
    assert '"type": "message_delta"' in sse_ant
    assert '"input_tokens": 100' in sse_ant

    # Streaming /v1/responses preserves message@0, reasoning@1 (rs_*), tool_call@2
    resp_run = _FakeTurnRun(
        "s_resp",
        [
            ("thinking", "pondering..."),
            ("tool_call", {"id": "c1", "name": "read", "arguments": {"path": "x.py"}}),
            ("text", "done"),
            ("done", turn_res),
        ],
    )

    async def _collect_resp() -> dict[str, dict]:
        events: dict[str, list[dict]] = {}
        cur_evt = ""
        async for raw in openai_compatible._response_chunks(resp_run, "main", "resp_1", 100):
            for line in raw.decode("utf-8").splitlines():
                if line.startswith("event: "):
                    cur_evt = line[len("event: "):]
                elif line.startswith("data: "):
                    events.setdefault(cur_evt, []).append(json.loads(line[len("data: "):]))
        return events  # type: ignore[return-value]

    evts = asyncio.run(_collect_resp())
    rs_delta = evts["response.reasoning_summary_text.delta"][0]
    assert rs_delta["item_id"] == "rs_resp_1"
    assert rs_delta["output_index"] == 1
    completed = evts["response.completed"][0]["response"]
    assert [it["type"] for it in completed["output"]] == ["message", "reasoning", "function_call"]
    assert completed["output"][0]["id"] == "msg_resp_1"
    assert completed["output"][1]["id"] == "rs_resp_1"


def test_wave12f2_bridge_starts_at_the_head_cursor(tmp_path: Path) -> None:
    # SQLite head_seq + CrossWorkerBroadcastBridge skips historical replay on start()
    adapter = LocalSQLiteStateAdapter(tmp_path / "state.db")
    try:
        adapter.publish("ws_broadcast", json.dumps({"origin_worker": "old", "payload": "hist1"}))
        adapter.publish("ws_broadcast", json.dumps({"origin_worker": "old", "payload": "hist2"}))
        assert adapter.head_seq("ws_broadcast") == 2

        buf_b = FrameReplayBuffer()
        bridge_b = CrossWorkerBroadcastBridge(adapter, worker_id="worker-b", replay_buffer=buf_b)
        bridge_b.start(poll_interval_s=0.25)
        try:
            assert bridge_b._cursor == 2
            assert buf_b.replay_since(0).entries == ()
        finally:
            bridge_b.stop()
    finally:
        adapter.close()


def test_wave12f2_pr_gate_path_validation_and_base_branch_diff(tmp_path: Path, monkeypatch) -> None:
    # 1. Invalid path rejected before running verify_repo_for_pr
    called = []
    monkeypatch.setattr("openprogram.runtime.verification.gates.verify_repo_for_pr", lambda *a, **kw: called.append(a) or {"passed": True})
    ws = _MockWS()
    asyncio.run(handle_git_create_pr(ws, {"path": str(tmp_path / "does_not_exist"), "verified": True}))
    assert called == []
    assert ws.frames[0]["data"]["ok"] is False

    # 2. verify_repo_for_pr diffs base_branch...HEAD when working tree is clean
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "ok.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    subprocess.run(["git", "checkout", "-b", "feat"], cwd=repo, check=True, capture_output=True)
    (repo / "broken.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "broken.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "broken commit"], cwd=repo, check=True, capture_output=True)

    gate = verify_repo_for_pr(repo, base_branch="main")
    assert gate["passed"] is False


def test_wave12f2_p2_code_index_sdk_prompt_and_waits(tmp_path: Path, monkeypatch) -> None:
    # 1. CodeIndex PageRank preserves cross-kind calls + deferred pool close
    repo = tmp_path / "code_repo"
    repo.mkdir()
    (repo / "a.py").write_text("from b import helper_fn\n\ndef entry_pt():\n    return helper_fn()\n", encoding="utf-8")
    (repo / "b.py").write_text("class Box:\n    pass\n\ndef helper_fn():\n    return 1\n", encoding="utf-8")
    idx = RepoCodeIndex(repo, db_path=tmp_path / "idx.sqlite")
    try:
        idx.refresh()
        res = idx.hybrid_search("helper_fn", kind="function", limit=5)
        assert len(res) >= 1 and res[0]["name"] == "helper_fn"
        # Deferred close while borrowed stays open until exit
        with idx._borrow():
            idx._defer_or_close()
            assert idx._closed is False
        assert idx._closed is True
    finally:
        idx.close()

    # 2. _strip_json_fences handles leading prose + Session.stream_object calls aclose() on early exit
    prose_fenced = 'Sure! Here is the JSON:\n```json\n{"ok": true}\n```\nHope that helps.'
    assert _strip_json_fences(prose_fenced) == '{"ok": true}'
    partial_fenced = 'Thinking first...\n```json\n{"ok": tr'
    assert _strip_json_fences(partial_fenced) == '{"ok": tr'

    closed_stream = []

    class _FakeInner:
        def stream_object(self, *_a, **_kw):
            async def _gen():
                try:
                    yield {"partial": 1}
                    yield {"partial": 2}
                finally:
                    closed_stream.append(True)

            return _gen()

    loop = _Loop()
    try:
        sess = Session(loop, _FakeInner())
        for _chunk in sess.stream_object("hi", dict):
            break
        assert closed_stream == [True]
    finally:
        loop.stop()

    # 3. Legacy MemoryFactStore verified-facts injection has been removed
    assert not hasattr(prompt_components, "_build_verified_facts_block")
    assert not hasattr(prompt_components, "reset_verified_fact_store_cache")

    # 4. Waits: an answer that comes after the end of an approval expires it
    estore = ExecutionStore(tmp_path / "waits.sqlite")
    wstore = DurableWaitStore(estore)
    estore.create_revision(manifest={}, revision_id="rev_w")
    ex = estore.create_execution(session_id="s_w", revision_id="rev_w")
    att, ex = AttemptStore(estore).lease(ex.execution_id, expected_version=ex.status_version, owner_id="o1")
    att, ex = AttemptStore(estore).activate(att.attempt_id, generation=att.generation, expected_execution_version=ex.status_version)

    import time as _time

    t0 = _time.time()
    w_app = wstore.open_wait(
        execution_id=ex.execution_id,
        attempt_id=att.attempt_id,
        generation=att.generation,
        kind="approval",
        request={"tool": "bash", "risk_level": "high", "options": ["允许", "拒绝"]},
        policy_snapshot={
            "version": 1,
            "kind": "approval",
            "mode": "live",
            "producer_id": "p1",
            "allowed_scopes": ["once"],
            "on_answer": "continue",
            "on_decline": "continue",
            "on_timeout": "expire",
        },
        expires_at=t0 + 10.0,
    )
    ex_now = estore.get_execution(ex.execution_id)
    assert ex_now is not None
    with monkeypatch.context() as mp:
        mp.setattr(waits_mod.time, "time", lambda: t0 + 20.0)
        _cmd, exp_rec, _dup = wstore.resolve_with_command(
            command_id="cmd_exp_1",
            execution_id=ex.execution_id,
            expected_version=ex_now.status_version,
            actor={"kind": "owner", "id": "owner", "principal_id": "owner"},
            kind=CommandKind.WAIT_ANSWER,
            wait_id=w_app.wait_id,
            generation=w_app.claim_generation,
            answer={"answer": "allow", "scope": "once"},
        )
    assert exp_rec.status is WaitStatus.EXPIRED
