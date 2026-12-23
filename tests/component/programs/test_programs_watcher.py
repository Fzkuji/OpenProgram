"""The Programs watcher takes a fingerprint when a file event says so, not every few seconds."""
from __future__ import annotations

import os
import time
from types import SimpleNamespace

from openprogram.host._platform import changes
from openprogram.programs._host import watcher
from tests.support.file_notices import tell


def test_a_notice_of_a_file_in_a_package_wakes_the_watcher(tmp_path, monkeypatch):
    programs = tmp_path / "programs"
    (programs / "pkg").mkdir(parents=True)
    monkeypatch.setattr(watcher, "_watch_targets", lambda base: {(base, True, None)})
    monkeypatch.setattr(watcher, "_catalog_fingerprint", lambda base: ("same",))
    pass_ = watcher._Watcher(str(programs))
    try:
        with changes.listen(watcher.TOPIC) as listener:
            pass_.begin()
            tell(programs / "pkg" / "tool.py")
            assert listener.wait(0) == {watcher.TOPIC}
            tell(tmp_path / "elsewhere.py")
            assert listener.wait(0) == set()
    finally:
        changes.unwatch(programs, watcher.TOPIC)


def test_a_users_source_folder_can_be_renamed_with_the_folders_above_it(tmp_path, monkeypatch):
    source = tmp_path / "above" / "code" / "program"
    source.mkdir(parents=True)
    monkeypatch.setattr(watcher, "_watch_targets", lambda base: {(str(source.parent), False, None), (str(source), True, None)})
    monkeypatch.setattr(watcher, "_catalog_fingerprint", lambda base: ("same",))
    pass_ = watcher._Watcher(str(tmp_path / "programs"))
    try:
        with changes.listen(watcher.TOPIC) as listener:
            pass_.begin()
            changes.start_watching()
            time.sleep(1.5)  # the watcher has started on the folders
            (source / "tool.py").write_text("x = 1\n", encoding="utf-8")
            assert listener.wait(10.0) == {watcher.TOPIC}
            (tmp_path / "above").rename(tmp_path / "renamed")
            # Elsewhere the system tells of changes in the watched folder, not of a new name above it:
            # there the watcher finds out when it looks again (RESYNC_SECONDS).
            if os.name == "nt":
                assert listener.wait(10.0) == {watcher.TOPIC}
    finally:
        changes.stop_watching()
        for path in (source, source.parent):
            changes.unwatch(path, watcher.TOPIC)


def test_an_event_that_changes_no_fingerprint_does_not_rescan(monkeypatch):
    from openprogram.programs._host import registry

    rescans = []
    monkeypatch.setattr(registry, "rescan", lambda: rescans.append(1) or {"added": []})
    monkeypatch.setattr(watcher, "_emit_changed", lambda added: None)
    monkeypatch.setattr(watcher, "_watch_targets", lambda base: set())
    fingerprints = iter([("a",), ("a",), ("b",)])
    monkeypatch.setattr(watcher, "_catalog_fingerprint", lambda base: next(fingerprints))
    pass_ = watcher._Watcher("programs")
    pass_.begin()
    pass_.step()
    assert rescans == []
    pass_.step()
    assert rescans == [1]
    assert pass_.retry_at is None


def test_the_watched_directories_follow_the_sources(monkeypatch):
    calls = []

    def watch(path, topic, *, recursive, names, movable):
        calls.append(("+", path, recursive))
        return SimpleNamespace(close=lambda: calls.append(("-", path)))

    monkeypatch.setattr(changes, "watch", watch)
    targets = [{("/p", True, None), ("/app", True, None)}]
    monkeypatch.setattr(watcher, "_watch_targets", lambda base: targets[0])
    pass_ = watcher._Watcher("/p")
    pass_.follow_sources()
    assert sorted(calls) == [("+", "/app", True), ("+", "/p", True)]
    calls.clear()
    targets[0] = {("/p", True, None), ("/other", True, None)}
    pass_.follow_sources()
    assert calls == [("+", "/other", True), ("-", "/app")]
