"""What uses the disk is measured, shown, and cleared without taking anything else away."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from openprogram.host._platform import disk_space
from openprogram.operations.storage import clearing, limits, report
from openprogram.operations.storage.categories import BY_ID, CATEGORIES, category_of
from openprogram.runtime.context.session_database import default_db
from openprogram.state import free_space
from openprogram.state.store.record import close_all


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    state = home / ".openprogram"
    state.mkdir(parents=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("APPDATA", str(home / "roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_DATA_DIR", raising=False)
    monkeypatch.setattr(report, "_unwritten", None)
    # The process-wide store belongs to the state directory of whichever test asked first.
    monkeypatch.setattr("openprogram.state.store.session.session_store.shared._default_store", None)
    yield state
    close_all()


def _file(path: Path, size: int, *, age: float = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    if age:
        when = time.time() - age
        os.utime(path, (when, when))
    return path


def _size(path: Path) -> int:
    return disk_space.bytes_below(path)


def _by_id(view: dict) -> dict:
    return {row["id"]: row for row in view["categories"]}


def test_every_kind_is_counted_once_and_a_link_leads_nowhere(state, tmp_path):
    _file(state / "config.json", 5000)
    _file(state / "logs" / "runtime.log", 9000)
    _file(state / "worker.log.1", 6000)
    _file(state / "cache" / "file-thumbnails" / "a.png", 20_480)
    _file(state / "cache" / "other" / "b", 7000)
    _file(state / "runtime" / "toolchain" / "cache" / "npm" / "c", 30_000)
    _file(state / "runtime" / "versions" / "v" / "d", 40_000)
    outside = _file(tmp_path / "outside" / "large", 900_000)
    try:
        os.symlink(outside.parent, state / "trash", target_is_directory=True)
    except OSError:
        pass    # this account may not make links on Windows

    found = report.measure_here()

    sizes = found["categories"]
    assert sizes["caches"] == _size(state / "cache" / "file-thumbnails") + _size(state / "runtime" / "toolchain")
    assert sizes["programs"] == _size(state / "cache" / "other")
    assert sizes["versions"] == _size(state / "runtime" / "versions")
    assert sizes["logs"] == _size(state / "logs") + _size(state / "worker.log.1")
    assert sizes["other"] == _size(state / "config.json")
    assert sizes["trash"] == 0
    assert found["files"] == 7


def test_the_page_says_what_each_kind_is_and_what_is_lost(state):
    _file(state / "logs" / "runtime.log", 9000)
    assert report.view()["measured_at"] is None and report.view()["categories"] == []

    report.measure_here()
    view = report.view()

    assert view["directory"] == str(state) and not view["old"] and view["disk"]["free"] > 0
    assert _by_id(view)["logs"]["clearable"] == _size(state / "logs" / "runtime.log")
    assert _by_id(view)["conversations"]["clearable"] == 0
    for each in CATEGORIES:
        assert each.about and each.about_zh and each.label_zh and bool(each.loses) == bool(each.loses_zh)
    kept = json.loads((state / report.KEPT_FILE).read_text(encoding="utf-8"))
    kept["measured_at"] -= report.OLD_AFTER + 1
    (state / report.KEPT_FILE).write_text(json.dumps(kept), encoding="utf-8")
    assert report.view()["old"]


def test_clearing_caches_frees_them_and_nothing_else(state):
    _file(state / "cache" / "file-thumbnails" / "a.png", 20_480)
    _file(state / "repo_index" / "a.sqlite", 8000)
    _file(state / "runtime" / "toolchain" / "node_modules" / "c", 30_000)
    kept = _file(state / "config.json", 5000)
    before = report.measure_here()["categories"]["caches"]

    done = clearing.clear("caches")

    assert done == {"category": "caches", "freed": before, "left": 0}
    assert kept.exists() and not (state / "repo_index").exists()
    assert not list((state / "runtime" / "toolchain").iterdir())
    assert _by_id(report.view())["caches"]["bytes"] == 0, "the shown size follows without another measurement"


def test_an_update_keeps_its_downloads(state):
    _file(state / "runtime" / "toolchain" / "node_modules" / "c", 30_000)
    update = state / "self-updates" / "u1"
    _file(update / "request.json", 0).write_text("{}", encoding="utf-8")
    (update / "state.json").write_text(json.dumps({"phase": "building"}), encoding="utf-8")

    assert clearing.clear("caches") == {"category": "caches", "freed": 0, "left": 1}


def test_what_is_not_cleared_here_is_refused(state):
    for name in ("conversations", "other", "no-such"):
        with pytest.raises(clearing.ClearError) as refused:
            clearing.clear(name)
        assert refused.value.code == "not_clearable"


def test_logs_are_emptied_while_somebody_writes_them(state):
    log = _file(state / "worker.log", 50_000)
    old = _file(state / "worker.log.1", 50_000)
    with open(log, "ab") as writer:
        assert clearing.clear("logs")["freed"] >= 100_000
        writer.write(b"next\n")
    assert log.read_bytes() == b"next\n" and not old.exists()


def test_the_audit_log_and_a_log_in_use_stay(state):
    audit = [_file(state / "logs" / name, 7000) for name in clearing.AUDIT_LOG]
    log = _file(state / "logs" / "local-server-ollama.log", 50_000)
    report.measure_here()
    assert _by_id(report.view())["logs"]["clearable"] == _size(log)
    with open(log, "ab") as writer:
        clearing.clear("logs")
        writer.write(b"next\n")
        writer.flush()
        assert log.read_bytes() == b"next\n", "what is written later is not lost with a deleted file"
    assert [path.stat().st_size for path in audit] == [7000, 7000]
    assert _by_id(report.view())["logs"]["clearable"] == 0


def test_a_cleared_kind_does_not_offer_what_has_to_stay(state):
    from openprogram.state.store.record.removal import FORMER

    _file(state / FORMER / "one" / "messages.json", 9000)
    note = _file(state / FORMER / "projects.json", 4096)
    video = _file(state / "computer-use" / "video" / "a.mp4", 40_960)
    _file(state / "browser-states" / "cookies", 8192)
    report.measure_here()

    assert clearing.clear("former")["freed"] >= 9000 and clearing.clear("browser")["freed"] == 40_960

    shown = _by_id(report.view())
    assert note.exists() and not video.exists()
    assert shown["former"]["bytes"] == 4096 and shown["former"]["clearable"] == 0
    assert shown["browser"]["bytes"] == 8192 and shown["browser"]["clearable"] == 0
    report.measure_here()
    assert _by_id(report.view())["former"]["clearable"] == 0, "nor after the next measurement"


def test_what_is_cleared_during_a_measurement_is_not_shown_again(state, monkeypatch):
    _file(state / "cache" / "file-thumbnails" / "a.png", 20_480)
    report.measure_here()
    walks = []

    class Host:
        def __enter__(self):
            return self

        def __exit__(self, *_error):
            return None

        def progress(self, _job):
            return None

        def call(self, _job, arguments):
            from openprogram.operations.storage.measure import measure

            found = measure(report=lambda _value: None, **arguments)
            walks.append(found["categories"]["caches"])
            if len(walks) == 1:
                clearing.clear("caches")
            return found

    monkeypatch.setattr("openprogram.operations.utility_host.service.own_process", lambda _name: Host())
    assert report._running is None
    run = report._running = report._Run()
    report._measure(run)

    assert walks == [20_480, 0] and report._running is None
    assert _by_id(report.view())["caches"]["bytes"] == 0


def test_only_older_automatic_backups_go(state):
    folder = state / "backups"
    names = ["default-20260101-000000.tar.gz", "default-with-keys-20260102-000000.tar.gz",
             "default-auto-20260103-000000.tar.gz", "default-auto-20260104-000000.tar.gz",
             "default-pre-restore-20260102-000000.tar.gz"]
    for age, name in enumerate(names):
        _file(folder / name, 9000, age=(len(names) - age if "restore" not in name else 90) * 1000)
    report.measure_here()

    assert _by_id(report.view())["backups"]["clearable"] == 18_000
    clearing.clear("backups")

    assert {path.name for path in folder.iterdir()} == {names[0], names[1], names[3]}


def test_the_trash_keeps_what_was_deleted_a_moment_ago(state):
    old = _file(state / "trash" / "s1" / "r1" / "manifest.jsonl", 9000, age=3600)
    os.utime(old.parent, (old.stat().st_mtime,) * 2)
    new = _file(state / "trash" / "s1" / "r2" / "manifest.jsonl", 9000)

    done = clearing.clear("trash")

    assert not old.exists() and new.exists() and done["left"] == 1 and done["freed"] >= 9000


def test_a_session_of_another_agent_deleted_a_moment_ago_stays_in_the_trash(state):
    from openprogram.models.usage.harnesses import manage

    folders = {}
    for id, ago in (("old", 3600), ("new", 60)):
        folders[id] = state / "trash" / "sessions" / "claude_code" / f"20261224T000000Z-{id}"
        _file(folders[id] / "files" / "a.jsonl", 9000)
        (folders[id] / manage.MANIFEST).write_text(json.dumps(
            {"agent": "claude_code", "id": id, "deleted": time.time() - ago, "items": [{"name": "a.jsonl", "from": "/a.jsonl"}]}))

    done = clearing.clear("trash")

    assert not folders["old"].exists() and folders["new"].exists() and done["left"] == 1


def test_conversations_by_size(state):
    store = default_db()
    for id, size in (("small", 100), ("large", 600_000), ("middle", 200_000)):
        store.create_session(id, "main", title=f"The {id} one")
        store.append_message(id, {"id": f"m-{id}", "role": "user", "content": os.urandom(size // 2).hex()})
    close_all()
    report.measure_here()

    found = report.conversations(limit=2)
    assert [row["id"] for row in found["rows"]] == ["large", "middle"] and found["total"] == 3
    assert found["rows"][0]["title"] == "The large one"
    assert [row["id"] for row in report.conversations(offset=found["next"], limit=2)["rows"]] == ["small"]

    before = _by_id(report.view())["conversations"]["bytes"]
    store.delete_session("large")
    after = report.conversations()
    assert [row["id"] for row in after["rows"]] == ["middle", "small"] and after["total"] == 2
    assert _by_id(report.view())["conversations"]["bytes"] < before


def test_logs_pictures_and_indexes_keep_within_their_limits(state, monkeypatch):
    monkeypatch.setattr(limits, "LOG_BYTES", 10_000)
    monkeypatch.setattr(limits, "THUMBNAIL_BYTES", 25_000)
    log = _file(state / "logs" / "runtime.log", 11_000)
    server = _file(state / "logs" / "local-server-ollama.log", 11_000)
    pictures = [_file(state / "cache" / "file-thumbnails" / f"{age}.png", 10_000, age=age) for age in (300, 200, 100)]
    unused = _file(state / "repo_index" / "old.sqlite", 10, age=limits.INDEX_SECONDS + 60)
    used = _file(state / "repo_index" / "new.sqlite", 10)
    # As a process that was killed leaves them: nothing has them open, and all rows are still in the journals.
    left = [state / "repo_index" / name for name in ("left.sqlite", "left-long-ago.sqlite")]
    with contextlib.closing(sqlite3.connect(state / "made.sqlite")) as made:
        made.executescript("PRAGMA journal_mode=WAL; CREATE TABLE t (v); INSERT INTO t VALUES (1)")
        for path in left:
            for suffix in ("", "-wal"):
                Path(f"{path}{suffix}").write_bytes((state / f"made.sqlite{suffix}").read_bytes())
                if path == left[1]:
                    os.utime(f"{path}{suffix}", (time.time() - limits.INDEX_SECONDS - 60,) * 2)

    limits.apply()

    assert log.stat().st_size == 0 and log.with_name("runtime.log.1").stat().st_size == 11_000
    assert server.stat().st_size == 0
    assert [path.exists() for path in pictures] == [False, True, True]
    assert not unused.exists() and used.exists()
    assert sorted(path.name for path in used.parent.iterdir()) == ["left.sqlite", "new.sqlite"]
    with contextlib.closing(sqlite3.connect(left[0])) as index:
        assert index.execute("SELECT v FROM t").fetchall() == [(1,)]


def test_older_copies_made_before_an_update_go_once_the_new_version_ran_for_two_days(state):
    day = 86_400
    restored = time.strftime("before-restore-%Y%m%dT%H%M%SZ", time.gmtime(time.time() - 5 * day))
    copies = [state / "backups" / name for name in ("pre-switch-su_1", restored, "pre-switch-su_2")]
    for path, age in zip(reversed(copies), (1, 5, 9)):      # The folder of the oldest one changed last, as after a look into it.
        _file(path / "usage.db", 9000, age=age * day)
    report.measure_here()
    assert [(row["name"], row["bytes"]) for row in report.view()["update_copies"]] == [
        (path.name, _size(path)) for path in reversed(copies)]
    assert _by_id(report.view())["backups"]["clearable"] == 2 * _size(copies[0])

    limits.apply()
    assert all(path.exists() for path in copies), "the new version runs since yesterday"

    os.utime(copies[2] / "usage.db", (time.time() - 3 * day,) * 2)
    phase = state / "self-updates" / "su_2" / "state.json"
    phase.parent.mkdir(parents=True)
    phase.write_text('{"phase": "rolled_back"}', encoding="utf-8")
    limits.apply()
    assert all(path.exists() for path in copies), "it did not run well"

    phase.write_text('{"phase": "succeeded"}', encoding="utf-8")
    limits.apply()
    assert [path.name for path in (state / "backups").iterdir()] == ["pre-switch-su_2"]


def test_the_level_of_the_disk(state, monkeypatch):
    def left(free: int) -> str:
        monkeypatch.setattr(free_space, "space_of", lambda _path: disk_space.Space(free, 10 ** 12))
        return free_space.free_space()["level"]

    assert left(3 * 1024 ** 3) == "ok"
    assert left(1024 ** 3) == "low"
    assert left(disk_space.NO_ROOM_BELOW - 1) == "full"
    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda _key: 0)
    assert left(1024 ** 3) == "ok"


def test_sizes_are_shown_when_a_full_disk_refuses_to_keep_them(state, monkeypatch):
    def full(*_args, **_options):
        raise OSError(28, "No space left on device")

    _file(state / "config.json", 5000)
    monkeypatch.setattr(report, "write_json_atomic", full)
    report.measure_here()
    assert _by_id(report.view())["other"]["bytes"] >= 5000


def test_paths_belong_to_the_longest_name():
    assert category_of("cache/office/a") == "features"
    assert category_of("cache/x") == "programs"
    assert category_of("runtime/trash/x") == "caches"
    assert category_of("worker.log.2") == "logs"
    assert category_of("memory/core.md") == "other"
    assert set(clearing._CLEAR) == {each.id for each in CATEGORIES if each.loses} and len(BY_ID) == len(CATEGORIES)
