"""Calling, addressing and interrupting work without a model or a desktop."""
import asyncio

import pytest

from openprogram.programs.applications.live_control import jobs, task_control
from openprogram.programs.applications.live_control.commands import parse_line
from openprogram.programs.applications.live_control.executor import LiveExecutor


def _job(key, label, *apps):
    return jobs.Job(id=key, live_id="live", conversation="c", text=label, label=label, apps=frozenset(apps))


def test_an_ambiguous_label_never_selects_a_different_task():
    first = _job("one", "report", "calendar")
    second = _job("two", "calendar", "one")
    active = [first, second]
    with pytest.raises(ValueError, match="ambiguous"):
        task_control.control(active, {"task": "calendar", "action": "cancel"})
    assert not first._stopping and not second._stopping
    task_control.control(active, {"task": "one", "action": "pause"})
    assert first.paused and not second.paused
    task_control.control(active, {"task": "one", "action": "update", "prompt": "only last week"})
    assert first.paused and not second._words
    first.stop()
    assert first._may_step() == jobs.STOPPED


def test_refuse_conflicting_claims_before_launching_anything(monkeypatch):
    manager = jobs.JobManager()
    first, second = _job("a", "笔记", "notes"), _job("b", "日程", "notes", "com.apple.notes")
    started = []
    monkeypatch.setattr(manager, "_run", lambda *args: started.append(args))
    with pytest.raises(ValueError, match="owns"):
        manager._start([first, second], "", None)
    assert not started and manager.active("live") == []
    with pytest.raises(ValueError):
        task_control.batch([{"label": "A", "prompt": "p1"}, {"label": "a", "prompt": "p2"}], [])
    tasks = task_control.batch([{"label": str(i), "prompt": f"p{i}"} for i in range(5)], [first])
    assert len(tasks) == 5


def test_fallback_does_not_split_a_quotation_or_remove_a_constraint():
    assert task_control.parallel("写下“打开报告，同时核对发票”") is None
    assert task_control.parallel("读取文件，同时不要修改它") is None
    assert task_control.explicit("继续写摘要", [_job("x", "摘要")]) is None
    assert task_control.explicit("暂停摘要", [_job("x", "摘要")]) == {"action": "pause", "task": "摘要"}
    assert task_control.parallel("只说明步骤，别实际操作：打开备忘录，同时关闭日历") is None
    assert task_control.parallel("并行任务：整理报告 | 核对发票")["tasks"][1]["prompt"] == "核对发票"


def test_interruption_during_permission_or_display_wait_prevents_input(monkeypatch):
    async def scenario():
        ex = LiveExecutor(mode="background", refused=frozenset())
        waiting, wake = asyncio.Event(), asyncio.Event()

        async def watched():
            waiting.set()
            await wake.wait()

        ex.watched = watched
        monkeypatch.setattr(ex, "_exec_open", lambda *_: pytest.fail("stale command dispatched"))
        task = asyncio.create_task(ex.execute(parse_line('open "Calendar"'), None))
        await waiting.wait()
        ex.interrupt_pending()
        wake.set()
        assert "interrupted" in (await task).error

    asyncio.run(scenario())
