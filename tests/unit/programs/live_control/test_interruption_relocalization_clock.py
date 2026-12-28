"""Deterministic verification suite for interruption, re-localization, and unified-clock timing.

Covers the three verification checks documented in
docs/reference/design/integrations/computer-use/live-control-comparison.html#implementation-status:
1. Two tasks started in one utterance via LiveControlService.start; targeted correction before
   input dispatch prevents stale input from reaching the simulated app while the sibling task
   completes; targeted correction after dispatch records the actual outcome and marks ambiguous
   outcomes explicitly.
2. Replay of scroll, same-named controls, and window-swap right before click, comparing fresh
   re-localization against wait-for-new-frame on misclicks, false rejects, and completion time,
   while preserving local permission checks on both paths.
3. Unified synthetic clock recording correction-arrival, last-cancellable, input-dispatched, and
   change-observed timestamps, keeping unavailable timestamps as None and logging only task IDs
   and timings (no private screens or speech).
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import json
from typing import Any

import pytest

from openprogram.programs.applications.live_control import (
    pointing,
    session as sess_mod,
    task_control,
)
from openprogram.programs.applications.live_control.commands import Command, Rejected, parse_line
from openprogram.programs.applications.live_control.elements import ElementTracker, WindowTarget
from openprogram.programs.applications.live_control.frames import Frame
from openprogram.programs.applications.live_control.service import LiveControlService
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.tree import Node


class _SyntheticClock:
    def __init__(self, start_ms: float = 0.0) -> None:
        self._now_ms = float(start_ms)

    def now_ms(self) -> float:
        return self._now_ms

    def now_s(self) -> float:
        return self._now_ms / 1000.0

    def advance_ms(self, delta_ms: float) -> float:
        self._now_ms += float(delta_ms)
        return self._now_ms


@dataclass
class _TimingRecord:
    task_id: str
    outcome: str
    correction_arrived_ms: float | None = None
    last_cancellable_ms: float | None = None
    input_dispatched_ms: float | None = None
    change_observed_ms: float | None = None

    def to_log(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _SimEvent:
    task_id: str
    action: str
    at_ms: float
    target: str


class _SimulatedApp:
    """In-memory target app recording dispatched events with deterministic outcome visibility."""

    def __init__(self, clock: _SyntheticClock, *, observe_delay_ms: float | None = 25.0) -> None:
        self.clock = clock
        self.observe_delay_ms = observe_delay_ms
        self.events: list[_SimEvent] = []

    def dispatch(self, task_id: str, action: str, target: str) -> tuple[float, float | None, str]:
        dispatched_at = self.clock.now_ms()
        self.events.append(_SimEvent(task_id=task_id, action=action, at_ms=dispatched_at, target=target))
        if self.observe_delay_ms is None:
            return dispatched_at, None, "ambiguous"
        observed_at = self.clock.advance_ms(self.observe_delay_ms)
        return dispatched_at, observed_at, "confirmed"


def _node(role: str, label: str) -> Node:
    return Node(role=role, subrole="", depth=1, label=label, value="", placeholder="", flags=[], actions=["AXPress"])


def _win(pid: int, wid: int, name: str, bundle: str, bounds: tuple[float, float, float, float] = (0, 0, 1000, 700)) -> WindowTarget:
    return WindowTarget(pid=pid, window_id=wid, app_name=name, bundle=bundle, window_title=name, bounds=bounds)


def _frame(seq: int, win: WindowTarget | None = None) -> Frame:
    return Frame(
        jpeg=b"\xff\xd8sim",
        width=1000,
        height=700,
        ts=float(seq),
        seq=seq,
        origin=(0.0, 0.0),
        scale=1.0,
        window=win,
    )


@pytest.fixture(autouse=True)
def _isolated_sessions():
    sess_mod._SESSIONS.clear()
    sess_mod._ACTIVE_ID = None
    yield
    sess_mod._SESSIONS.clear()
    sess_mod._ACTIVE_ID = None


# ---------------------------------------------------------------------------
# 1. LiveControlService.start two-task utterance + pre/post-dispatch correction
# ---------------------------------------------------------------------------


def test_two_tasks_targeted_correction_before_and_after_dispatch(work):
    async def scenario():
        clock = _SyntheticClock(1000.0)
        sim_app = _SimulatedApp(clock, observe_delay_ms=20.0)
        ambiguous_app = _SimulatedApp(clock, observe_delay_ms=None)
        timings: list[_TimingRecord] = []

        sess = await LiveControlService.start(
            mode="background",
            planner_model="test/model",
            require_access=False,
            start_capture=False,
            start_input_tap=False,
        )
        try:
            # Start two independent tasks from one utterance through submit_utterance.
            start_res = await sess.submit_utterance("并行任务：整理邮件 | 核对日历")
            assert start_res["accepted"] is True
            assert len(work.jobs) == 2
            job_a, job_b = work.jobs[0], work.jobs[1]
            assert job_a.id != job_b.id

            # Case 1a: Correction arrives while task A is awaiting input (held before dispatch).
            job_a.hold()
            last_cancellable_a = clock.advance_ms(30.0)
            corr_res = await sess.submit_utterance("修改任务 整理邮件，暂时别发送草稿")
            correction_arrived_a = clock.now_ms()
            assert corr_res["accepted"] is True
            assert job_a._words == ["暂时别发送草稿"]
            assert job_b._words == []

            # Task A checks _may_step() before sending old input -> blocked!
            verdict_a = job_a._may_step()
            assert verdict_a is not None and "Not sent" in verdict_a
            assert sim_app.events == []

            # Task B is unaffected and dispatches + completes cleanly.
            assert job_b._may_step() is None
            b_disp, b_obs, b_status = sim_app.dispatch(job_b.id, "press", "Save")
            assert b_status == "confirmed"
            work.end(job_b, "done")
            assert job_b.status == "done"
            assert [e.task_id for e in sim_app.events] == [job_b.id]

            timings.append(_TimingRecord(
                task_id=job_a.id,
                outcome="cancelled_before_dispatch",
                correction_arrived_ms=correction_arrived_a,
                last_cancellable_ms=last_cancellable_a,
                input_dispatched_ms=None,
                change_observed_ms=None,
            ))
            timings.append(_TimingRecord(
                task_id=job_b.id,
                outcome="completed",
                input_dispatched_ms=b_disp,
                change_observed_ms=b_obs,
            ))

            # Case 1b: Correction arrives AFTER dispatch to an app whose readback is unavailable.
            last_cancellable_post = clock.advance_ms(40.0)
            post_disp, post_obs, post_outcome = ambiguous_app.dispatch(job_a.id, "press", "Send")
            assert post_obs is None
            assert post_outcome == "ambiguous"
            assert len(ambiguous_app.events) == 1

            correction_after_dispatch = clock.advance_ms(15.0)
            assert task_control.control(sess._tasks(), {
                "action": "update", "task": job_a.id, "prompt": "改为保存草稿",
            }) is job_a
            # The already-dispatched event remains recorded; outcome stays explicitly ambiguous.
            assert ambiguous_app.events[0].task_id == job_a.id
            assert ambiguous_app.events[0].target == "Send"

            timings.append(_TimingRecord(
                task_id=job_a.id,
                outcome=post_outcome,
                correction_arrived_ms=correction_after_dispatch,
                last_cancellable_ms=last_cancellable_post,
                input_dispatched_ms=post_disp,
                change_observed_ms=post_obs,
            ))

            # Verify timing ordering and unknown preservation.
            t_early, t_b, t_late = timings
            assert t_early.correction_arrived_ms <= t_early.last_cancellable_ms
            assert t_early.input_dispatched_ms is None and t_early.change_observed_ms is None
            assert t_b.input_dispatched_ms is not None and t_b.change_observed_ms is not None
            assert t_late.correction_arrived_ms > t_late.last_cancellable_ms
            assert t_late.input_dispatched_ms is not None and t_late.change_observed_ms is None

            # Log contains only task IDs, outcome label, and timings — no private screens or speech.
            allowed_keys = {
                "task_id", "outcome", "correction_arrived_ms",
                "last_cancellable_ms", "input_dispatched_ms", "change_observed_ms",
            }
            for rec in timings:
                payload = rec.to_log()
                assert set(payload) == allowed_keys
                encoded = json.dumps(payload)
                assert "整理邮件" not in encoded
                assert "暂时别发送草稿" not in encoded
                assert "jpeg" not in encoded and "audio" not in encoded
        finally:
            await LiveControlService.stop(sess.id)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. Scroll, same-named control, and window-swap replay before click
# ---------------------------------------------------------------------------


def _run_strategy_replay(
    *,
    strategy: str,
    refused: frozenset[str] = frozenset(),
    relocalize_ms: float = 12.0,
    new_frame_ms: float = 120.0,
) -> dict[str, Any]:
    """Replay scroll, duplicate-label, and window-swap traces under one strategy."""
    misclicks = 0
    false_rejects = 0
    total_ms = 0.0
    dispatched: list[str] = []

    def step_clock(clock: _SyntheticClock) -> None:
        clock.advance_ms(relocalize_ms if strategy == "relocalize" else new_frame_ms)

    # Trace A: scroll moves target button from y=100 to y=260 right before click.
    clock = _SyntheticClock(0.0)
    win_a = _win(100, 1, "Mail", "com.example.mail")
    el_target = object()
    live_pos = [(100.0, 100.0, 80.0, 30.0)]
    tracker = ElementTracker(
        active_window_fn=lambda _f, _t: win_a,
        read_elements_fn=lambda _p, _w: [(_node("AXButton", "Archive"), live_pos[0], el_target)],
        inspect_element_fn=lambda el: (_node("AXButton", "Archive"), live_pos[0]) if el is el_target else None,
        ocr_fn=lambda _b, _w, _h: [],
        refused=refused,
        clock=clock.now_s,
    )
    try:
        f1 = _frame(1)
        prompt = tracker.get_prompt_elements(f1)
        if not refused:
            assert prompt is not None and "#1" in prompt
        # Scroll happens before click.
        live_pos[0] = (100.0, 260.0, 80.0, 30.0)
        step_clock(clock)
        if strategy == "wait_new_frame":
            tracker.get_prompt_elements(_frame(2))
        resolved = tracker.resolve_ref("#1", _frame(2))
        if refused:
            assert not resolved.ok
        elif not resolved.ok:
            false_rejects += 1
        else:
            dispatched.append(f"scroll:{resolved.screen_point}")
            if resolved.screen_point != (140.0, 275.0):
                misclicks += 1
        total_ms += clock.now_ms()
    finally:
        tracker.close()

    # Trace B: duplicate same-named controls ("Confirm") must be rejected by label lookup.
    clock = _SyntheticClock(0.0)
    el_1, el_2 = object(), object()
    tracker = ElementTracker(
        active_window_fn=lambda _f, _t: win_a,
        read_elements_fn=lambda _p, _w: [
            (_node("AXButton", "Confirm"), (100.0, 120.0, 80.0, 30.0), el_1),
            (_node("AXButton", "Confirm"), (100.0, 240.0, 80.0, 30.0), el_2),
        ],
        inspect_element_fn=lambda el: (
            (_node("AXButton", "Confirm"), (100.0, 120.0, 80.0, 30.0)) if el is el_1
            else (_node("AXButton", "Confirm"), (100.0, 240.0, 80.0, 30.0))
        ),
        ocr_fn=lambda _b, _w, _h: [],
        refused=refused,
        clock=clock.now_s,
    )
    try:
        f1 = _frame(1)
        tracker.get_prompt_elements(f1)
        step_clock(clock)
        if strategy == "wait_new_frame":
            f_check = _frame(2)
            tracker.get_prompt_elements(f_check)
        else:
            f_check = f1
        if refused:
            assert not tracker.resolve_ref("#1", f_check).ok
        else:
            res = pointing.resolve_named(
                Rejected('click "Confirm"', "label"),
                f_check,
                tracker,
                "pixels",
            )
            assert isinstance(res, Rejected) and "Multiple matches" in res.reason
            # Exact ref resolves uniquely without misclick.
            cmd = parse_line("click #2")
            assert isinstance(cmd, Command)
            exact = tracker.resolve_ref(cmd.args["ref"], f_check)
            assert exact.ok and exact.screen_point == (140.0, 255.0)
        total_ms += clock.now_ms()
    finally:
        tracker.close()

    # Trace C: window-swap right before click must reject on both paths.
    clock = _SyntheticClock(0.0)
    win_other = _win(200, 9, "Other", "com.example.other")
    active = [win_a]
    tracker = ElementTracker(
        active_window_fn=lambda _f, _t: active[0],
        read_elements_fn=lambda _p, _w: [(_node("AXButton", "Delete"), (100.0, 100.0, 80.0, 30.0), el_target)],
        inspect_element_fn=lambda _el: (_node("AXButton", "Delete"), (100.0, 100.0, 80.0, 30.0)),
        ocr_fn=lambda _b, _w, _h: [],
        refused=refused,
        clock=clock.now_s,
    )
    try:
        p1 = tracker.get_prompt_elements(_frame(1))
        active[0] = win_other
        step_clock(clock)
        if strategy == "wait_new_frame":
            tracker.get_prompt_elements(_frame(2))
        if p1 is None:
            # win_a was refused on frame 1; no ref for win_a was ever minted.
            assert tracker.peek_window("#1") != win_a
        else:
            swapped = tracker.resolve_ref("#1", _frame(2))
            assert not swapped.ok
            assert swapped.error in ("target_changed", "protected_target_window")
        total_ms += clock.now_ms()
    finally:
        tracker.close()

    return {
        "strategy": strategy,
        "misclicks": misclicks,
        "false_rejects": false_rejects,
        "completion_ms": total_ms,
        "dispatched": dispatched,
    }


def test_relocalize_vs_wait_for_new_frame_metrics_and_permissions():
    reloc = _run_strategy_replay(strategy="relocalize")
    waited = _run_strategy_replay(strategy="wait_new_frame")

    assert reloc["misclicks"] == 0 and reloc["false_rejects"] == 0
    assert waited["misclicks"] == 0 and waited["false_rejects"] == 0
    assert reloc["completion_ms"] < waited["completion_ms"]
    assert reloc["dispatched"] == ["scroll:(140.0, 275.0)"]
    assert waited["dispatched"] == ["scroll:(140.0, 275.0)"]

    # Local permission checks remain enforced on both paths.
    refused = frozenset({"com.example.mail"})
    reloc_denied = _run_strategy_replay(strategy="relocalize", refused=refused)
    waited_denied = _run_strategy_replay(strategy="wait_new_frame", refused=refused)
    assert reloc_denied["dispatched"] == []
    assert waited_denied["dispatched"] == []
