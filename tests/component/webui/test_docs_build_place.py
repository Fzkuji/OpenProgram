"""The Worker never builds the documentation site itself: ten or more seconds of processor time."""
from __future__ import annotations

import os
import threading

from openprogram.interfaces.server.routes import docs
from openprogram.operations.utility_host import service
from openprogram.operations.utility_host.jobs import JOBS


def _check_now(monkeypatch):
    monkeypatch.setattr(docs, "_LAST_CHECK", 0.0)
    docs._maybe_rebuild()
    for thread in threading.enumerate():
        if thread.name == "docs-mtime-check":
            thread.join(10)
            assert not thread.is_alive()


def test_a_stale_site_is_built_by_the_utility_host(tmp_path, monkeypatch):
    (tmp_path / "docs" / "_site").mkdir(parents=True)
    page = tmp_path / "docs" / "page.html"
    page.write_text("<p>new</p>", encoding="utf-8")
    index = tmp_path / "docs" / "_site" / "index.html"
    index.write_text("", encoding="utf-8")
    os.utime(index, (1, 1))
    asked: list[str] = []
    monkeypatch.setattr(docs, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(docs, "_is_source_checkout", lambda: True)
    monkeypatch.setattr(service.UtilityHost, "call", lambda self, name, args=None, **_: asked.append(name) or {})

    _check_now(monkeypatch)
    assert asked == ["docs.build"]
    os.utime(page, (1, 1))
    _check_now(monkeypatch)
    assert asked == ["docs.build"], "nothing changed since the site was built"


def test_the_job_is_the_build_and_holds_up_no_other_job():
    """One process runs one job at a time, and somebody waits for the ones of ``bulk``."""
    assert JOBS["docs.build"].function() is docs.build_site
    assert [name for name, job in JOBS.items() if job.process == JOBS["docs.build"].process] == ["docs.build"]


def test_chat_workers_do_not_scan_the_source_docs(tmp_path, monkeypatch):
    from tests.support.live_worker import live_worker

    scanned = []
    monkeypatch.setattr(docs, "_is_source_checkout", lambda: True)
    monkeypatch.setattr(docs, "_newest_mtime", lambda root, **kwargs: scanned.append(root) or 0)
    with live_worker(tmp_path):
        # Exercise the check that runs after a page opens, without waiting for the timer.
        _check_now(monkeypatch)
    assert not scanned
    assert docs._is_source_checkout()
