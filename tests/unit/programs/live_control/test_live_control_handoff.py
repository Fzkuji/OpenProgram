"""Unit tests for Live Control task handoff to conversation Agent (Work Order D7)."""
from __future__ import annotations

import base64
import threading
from typing import Any

import pytest

from openprogram.programs.applications.live_control.commands import (
    MUTATING,
    Command,
    Rejected,
    parse_line,
)
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.handoff import (
    DEFAULT_WAIT_SECONDS,
    HANDOFF_AUTOMATION,
    RESULT_PREVIEW_CHARS,
    TITLE_MAX_CHARS,
    HandoffError,
    HandoffManager,
)
from openprogram.programs.applications.live_control.realtime import TOOLS
from openprogram.runtime.permissions.identity import HANDOFF_TURNS


def _allow_click(*_args: Any, **_kwargs: Any) -> tuple[bool, str, str]:
    return True, "", ""


def _deny_click(*_args: Any, **_kwargs: Any) -> tuple[bool, str, str]:
    return False, "physical_input_required", "Please click Send with your mouse to confirm."


def _unavailable_click(*_args: Any, **_kwargs: Any) -> tuple[bool, str, str]:
    return False, "physical_check_unavailable", "Accessibility permission is required to verify physical clicks."


class _FakeSessionStore:
    def __init__(self, metas: dict[str, dict[str, Any]] | None = None) -> None:
        self.metas: dict[str, dict[str, Any]] = dict(metas or {})
        self.created: list[dict[str, Any]] = []

    def get_session_meta(self, session_id: str) -> dict[str, Any] | None:
        return self.metas.get(session_id)

    def create_session(
        self,
        session_id: str,
        agent_id: str,
        *,
        title: str = "",
        project_id: str | None = None,
        **_extra: Any,
    ) -> None:
        row = {
            "id": session_id,
            "agent_id": agent_id,
            "title": title,
            "project_id": project_id or "default",
            "archived": False,
        }
        self.metas[session_id] = row
        self.created.append(row)


class _FakeLiveSession:
    def __init__(self, *, session_id: str = "lc_test1", jpeg: bytes = b"\xff\xd8img\xff\xd9") -> None:
        self.id = session_id
        self.state = "idle"
        self.ring = FrameRing()
        if jpeg:
            self.ring.push(jpeg=jpeg, width=640, height=400)
        self.signals: list[tuple[str, dict[str, Any]]] = []

    def _signal(self, event_type: str, **data: Any) -> None:
        self.signals.append((event_type, data))


# ---------------------------------------------------------------------------
# 1. Command DSL, realtime TOOLS, and automation permission contract
# ---------------------------------------------------------------------------


def test_handoff_command_and_realtime_tool_and_automation_not_in_handoff_turns():
    cmd = parse_line('handoff "Fix the failing pytest in auth.py"')
    assert isinstance(cmd, Command)
    assert cmd.verb == "handoff"
    assert cmd.args == {"task": "Fix the failing pytest in auth.py"}
    assert "handoff" not in MUTATING

    assert isinstance(parse_line("handoff"), Rejected)
    assert isinstance(parse_line('handoff ""'), Rejected)
    assert isinstance(parse_line('handoff "a" "b"'), Rejected)

    handoff_tools = [t for t in TOOLS if t.get("name") == "handoff"]
    assert len(handoff_tools) == 1
    assert handoff_tools[0]["type"] == "function"
    assert handoff_tools[0]["parameters"]["required"] == ["task"]
    assert handoff_tools[0]["parameters"]["properties"]["task"]["type"] == "string"

    # Per #wo-D7: automation="live_control" must NOT be in HANDOFF_TURNS
    assert HANDOFF_AUTOMATION == "live_control"
    assert HANDOFF_AUTOMATION not in HANDOFF_TURNS


# ---------------------------------------------------------------------------
# 2. Physical click confirmation required (D6 gate)
# ---------------------------------------------------------------------------


def test_submit_without_physical_click_is_refused_and_never_starts():
    started: list[dict[str, Any]] = []
    store = _FakeSessionStore({"conv_1": {"id": "conv_1", "agent_id": "agent_a", "title": "My Chat"}})

    def fake_turn(session_id: str, agent_id: str, text: str, **kwargs: Any) -> str:
        started.append({"session_id": session_id, "agent_id": agent_id, "text": text, **kwargs})
        return "exec_1"

    mgr = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_deny_click,
    )
    rec = mgr.propose(task="Refactor parser", target_session_id="conv_1")
    with pytest.raises(HandoffError) as exc_info:
        mgr.submit(rec.handoff_id)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "physical_input_required"
    assert started == []
    assert mgr.get(rec.handoff_id).status == "draft"

    # Monitor unavailable -> 403 physical_check_unavailable, never silently bypasses
    mgr_unavail = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_unavailable_click,
    )
    rec2 = mgr_unavail.propose(task="Refactor parser", target_session_id="conv_1")
    with pytest.raises(HandoffError) as exc_info2:
        mgr_unavail.submit(rec2.handoff_id)
    assert exc_info2.value.status_code == 403
    assert exc_info2.value.code == "physical_check_unavailable"
    assert started == []


# ---------------------------------------------------------------------------
# 3. Busy conversation queues and cancellation prevents starting
# ---------------------------------------------------------------------------


def test_busy_conversation_queues_and_cancel_prevents_turn_start():
    entered = threading.Event()
    wake = threading.Event()
    cancelled_seen = threading.Event()
    turn_started = False
    store = _FakeSessionStore({"conv_busy": {"id": "conv_busy", "agent_id": "agent_busy", "title": "Busy Chat"}})

    def fake_turn(session_id: str, agent_id: str, text: str, *, give_up_when=None, **_kwargs: Any) -> str | None:
        nonlocal turn_started
        entered.set()
        wake.wait(timeout=2.0)
        if give_up_when is not None and give_up_when():
            cancelled_seen.set()
            return None
        turn_started = True
        return "exec_never"

    mgr = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_allow_click,
    )
    rec = mgr.propose(task="Run full test suite", target_session_id="conv_busy")
    submitted = mgr.submit(rec.handoff_id)
    assert submitted.status == "queued"
    assert entered.wait(timeout=1.0)

    cancelled = mgr.cancel(rec.handoff_id)
    wake.set()
    assert cancelled.status == "cancelled"
    assert cancelled.cancelled is True
    assert cancelled_seen.wait(timeout=1.0)
    mgr.join(rec.handoff_id, timeout=1.0)
    assert not turn_started


# ---------------------------------------------------------------------------
# 4. Duplicate submit on the same card runs exactly one turn with msg_id=handoff_id
# ---------------------------------------------------------------------------


def test_duplicate_submit_deduplicates_and_passes_exact_owner_turn_args():
    calls: list[dict[str, Any]] = []
    done_ev = threading.Event()
    store = _FakeSessionStore({"conv_1": {"id": "conv_1", "agent_id": "agent_custom", "title": "Debug Chat"}})
    live = _FakeLiveSession(jpeg=b"\xff\xd8SCREENSHOT\xff\xd9")

    def fake_turn(session_id: str, agent_id: str, text: str, **kwargs: Any) -> str:
        calls.append({"session_id": session_id, "agent_id": agent_id, "text": text, **kwargs})
        on_done = kwargs.get("on_done")
        if on_done is not None:
            on_done({"text": "Fixed the bug and all tests passed."})
        done_ev.set()
        return "exec_once"

    mgr = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_allow_click,
    )
    rec = mgr.propose(task="Initial task", target_session_id="conv_1", live_session=live)
    r1 = mgr.submit(rec.handoff_id, task="Edited task by user", with_screenshot=True, live_session=live)
    r2 = mgr.submit(rec.handoff_id, task="Second click", with_screenshot=True, live_session=live)
    assert done_ev.wait(timeout=1.0)
    mgr.join(rec.handoff_id, timeout=1.0)

    assert len(calls) == 1
    assert r1.handoff_id == r2.handoff_id
    call = calls[0]
    assert call["session_id"] == "conv_1"
    assert call["agent_id"] == "agent_custom"
    assert call["text"] == "Edited task by user"
    assert call["name"] == f"live-control-{rec.handoff_id}"
    assert call["automation"] == "live_control"
    assert call["msg_id"] == rec.handoff_id
    assert call["wait_s"] == DEFAULT_WAIT_SECONDS == 600
    assert call["attachments"] == [
        {
            "type": "image",
            "media_type": "image/jpeg",
            "data": base64.b64encode(b"\xff\xd8SCREENSHOT\xff\xd9").decode("ascii"),
        }
    ]
    final = mgr.get(rec.handoff_id)
    assert final.status == "done"
    assert final.result_preview == "Fixed the bug and all tests passed."


# ---------------------------------------------------------------------------
# 5. Archived or deleted conversation falls back to new conversation with notice
# ---------------------------------------------------------------------------


def test_archived_or_deleted_target_creates_new_conversation_with_notice():
    calls: list[dict[str, Any]] = []
    store = _FakeSessionStore({
        "conv_archived": {"id": "conv_archived", "agent_id": "old_agent", "title": "Old", "archived": True},
    })

    def fake_turn(session_id: str, agent_id: str, text: str, **kwargs: Any) -> str:
        calls.append({"session_id": session_id, "agent_id": agent_id, "text": text, **kwargs})
        on_done = kwargs.get("on_done")
        if on_done is not None:
            on_done("ok")
        return "exec_new"

    mgr = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default_42"},
        physical_checker=_allow_click,
    )

    long_task = "Investigate the memory leak across all worker threads and add regression coverage"
    # Case A: Archived conversation -> falls back to new conversation + notice
    rec_arch = mgr.propose(task=long_task, target_session_id="conv_archived")
    mgr.submit(rec_arch.handoff_id, with_screenshot=False)
    mgr.join(rec_arch.handoff_id, timeout=1.0)

    final_arch = mgr.get(rec_arch.handoff_id)
    assert final_arch.target_session_id != "conv_archived"
    assert final_arch.fallback_notice
    assert final_arch.target_title == long_task[:TITLE_MAX_CHARS]
    assert len(store.created) == 1
    assert store.created[0]["agent_id"] == "agent_default_42"
    assert store.created[0]["title"] == long_task[:30]
    assert calls[0]["attachments"] is None

    # Case B: Deleted / missing conversation -> falls back to new conversation + notice
    rec_del = mgr.propose(task="Summarize logs", target_session_id="conv_deleted")
    mgr.submit(rec_del.handoff_id, with_screenshot=False)
    mgr.join(rec_del.handoff_id, timeout=1.0)
    final_del = mgr.get(rec_del.handoff_id)
    assert final_del.target_session_id != "conv_deleted"
    assert final_del.fallback_notice
    assert len(store.created) == 2

    # Case C: No target conversation (opened from tray/app) -> creates new conversation without fallback notice
    rec_fresh = mgr.propose(task="Draft release notes", target_session_id=None)
    mgr.submit(rec_fresh.handoff_id, with_screenshot=False)
    mgr.join(rec_fresh.handoff_id, timeout=1.0)
    final_fresh = mgr.get(rec_fresh.handoff_id)
    assert final_fresh.fallback_notice is None
    assert final_fresh.target_title == "Draft release notes"
    assert len(store.created) == 3


# ---------------------------------------------------------------------------
# 6. Closing HUD / Live Control session does NOT cancel handed-off task
# ---------------------------------------------------------------------------


def test_closing_live_session_does_not_cancel_submitted_handoff_and_truncates_200_chars():
    gate = threading.Event()
    done_ev = threading.Event()
    store = _FakeSessionStore({"conv_1": {"id": "conv_1", "agent_id": "agent_a", "title": "Chat 1"}})
    live = _FakeLiveSession()
    long_reply = "A" * 260

    def fake_turn(session_id: str, agent_id: str, text: str, **kwargs: Any) -> str:
        gate.wait(timeout=2.0)
        on_done = kwargs.get("on_done")
        if on_done is not None:
            on_done({"text": long_reply})
        done_ev.set()
        return "exec_survive"

    mgr = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_allow_click,
    )
    rec = mgr.propose(task="Long research", target_session_id="conv_1", live_session=live)
    mgr.submit(rec.handoff_id, live_session=live)

    # Simulate closing the floating bar / stopping the Live Control session
    live.state = "stopped"
    gate.set()
    assert done_ev.wait(timeout=1.0)
    mgr.join(rec.handoff_id, timeout=1.0)

    final = mgr.get(rec.handoff_id)
    assert final.status == "done"
    assert final.execution_id == "exec_survive"
    assert len(final.result_preview) == RESULT_PREVIEW_CHARS == 200
    assert final.result_preview == "A" * 200


def test_busy_timeout_marks_failed_and_preserves_task_text():
    store = _FakeSessionStore({"conv_busy": {"id": "conv_busy", "agent_id": "agent_a", "title": "Busy"}})

    def fake_turn(*_args: Any, **_kwargs: Any) -> None:
        return None  # timed out waiting for busy conversation

    mgr = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_allow_click,
    )
    rec = mgr.propose(task="Keep this task text on timeout", target_session_id="conv_busy")
    mgr.submit(rec.handoff_id)
    mgr.join(rec.handoff_id, timeout=1.0)

    final = mgr.get(rec.handoff_id)
    assert final.status == "failed"
    assert final.task == "Keep this task text on timeout"
    assert final.error and "10 minutes" in final.error


def test_realtime_handoff_tool_proposes_draft_and_notify_when_idle_sends_non_interrupting_note(monkeypatch):
    import asyncio

    from openprogram.programs.applications.live_control import handoff as handoff_mod
    from openprogram.programs.applications.live_control.decider import LocalDecider
    from openprogram.programs.applications.live_control.executor import LiveExecutor
    from openprogram.programs.applications.live_control.realtime import LiveEvent, RealtimeLiveSession
    from openprogram.programs.applications.live_control.safety import SafetyGate

    started: list[Any] = []
    store = _FakeSessionStore()
    mgr = HandoffManager(
        turn_starter=lambda *a, **kw: started.append((a, kw)) or "exec_never",
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_deny_click,
    )
    monkeypatch.setattr(handoff_mod, "get_handoff_manager", lambda: mgr)

    sent_notes: list[tuple[str, bool]] = []
    note_sent = asyncio.Event()

    class _FakeBackend:
        max_fps = 1.0
        resume_handle = None

        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveEvent] = asyncio.Queue()

        async def connect(self, system_prompt: str, tools: list[dict[str, Any]]) -> None:
            pass

        async def send_audio(self, pcm: bytes, sample_rate: int = 24000) -> None:
            pass

        async def send_frame(self, frame: Any, *, note: str = "") -> None:
            pass

        async def send_tool_result(self, call_id: str, output: dict[str, Any], *, respond: bool = True) -> None:
            pass

        async def send_text(self, text: str, *, respond: bool = False) -> None:
            sent_notes.append((text, respond))
            note_sent.set()

        async def events(self):
            while True:
                ev = await self.q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self) -> None:
            await self.q.put(LiveEvent("closed"))

    async def scenario():
        ring = FrameRing()
        ring.push(jpeg=b"\xff\xd8FRAME\xff\xd9", width=640, height=400)
        emitted: list[tuple[str, dict[str, Any]]] = []
        rt = RealtimeLiveSession(
            backend=_FakeBackend(),
            ring=ring,
            executor=LiveExecutor(mode="dry-run"),
            gate=SafetyGate(LocalDecider(), live=False),
            live_session_id="lc_rt_scope_1",
            on_event=lambda k, d: emitted.append((k, d)),
        )
        await rt.start()
        try:
            # 1. Model calls handoff(task) -> proposes draft card scoped to live_session_id, emits handoff.proposed, does NOT start turn!
            res = await rt._handle_tool("handoff", {"task": "Fix the failing unit test"})
            assert res["ok"] is True
            assert res["status"] == "awaiting_user_confirmation"
            hid = res["handoff_id"]
            rec = mgr.get(hid)
            assert rec is not None and rec.status == "draft"
            assert rec.live_session_id == "lc_rt_scope_1"
            assert any(r.handoff_id == hid for r in mgr.list_for_session("lc_rt_scope_1"))
            assert started == []
            assert any(k == "handoff.proposed" and d["handoff"]["handoff_id"] == hid for k, d in emitted)

            # 2. Completion notice waits while active response is in flight, then speaks when idle (respond=True)
            rt.backend._active_response = True
            rt.notify_when_idle("Handed-off task finished: All tests pass.")
            await asyncio.sleep(0)
            assert sent_notes == []
            rt.backend._active_response = False
            await asyncio.wait_for(note_sent.wait(), timeout=1.0)
            assert sent_notes == [("Handed-off task finished: All tests pass.", True)]
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_d7_fix_real_d6_physical_approval_enforced_without_mock_checker():
    from types import SimpleNamespace

    from openprogram.programs.applications.live_control.session import LiveControlSession
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub

    now = [1000.0]
    store = _FakeSessionStore()
    started: list[Any] = []

    def fake_turn(session_id: str, agent_id: str, text: str, **kwargs: Any) -> str:
        started.append((session_id, agent_id, text))
        return "exec_real_d6"

    # Notice: NO physical_checker passed — exercises real _default_physical_check -> LiveControlSession.verify_physical_approval!
    mgr = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        clock=lambda: now[0],
    )
    sess = LiveControlSession(
        mode="background",
        planner_model="t/m",
        start_capture=False,
        start_input_tap=False,
    )
    sess.input_monitor._clock = lambda: now[0]
    sess._is_own_window_at = lambda _pt: True  # type: ignore[method-assign]
    sess._is_hud_focused = lambda: True  # type: ignore[method-assign]

    rec = mgr.propose(task="Deploy build", target_session_id="conv_1", live_session=sess)

    # 1. Monitor not active -> 403 physical_check_unavailable (never TypeError / HTTP 500)
    with pytest.raises(HandoffError) as exc1:
        mgr.submit(rec.handoff_id, live_session=sess)
    assert exc1.value.status_code == 403
    assert exc1.value.code == "physical_check_unavailable"

    # 2. Monitor active, no click yet -> 403 physical_input_required
    sess.input_monitor._subscription = SimpleNamespace(closed=False)
    now[0] += 0.6
    with pytest.raises(HandoffError) as exc2:
        mgr.submit(rec.handoff_id, live_session=sess)
    assert exc2.value.status_code == 403
    assert exc2.value.code == "physical_input_required"

    # 3. Real untagged physical left click after >= 0.5s -> succeeds!
    sess.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, point=(200.0, 400.0))
    res = mgr.submit(rec.handoff_id, live_session=sess)
    assert res.status in ("queued", "running", "done")
    mgr.join(rec.handoff_id, timeout=1.0)
    assert len(started) == 1

    # 4. Fallback path: object with only input_monitor (no verify_physical_approval) uses real consume_physical_approval signature
    class _MonitorOnlySession:
        def __init__(self) -> None:
            self.id = "lc_mon_only"
            self.input_monitor = sess.input_monitor
            self._is_own_window_at = lambda _pt: True
            self._is_hud_focused = lambda: True

    mon_sess = _MonitorOnlySession()
    rec2 = mgr.propose(task="Second task", target_session_id="conv_1", live_session=mon_sess)
    now[0] += 0.6
    # Without a new physical click, previous click is already consumed -> 403 physical_input_required
    with pytest.raises(HandoffError) as exc3:
        mgr.submit(rec2.handoff_id, live_session=mon_sess)
    assert exc3.value.status_code == 403
    assert exc3.value.code == "physical_input_required"

    sess.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, point=(200.0, 400.0))
    res2 = mgr.submit(rec2.handoff_id, live_session=mon_sess)
    assert res2.status in ("queued", "running", "done")
    mgr.join(rec2.handoff_id, timeout=1.0)
    assert len(started) == 2


def test_d7_fix_planner_handoff_command_proposes_card_never_runs_executor_and_prompts_include_handoff(monkeypatch):
    import asyncio

    from openprogram.programs.applications.live_control import handoff as handoff_mod
    from openprogram.programs.applications.live_control.decider import LocalDecider
    from openprogram.programs.applications.live_control.executor import LiveExecutor
    from openprogram.programs.applications.live_control.planner import (
        LivePlanner,
        PlannerConfig,
        system_prompt_for_mode,
    )
    from openprogram.programs.applications.live_control.realtime import LIVE_PROMPT, realtime_prompt_for_mode
    from openprogram.programs.applications.live_control.safety import SafetyGate

    # Prompt guidance for handoff must be present in both text planner and realtime prompts
    for mode in ("dry-run", "background", "drive"):
        assert "handoff" in system_prompt_for_mode(mode).lower()
        assert "handoff" in realtime_prompt_for_mode(mode).lower()
    assert "handoff" in LIVE_PROMPT.lower()

    store = _FakeSessionStore()
    started: list[Any] = []
    mgr = HandoffManager(
        turn_starter=lambda *a, **kw: started.append((a, kw)) or "exec_never",
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_deny_click,
    )
    monkeypatch.setattr(handoff_mod, "get_handoff_manager", lambda: mgr)

    async def scenario(mode: str) -> None:
        ring = FrameRing()
        ring.push(jpeg=b"\xff\xd8SHOT\xff\xd9", width=640, height=400, scale=1.0)
        ex = LiveExecutor(mode=mode)
        exec_called: list[str] = []

        async def fail_if_called(cmd, frame):
            exec_called.append(cmd.raw)
            raise AssertionError(f"executor.execute must not be called for handoff: {cmd.raw}")

        ex.execute = fail_if_called  # type: ignore[method-assign]
        emitted: list[tuple[str, dict[str, Any]]] = []

        async def fake_stream(_m, _s, _u, _f, _t):
            yield 'handoff "Refactor the auth middleware and run tests"\n'

        planner = LivePlanner(
            model_ref="t/m",
            ring=ring,
            executor=ex,
            gate=SafetyGate(LocalDecider(), live=(mode != "dry-run")),
            decider=LocalDecider(),
            config=PlannerConfig(max_turns=2, verify_done=False),
            stream_fn=fake_stream,
            on_event=lambda k, d: emitted.append((k, d)),
            live_session_id=f"lc_plan_{mode}",
        )
        res = await planner.run("Refactor auth middleware")
        assert res.status == "done"
        assert exec_called == []
        assert started == []
        proposed = [d["handoff"] for k, d in emitted if k == "handoff.proposed"]
        assert len(proposed) == 1
        assert proposed[0]["task"] == "Refactor the auth middleware and run tests"
        assert proposed[0]["status"] == "draft"
        assert proposed[0]["live_session_id"] == f"lc_plan_{mode}"
        assert proposed[0]["has_screenshot"] is True

    asyncio.run(scenario("dry-run"))
    asyncio.run(scenario("background"))


def test_d7_fix_allow_empty_draft_for_editable_hud_card():
    store = _FakeSessionStore()
    mgr = HandoffManager(
        turn_starter=lambda *_a, **_kw: "exec_empty_draft",
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=_allow_click,
    )
    rec = mgr.propose(task="", target_session_id="conv_1", allow_empty=True)
    assert rec.status == "draft" and rec.task == ""
    # Submitting while still empty must fail with empty_task (400)
    with pytest.raises(HandoffError) as exc_info:
        mgr.submit(rec.handoff_id)
    assert exc_info.value.code == "empty_task"
    # Submitting once user edits task succeeds
    submitted = mgr.submit(rec.handoff_id, task="Write release notes")
    assert submitted.task == "Write release notes"
    mgr.join(rec.handoff_id, timeout=1.0)



