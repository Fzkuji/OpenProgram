"""What the hub does with the operating system's notices, without them and without waiting."""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from openprogram.host._platform import file_events, file_event_sources
from openprogram.host._platform.file_events import Watched
from tests.support.file_notices import Notices, Told
from tests.support.waiting import wait_until


@pytest.fixture
def told():
    return []


@pytest.fixture
def folder(tmp_path):
    """A folder made long ago: the first look, which goes by its time, has nothing to tell of it."""
    os.utime(tmp_path, (time.time() - 3600,) * 2)
    return os.path.realpath(tmp_path)


def _notices(told, **kwargs):
    if sys.platform != "darwin":
        _tick()  # what the test made so far is older than what it registers
    return Notices(announce=lambda topic, *keys: told.append((topic, *keys)), **kwargs)


def _ran(notices):
    """The new watcher runs and what came before it was looked for."""
    notices.after(file_events.SETTLE_SECONDS + 2)


def _tick():
    """What is written from here on has a later time than all before, on file systems with coarse ones
    too, and a look from here on tells once of what is there. Windows moves both clocks on every
    1/64 s, and a look goes back by ``_CLOCK_SLACK_SECONDS``."""
    began = time.time()
    assert wait_until(lambda: time.time() > began + file_events._CLOCK_SLACK_SECONDS + 2 / 64)


def _write(*parts):
    path = os.path.join(*parts)
    with open(path, "w", encoding="utf-8") as out:
        out.write("x")
    if sys.platform != "darwin":
        _tick()
    return path


# -- What the system is asked for ---------------------------------------------

def test_registrations_close_together_ask_the_system_once(told, folder):
    notices = _notices(told)
    for index in range(160):
        os.mkdir(f"{folder}/{index}")
        notices.watch(Watched(f"{folder}/{index}", "t", recursive=bool(index % 2)))
        notices.after(0.01, step=0.01)
    _ran(notices)
    assert notices.source.made == 1
    assert [(len(flat), len(trees)) for flat, trees in notices.source.placed] == [(80, 80)]


def test_registrations_that_never_pause_are_not_put_off_for_long(told, folder):
    notices = _notices(told)
    for index in range(50):
        notices.watch(Watched(f"{folder}/{index}", "t"))
        notices.after(0.1, step=0.1)
    # 5 s of registrations, one request per ``SETTLE_LIMIT_SECONDS``.
    assert notices.source.made == 2


def test_registering_does_not_wait_for_the_system(tmp_path, monkeypatch):
    monkeypatch.setattr(file_events, "_watched", [])
    asked, answer = threading.Event(), threading.Event()

    class Slow(Told):
        def place(self, flat, trees, exact):
            asked.set()
            answer.wait(30)
            return super().place(flat, trees, exact)

    source = Slow()
    file_events.start(source)
    try:
        file_events.watch(tmp_path, "first")
        assert asked.wait(10)
        # The hub's thread is held by the system from here on.
        for index in range(100):
            file_events.watch(tmp_path / str(index), "t", recursive=True)
        file_events.unwatch(tmp_path, "first")
        assert not answer.is_set() and source.made == 0
    finally:
        answer.set()
        file_events.stop()


def test_what_nobody_watches_is_given_back_later_and_at_once(told, folder):
    notices = _notices(told)
    first, second = Watched(folder, "a"), Watched(f"{folder}/x", "b")
    notices.watch(first, second)
    _ran(notices)
    notices.hub.set([second], more=False)
    path = _write(folder, "f")
    notices.tell(path)
    notices.after(1)
    assert told == [] and notices.source.made == 1
    notices.after(file_events.SHRINK_SECONDS)
    assert notices.source.placed[-1] == ({f"{folder}/x"}, set())


def test_an_idle_hub_wakes_once_a_minute_for_a_few_files_of_its_own(told, folder):
    notices = _notices(told)
    notices.watch(Watched(folder, "t"))
    _ran(notices)
    notices.after(1)
    assert notices.hub._next() == pytest.approx(file_events.PROBE_SECONDS, abs=2.5)
    before = notices.source.asked
    notices.after(file_events.PROBE_SECONDS + 5)
    assert notices.source.asked - before == file_events.PROBES


def test_the_hub_does_not_run_on_while_it_waits_for_a_new_watcher(told, folder):
    notices = _notices(told, punctual=False)
    notices.watch(Watched(folder, "t"))
    notices.after(file_events.SETTLE_SECONDS)
    assert notices.source.made == 1
    assert notices.hub._next() == pytest.approx(file_events.LATE_SECONDS, abs=0.1)


@pytest.mark.skipif(sys.platform != "darwin", reason="FSEvents")
def test_one_stream_over_the_smallest_set_of_folders(folder, monkeypatch):
    source = file_event_sources.FSEvents()
    started = []

    def start(roots):
        source._streams[:] = [(1, roots)]
        started.append(roots - {source.probes})
        return True

    monkeypatch.setattr(source, "_start", start)
    state = f"{folder}/state"
    flat = {state, f"{state}/logs", f"{state}/scheduler"}
    trees = {f"{state}/agents", f"{state}/programs/app", f"{folder}/skills"}
    assert source.place(flat, trees, False).replaced
    assert started == [{state, f"{folder}/skills"}]
    # A conversation's folder, a program and a document inside them ask for nothing.
    more = flat | {f"{state}/sessions/s1", f"{state}/sessions/s1/agents", f"{folder}/skills/a"}
    assert not source.place(more, trees | {f"{state}/programs/other"}, False).replaced
    # Nor does what ends, until the folders are given back.
    assert not source.place(flat, {f"{folder}/skills"}, False).replaced
    assert source.place({f"{folder}/project"} | more, trees, False).replaced
    assert source.place(flat, set(), True).replaced
    assert started[1:] == [{state, f"{folder}/skills", f"{folder}/project"}, {state}]


@pytest.mark.skipif(sys.platform != "darwin", reason="FSEvents")
def test_a_file_in_the_home_folder_does_not_bring_the_notices_of_all_of_it(folder, monkeypatch):
    monkeypatch.setenv("HOME", folder)
    source = file_event_sources.FSEvents()
    started = []
    monkeypatch.setattr(source, "_start", lambda roots: started.append(roots) or True)
    placed = source.place({folder, "/"}, {f"{folder}/project"}, False)
    assert placed.refused == {folder, "/"}
    assert started == [{f"{folder}/project", source.probes}]


@pytest.mark.skipif(sys.platform != "darwin", reason="FSEvents")
def test_a_flat_watch_of_the_state_folder_or_its_logs_does_not_open_a_recursive_stream(folder, monkeypatch):
    monkeypatch.setenv("HOME", folder)
    monkeypatch.delenv("OPENPROGRAM_DATA_DIR", raising=False)
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    source = file_event_sources.FSEvents()
    started = []
    monkeypatch.setattr(source, "_start", lambda roots: started.append(roots) or True)

    state = f"{folder}/.openprogram"
    logs = f"{state}/logs"
    placed = source.place(
        {state, logs, f"{state}/processes"},
        {f"{state}/agents", f"{state}/self-updates"},
        False,
    )
    assert placed.refused == {state, logs}
    assert started == [{f"{state}/processes", f"{state}/agents", f"{state}/self-updates", source.probes}]

    # A named profile's state folder and logs are excluded the same way.
    started.clear()
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "work")
    work_state = f"{folder}/.openprogram-work"
    work_logs = f"{work_state}/logs"
    placed_profile = source.place({work_state, work_logs}, {f"{work_state}/agents"}, False)
    assert placed_profile.refused == {work_state, work_logs}
    assert started == [{f"{work_state}/agents", source.probes}]

    # An explicit OPENPROGRAM_DATA_DIR is excluded for flat watches, but allowed for recursive trees.
    started.clear()
    custom = f"{folder}/custom-state"
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", custom)
    placed_custom = source.place({custom, f"{custom}/logs"}, set(), False)
    assert placed_custom.refused == {custom, f"{custom}/logs"}
    assert placed_custom.replaced is False and started == []
    placed_tree = source.place(set(), {custom}, False)
    assert placed_tree.refused == frozenset()
    assert started == [{custom, source.probes}]


@pytest.mark.skipif(sys.platform != "darwin", reason="FSEvents")
def test_a_name_the_system_cannot_take_is_refused_and_does_not_end_the_process(folder, monkeypatch):
    source = file_event_sources.FSEvents()
    started = []
    monkeypatch.setattr(source, "_start", lambda roots: started.append(roots) or True)
    bad = f"{folder}/\udcff"
    assert source.place({bad, f"{folder}/a"}, set(), False).refused == {bad}
    assert started == [{f"{folder}/a", source.probes}]


@pytest.mark.skipif(sys.platform != "darwin", reason="FSEvents")
def test_a_stream_that_told_nothing_is_started_again_over_the_same_folders(folder, monkeypatch):
    source = file_event_sources.FSEvents()
    started = []
    source.renew()
    monkeypatch.setattr(source, "_start", lambda roots: started.append(roots) or True)
    source._streams[:] = [(1, frozenset({folder}))]
    source.renew()
    assert started == [{folder}]


def test_a_folder_put_in_the_place_of_a_watched_one_gets_a_watch_of_its_own(folder, monkeypatch):
    """inotify watches the folder and not its name; here nothing is told, as on Linux."""
    source = file_event_sources.Watchfiles()
    asked, told = [], []

    class Nothing:
        def __next__(self):
            return [(1, told.pop())] if told else []

        def close(self):
            pass

    def watcher(folders, *, recursive):
        asked.append((sorted(set(folders) - {source.probes}), recursive))
        return Nothing()

    monkeypatch.setattr(source, "_watcher", watcher)
    for name in ("flat", "tree"):
        os.makedirs(f"{folder}/{name}")
    asking = {f"{folder}/flat"}, {f"{folder}/tree"}
    try:
        assert source.place(*asking, False).replaced
        assert asked == [([f"{folder}/tree"], True), ([f"{folder}/flat"], False)]
        told.append(f"{folder}/flat/f")
        assert not source.wait(0).unsettled and not source.place(*asking, False).replaced
        for name in ("flat", "tree"):
            asked.clear()
            os.rename(f"{folder}/{name}", f"{folder}/{name}-old")
            os.mkdir(f"{folder}/{name}")
            told.append(f"{folder}/{name}")
            assert source.wait(0).unsettled and source.place(*asking, False).replaced
            assert asked == [([f"{folder}/{name}"], name == "tree")]
    finally:
        source.close()
        source.forget_probes()


def test_the_files_of_the_hub_are_its_own(folder, monkeypatch):
    monkeypatch.setattr(file_event_sources.tempfile, "gettempdir", lambda: folder)
    ended = file_event_sources._PROBES + "999999999-abc"
    os.mkdir(f"{folder}/{ended}")
    first, second = file_event_sources.Source(), file_event_sources.Source()
    first.probe(1)
    second.probe(1)
    assert first.probes != second.probes
    if os.name != "nt":
        assert os.stat(first.probes).st_mode & 0o777 == 0o700
    first.forget_probes()
    assert os.listdir(folder) == [os.path.basename(second.probes)]


# -- What is told --------------------------------------------------------------

def test_a_notice_reaches_the_topics_it_concerns(told, folder):
    tree = os.path.join(folder, "tree")
    os.makedirs(os.path.join(tree, "a", "b"))
    notices = _notices(told)
    notices.watch(Watched(folder, "named", names=frozenset({"config.json"})),
                  Watched(folder, "flat", key=lambda path: path.name),
                  Watched(tree, "tree", recursive=True, key=str),
                  Watched(tree, "pruned", recursive=True,
                          skip=lambda path: "node_modules" in path))
    _ran(notices)
    for path, expected in (("worker.log", {("flat", "worker.log")}),
                           ("config.json", {("flat", "config.json"), ("named",)}),
                           ("nested/config.json", set()),
                           ("tree/a/b/f", {("tree", os.path.join(tree, "a", "b", "f")), ("pruned",)}),
                           ("tree/node_modules/f", {("tree", os.path.join(tree, "node_modules", "f"))})):
        notices.tell(os.path.join(folder, *path.split("/")))
        notices.after(1)
        assert set(told) == expected, path
        told.clear()


def test_changes_are_gathered_and_told_as_one(told, folder):
    notices = _notices(told)
    notices.watch(Watched(folder, "t", key=lambda path: path.name))
    _ran(notices)
    for name in "abc":
        notices.tell(f"{folder}/{name}")
    assert told == []
    notices.after(file_events.GATHER_SECONDS)
    assert told == [("t", "a", "b", "c")]


def test_a_folder_that_changes_only_its_own_metadata_tells_nothing(told, folder):
    """A store that chmods its folder on every lock must not wake its own loop."""
    notices = _notices(told)
    notices.watch(Watched(folder, "t", recursive=True))
    _ran(notices)
    os.chmod(folder, 0o755)
    notices.tell(folder)
    notices.after(1)
    assert told == []


def test_a_folder_made_moved_into_place_or_removed_is_told(told, folder):
    later = f"{folder}/a/b"
    notices = _notices(told)
    notices.watch(Watched(later, "t"), Watched(later, "named", names=frozenset({"f"})))
    _ran(notices)
    os.makedirs(later)
    notices.tell(f"{folder}/a")  # a rename of a full folder tells of that folder alone
    notices.after(1)
    assert told == [("t",)]
    told.clear()
    _write(later, "f")
    os.rename(later, f"{folder}/away")
    # Without any notice the next minute's look finds it.
    notices.after(file_events.PROBE_SECONDS)
    assert told == [("t",)]
    told.clear()
    os.rename(f"{folder}/away", later)
    notices.tell(later)
    notices.after(1)
    assert sorted(told) == [("named",), ("t",)]


# -- What is not told ------------------------------------------------------------

def test_a_change_before_the_watcher_runs_is_found(told, folder):
    tree = os.path.join(folder, "tree")
    os.mkdir(tree)
    old = _write(folder, "old"), _write(folder, "tree", "old")
    _tick()
    notices = _notices(told)
    notices.watch(Watched(folder, "flat", names=frozenset({"old", "new", "gone"})),
                  Watched(tree, "tree", recursive=True, key=str),
                  Watched(folder, "quiet", names=frozenset({"old"})))
    _write(folder, "new")
    new = _write(folder, "tree", "new")
    _ran(notices)
    assert sorted(told) == [("flat",), ("tree", tree, new)]
    assert all(map(os.path.exists, old))
    # Once, not at every look after it.
    told.clear()
    notices.after(3 * file_events.PROBE_SECONDS)
    assert told == []


def test_a_file_removed_before_the_watcher_runs_is_found(told, folder):
    path = _write(folder, "f")
    notices = _notices(told)
    notices.watch(Watched(folder, "t", names=frozenset({"f"})))
    os.unlink(path)
    _ran(notices)
    assert told == [("t",)]


def test_dropped_notices_lead_to_a_look_at_what_they_concern(told, folder):
    one, two = os.path.join(folder, "one"), os.path.join(folder, "two")
    for path in (one, two):
        os.mkdir(path)
    notices = _notices(told)
    notices.watch(Watched(one, "one", recursive=True, key=str),
                  Watched(two, "two", recursive=True, key=str))
    _ran(notices)
    _tick()
    path = _write(folder, "one", "f")
    _write(folder, "two", "f")
    notices.source.batch.dropped.append(one)
    notices.after(1)
    assert told == [("one", one, path)]


def test_late_notices_are_not_waited_for(told, folder, caplog):
    caplog.set_level("INFO")
    notices = _notices(told, punctual=False)
    notices.watch(Watched(folder, "t", names=frozenset({"f"})), Watched(f"{folder}/x", "x", recursive=True))
    notices.after(3)
    assert notices.hub.late and told == []
    for _ in range(3):
        _tick()
        _write(folder, "f")
        notices.after(file_events.LOOK_SECONDS + 0.5)
        assert told == [("t",)]
        told.clear()
    # Looking goes on, and finds nothing new.
    notices.after(60)
    assert told == []
    notices.source.punctual = True
    notices.after(file_events.LOST_SECONDS + (file_events.PUNCTUAL + 1) * file_events.LATE_PROBE_SECONDS)
    assert not notices.hub.late
    assert [entry.look_at for entry in notices.hub.entries] == [float("inf")] * 2
    assert sum("late" in record.message for record in caplog.records) == 1


def test_notices_that_become_late_are_noticed_and_what_they_missed_is_found(told, folder):
    notices = _notices(told)
    notices.watch(Watched(folder, "t", names=frozenset({"f"})))
    _ran(notices)
    notices.source.punctual = False
    _tick()
    _write(folder, "f")  # its notice never comes
    notices.after(file_events.PROBE_SECONDS + file_events.LATE_SECONDS + 1)
    assert told == [("t",)]


def test_a_system_that_loses_some_notices_is_not_trusted(told, folder):
    notices = _notices(told)
    asked = notices.source.probe

    def loses_every_third(number):
        notices.source.punctual = number % 3 != 0
        asked(number)

    notices.source.probe = loses_every_third
    notices.watch(Watched(folder, "t"))
    notices.after(4)
    assert notices.hub.late
    notices.after(600)
    assert notices.hub.late


def test_one_lost_notice_is_found_while_the_others_are_on_time(told, folder):
    notices = _notices(told)
    notices.watch(Watched(folder, "t", key=lambda path: path.name))
    _ran(notices)
    _tick()
    notices.tell(_write(folder, "noticed"))
    notices.after(1)
    assert told == [("t", "noticed")]
    _tick()
    _write(folder, "lost")
    notices.after(file_events.PROBE_SECONDS + 1)
    # What was told is not told again; the folder's own time moved with it.
    assert [set(each[1:]) - {os.path.basename(folder)} for each in told] == [{"noticed"}, {"lost"}]
    notices.after(3 * file_events.PROBE_SECONDS)
    assert len(told) == 2 and not notices.hub.late


def test_a_lost_notice_is_found_although_another_file_was_told_after_it(told, folder):
    """Who is told of one file by its key reads that file alone."""
    notices = _notices(told)
    notices.watch(Watched(folder, "keyed", key=lambda path: path.name), Watched(folder, "whole"))
    _ran(notices)
    _tick()
    _write(folder, "lost")
    _tick()
    notices.tell(_write(folder, "noticed"))
    notices.after(1)
    assert sorted(told) == [("keyed", "noticed"), ("whole",)]
    told.clear()
    notices.after(file_events.PROBE_SECONDS + 1)
    assert [(topic, set(keys) - {os.path.basename(folder)}) for topic, *keys in told] == [("keyed", {"lost"})]
    notices.after(3 * file_events.PROBE_SECONDS)
    assert len(told) == 1


def test_a_change_before_a_registration_was_placed_outlives_notices_that_become_late(told, folder):
    os.mkdir(f"{folder}/new")
    notices = _notices(told)
    notices.watch(Watched(folder, "old", names=frozenset({"f"})))
    _ran(notices)
    notices.after(notices.hub._probe_at - notices.clock.now - 0.1)
    notices.watch(Watched(f"{folder}/new", "new", names=frozenset({"f"})))
    _tick()
    _write(folder, "new", "f")
    _tick()
    # The watcher so far tells of a probe later than the change; the new one tells of nothing in time.
    before = notices.source.asked
    notices.after(0.15, step=0.05)
    assert notices.source.asked > before and notices.source.made == 1
    notices.source.punctual = False
    notices.after(5)
    assert notices.source.made == 2 and notices.hub.late and told == [("new",)]


def test_a_watcher_that_tells_nothing_at_all_is_replaced_every_ten_minutes(told, folder):
    notices = _notices(told, punctual=False)
    notices.watch(Watched(folder, "t"))
    renewed = []
    notices.source.renew = lambda: renewed.append(notices.clock.now)
    notices.after(3600, step=2)
    assert 5 <= len(renewed) <= 6
    # One that tells of other files is slow, not dead.
    renewed.clear()
    for _ in range(300):
        notices.tell("/elsewhere/f")
        notices.after(10, step=2)
    assert renewed == []


def test_a_system_that_refused_everything_is_asked_again_once_a_minute(told, folder):
    notices = _notices(told)
    notices.source.refuses = {folder}
    notices.watch(Watched(folder, "t"))
    notices.after(5)
    before = notices.source.made
    notices.source.refuses = set()
    notices.after(file_events.SHRINK_SECONDS)
    assert notices.source.made == before + 1
    assert [entry.refused for entry in notices.hub.entries] == [False]
    notices.after(5 * file_events.SHRINK_SECONDS)
    assert notices.source.made == before + 1


def test_looking_for_lost_notices_costs_a_thousandth_of_a_processor(told, folder, monkeypatch):
    notices = _notices(told)
    entry = Watched(folder, "t", recursive=True)
    notices.watch(entry)
    _ran(notices)
    spent = iter(range(10_000))
    monkeypatch.setattr(file_events.time, "thread_time", lambda: float(next(spent)))  # 1 s a look
    looks = []
    monkeypatch.setattr(entry, "look", lambda *asked: looks.append(asked))
    notices.after(4000)
    assert len(looks) == 4
    assert told == [], "a tree too large to go through is no change while notices arrive"


def test_a_folder_the_system_tells_nothing_of_is_looked_at(told, folder):
    network = os.path.join(folder, "network")
    os.mkdir(network)
    notices = _notices(told)
    notices.source.refuses = {network}
    notices.watch(Watched(network, "t", recursive=True, key=str), Watched(folder, "other"))
    _ran(notices)
    _tick()
    path = _write(folder, "network", "f")
    notices.after(file_events.LOOK_SECONDS + 0.5)
    assert told == [("t", network, path)] and not notices.hub.late


def test_a_tree_is_looked_at_as_seldom_as_it_costs(told, folder, monkeypatch):
    os.mkdir(f"{folder}/big")
    notices = _notices(told, punctual=False)
    looks = []
    monkeypatch.setattr(file_events.time, "thread_time", lambda: len(looks) * 0.1)  # 0.1 s each
    monkeypatch.setattr(Watched, "look", lambda entry, since, below=None: looks.append(1) or [])
    notices.watch(Watched(f"{folder}/big", "t", recursive=True))
    notices.after(63)
    assert 10 <= len(looks) <= 13  # every 5 s: 2 % of one processor


def test_many_trees_together_are_looked_at_for_two_hundredths_of_a_processor(told, folder, monkeypatch):
    notices = _notices(told, punctual=False)
    looks = []
    monkeypatch.setattr(file_events.time, "thread_time", lambda: len(looks) * 0.1)  # 0.1 s each
    monkeypatch.setattr(Watched, "look", lambda entry, since, below=None: looks.append(entry.topic) or [])
    notices.watch(*(Watched(f"{folder}/{index}", str(index), recursive=True) for index in range(20)))
    notices.after(120)
    looks.clear()
    notices.after(1000)
    assert 160 <= len(looks) <= 220
    assert {looks.count(str(index)) for index in range(20)} <= set(range(8, 12))


def test_a_tree_too_large_to_go_through_counts_as_changed_once_a_minute(told, folder, monkeypatch):
    monkeypatch.setattr(file_events, "LOOK_FILES", 10)
    for index in range(11):
        _write(folder, str(index))
    notices = _notices(told, punctual=False)
    notices.watch(Watched(folder, "t", recursive=True, key=str))
    notices.after(150)
    assert told == [("t",)] * 3


def test_a_write_ahead_log_that_comes_and_goes_is_not_a_change(told, folder):
    database, log = _write(folder, "r.db"), f"{folder}/r.db-wal"
    notices = _notices(told)
    notices.watch(Watched(folder, "t", names=frozenset({"r.db", "r.db-wal"}), contents=(database, log)))
    _ran(notices)
    open(log, "wb").close()
    notices.tell(log)
    os.unlink(log)
    notices.tell(log)
    notices.after(1)
    assert told == []
    _write(folder, "r.db-wal")
    notices.tell(log)
    notices.after(1)
    assert told == [("t",)]


# -- Folders that are looked at so that they can be renamed ----------------------

@pytest.fixture
def movable(told, folder, monkeypatch):
    """``movable(name, **kwargs)`` registers a folder as on Windows."""
    monkeypatch.setattr(file_events, "_WATCH_HOLDS_FOLDERS", True)
    monkeypatch.setattr(file_events, "_watched", [])
    notices = _notices(told)

    def register(path, **kwargs):
        notices.watch(file_events.watch(path, "t", key=str, movable=True, **kwargs))
        _ran(notices)
        told.clear()
        return notices

    return register


def _looked(notices, told):
    told.clear()
    notices.after(file_events.LOOK_SECONDS + 0.5)
    return {key for _topic, *keys in told for key in keys}


def test_the_system_is_not_asked_for_a_movable_folder(told, folder, movable):
    os.mkdir(f"{folder}/project")
    notices = movable(f"{folder}/project", recursive=True)
    notices.watch(Watched(folder, "own"))
    notices.after(5)
    assert [placed for placed in notices.source.placed if placed != (set(), set())] == [({folder}, set())]
    assert not notices.hub.late


def test_a_movable_folder_that_holds_all_there_is_asks_nothing_every_minute(told, folder, movable):
    notices = movable(folder)
    before = notices.source.made
    notices.after(5 * file_events.SHRINK_SECONDS)
    assert notices.source.made == before


def test_a_look_at_a_movable_tree_names_exactly_what_changed(told, folder, movable):
    for name in ("src", "node_modules"):
        os.mkdir(os.path.join(folder, name))
    source, moved = _write(folder, "src", "a.py"), os.path.join(folder, "b.py")
    notices = movable(folder, recursive=True)
    new = _write(folder, "src", "new.py")
    _write(folder, "node_modules", "x.js")
    assert _looked(notices, told) == {new}
    os.rename(source, moved)
    assert _looked(notices, told) == {source, moved}
    os.unlink(moved)
    assert _looked(notices, told) == {moved}
    assert _looked(notices, told) == set()


def test_a_copy_that_keeps_an_old_time_is_a_change(told, folder, movable):
    path = _write(folder, "f")
    os.utime(path, (1000, 1000))
    notices = movable(folder, names={"f"})
    with open(path, "w", encoding="utf-8") as out:
        out.write("restored")
    os.utime(path, (900, 900))
    assert _looked(notices, told) == {path}


def test_a_movable_folder_that_goes_and_comes_back_tells_that_and_not_its_files(told, folder, movable):
    inside, away = os.path.join(folder, "above", "project"), os.path.join(folder, "away")
    os.makedirs(inside)
    _write(inside, "f")
    notices = movable(inside, recursive=True)
    os.rename(os.path.dirname(inside), away)
    notices.after(file_events.LOOK_SECONDS + 0.5)
    assert told == [("t",)]
    told.clear()
    notices.after(20)
    assert told == []
    os.rename(away, os.path.dirname(inside))
    notices.after(file_events.LOOK_SECONDS + 0.5)
    assert told == [("t",)]


def test_a_change_beside_a_folder_that_cannot_be_listed_is_found(told, folder, movable, monkeypatch):
    os.mkdir(os.path.join(folder, "locked"))
    listed = os.scandir

    def scandir(path):
        if os.path.basename(path) == "locked":
            raise PermissionError(path)
        return listed(path)

    monkeypatch.setattr(file_events.os, "scandir", scandir)
    notices = movable(folder, recursive=True)
    assert _looked(notices, told) == set()
    path = _write(folder, "main.py")
    assert _looked(notices, told) == {path}


def test_a_change_is_found_below_a_path_of_any_length(told, folder, movable):
    from openprogram.host._platform.filesystem import deep_directory, remove_tree

    deep = os.path.join(folder, *["d" * 60] * 5)
    deep_directory(deep).mkdir(parents=True)
    notices = movable(folder, recursive=True)
    (deep_directory(deep) / "main.py").write_text("x = 1\n", encoding="utf-8")
    assert _looked(notices, told) == {os.path.join(deep, "main.py")}
    remove_tree(os.path.join(folder, "d" * 60))


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_a_look_does_not_enter_a_junction(told, folder, movable):
    import _winapi

    for name in ("project", "elsewhere"):
        os.mkdir(os.path.join(folder, name))
    _winapi.CreateJunction(folder, os.path.join(folder, "project", "loop"))
    notices = movable(os.path.join(folder, "project"), recursive=True)
    _write(folder, "elsewhere", "f")
    assert _looked(notices, told) == set()
    os.rmdir(os.path.join(folder, "project", "loop"))


# -- The registry -------------------------------------------------------------------

@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(file_events, "_watched", [])
    return file_events._watched


def test_the_same_registration_twice_is_one(registry, tmp_path):
    first = file_events.watch(tmp_path, "t", names={"a"})
    assert file_events.watch(tmp_path, "t", names={"a"}) is first
    other = file_events.watch(tmp_path, "t", names={"b"})
    first.close()
    assert registry == [first, other], "the second caller still watches"
    first.close()
    assert registry == [other]
    file_events.unwatch(tmp_path, "t")
    assert registry == []


def test_a_forked_child_has_no_hub_and_can_register(registry, tmp_path):
    hub = file_events.start(Told())
    try:
        file_events._forked()  # what the child runs first
        assert not file_events.running()
        file_events.watch(tmp_path, "t")  # nothing of the parent's hub is touched
        assert hub.entries == ()
    finally:
        hub.stop()
        assert hub.ended.wait(10)


def test_a_hub_that_failed_says_so(registry, monkeypatch):
    failed = threading.Event()
    monkeypatch.setattr(file_events, "_failed", failed.set)

    class Broken(Told):
        def wait(self, timeout):
            raise OSError("gone")

    file_events.start(Broken())
    assert failed.wait(10) and not file_events.running()
    file_events.stop()


def test_cold_start_probe_grace_and_origin_label(told, folder, caplog):
    import logging

    notices = Notices(
        announce=lambda topic, *keys: told.append((topic, *keys)),
        punctual=False,
    )
    notices.hub = file_events.Hub(
        notices.source,
        lambda topic, *keys: told.append((topic, *keys)),
        notices.clock,
        label="follow",
        initial_late_seconds=file_events.COLD_START_LATE_SECONDS,
    )
    notices.watch(Watched(folder, "t"))
    notices.after(file_events.SETTLE_SECONDS)
    # Cold start gets the extended grace window, not the steady-state 1.5 s cutoff.
    assert notices.hub._next() == pytest.approx(file_events.COLD_START_LATE_SECONDS, abs=0.1)
    notices.after(file_events.LATE_SECONDS + 1.0)
    assert not notices.hub.late

    # Once the cold-start grace elapses without a probe, late is logged with the role label.
    with caplog.at_level(logging.INFO, logger="openprogram.host._platform.file_events"):
        notices.after(file_events.COLD_START_LATE_SECONDS)
    assert notices.hub.late
    assert any(
        "file events arrive more than 1.5 s late" in rec.message and "(follow, pid=" in rec.message
        for rec in caplog.records
    )
