"""These tests drive macOS doubles unless they ask for Windows, on whichever system they run."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.programs.applications.live_control import history, host, jobs


@pytest.fixture(autouse=True)
def _macos_host(monkeypatch):
    monkeypatch.setattr(host, "system", lambda: "darwin")


@pytest.fixture(autouse=True)
def work(monkeypatch):
    """Requests reach a manager whose work nobody does: it goes on until ``end``. What is written is kept here."""
    manager = jobs.JobManager()
    work = SimpleNamespace(jobs=[], notes=[], written=[], end=manager._end)

    def schedule():
        # These tests simulate the worker consuming each request immediately. The real
        # scheduler (including pause, starvation and cancellation) has its own manager tests.
        while manager._queue:
            _, (job, note, _before) = manager._queue.popitem(last=False)
            job._withdraw = job._resume_queued = None
            job._first = ""  # its turn has the words
            work.jobs.append(job)
            work.notes.append(note)

    monkeypatch.setattr(manager, "_schedule", schedule)
    monkeypatch.setattr(jobs, "_manager", manager)
    monkeypatch.setattr(history, "ensure_conversation", lambda conversation, *_args, **_draft: conversation or "chat_1")
    monkeypatch.setattr(history, "write_exchange", lambda *args: work.written.append(args))
    return work
