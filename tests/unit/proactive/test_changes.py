"""A change wakes whoever waits on it; nothing looks on a timer."""
from openprogram.host._platform import changes


def test_a_signal_wakes_the_listener_with_its_keys():
    with changes.listen("jobs", "other") as listener:
        changes.signal("jobs", "a", "b")
        changes.signal("unrelated")
        assert listener.wait(0) == {"jobs:a", "jobs:b"}
        assert listener.wait(0) == set()
        changes.signal("other")
        assert listener.wait(0) == {"other"}


def test_a_closed_listener_is_not_told():
    listener = changes.listen("jobs")
    listener.close()
    changes.signal("jobs")
    assert listener.wait(0) == set()


def test_a_subscriber_is_called_on_the_signalling_thread_and_can_leave():
    seen = []
    unsubscribe = changes.subscribe("tables", seen.append)
    changes.signal("tables", "job_admissions")
    unsubscribe()
    changes.signal("tables", "executions")
    assert seen == [("job_admissions",)]


def test_a_failing_subscriber_does_not_break_the_writer():
    unsubscribe = changes.subscribe("tables", lambda keys: 1 / 0)
    try:
        changes.signal("tables")  # does not raise
    finally:
        unsubscribe()


def test_waiting_falls_back_to_its_poll_without_file_events(monkeypatch):
    waited = []
    listener = changes.listen("files")
    monkeypatch.setattr(listener, "wait", lambda timeout: waited.append(timeout) or set())
    monkeypatch.setattr(changes, "file_events_available", lambda: False)
    changes.wait_for(listener, resync=300, poll=2)
    monkeypatch.setattr(changes, "file_events_available", lambda: True)
    changes.wait_for(listener, resync=300, poll=2)
    listener.close()
    assert waited == [2, 300]


def test_a_due_time_shortens_the_wait(monkeypatch):
    waited = []
    listener = changes.listen("due")
    monkeypatch.setattr(listener, "wait", lambda timeout: waited.append(timeout) or set())
    monkeypatch.setattr(changes.time, "time", lambda: 1000.0)
    changes.wait_for(listener, resync=300, due=1030.0)
    changes.wait_for(listener, resync=300, due=900.0)
    listener.close()
    assert waited == [30.0, 0.0]


def test_published_topics_reach_windows_as_one_frame_per_topic(monkeypatch):
    frames, scheduled = [], []
    changes.publish("conversation.test")
    changes.set_publisher(lambda delay, callback: scheduled.append(callback), frames.append)
    try:
        changes.signal("conversation.test", "s1")
        changes.signal("conversation.test", "s2")
        changes.signal("unpublished.test")
        assert len(scheduled) == 1
        scheduled[0]()
        assert frames == [{"type": "changed", "topic": "conversation.test", "keys": ["s1", "s2"]}]
        changes.signal("conversation.test")
        scheduled[1]()
        assert frames[-1] == {"type": "changed", "topic": "conversation.test", "keys": None}
    finally:
        changes.set_publisher(None)



def test_a_window_is_told_what_was_sent_since_it_loaded(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(changes.time, "monotonic", lambda: clock[0])
    scheduled = []
    changes.publish("conversation.since", "settings.since")
    changes.set_publisher(lambda delay, callback: scheduled.append(callback), lambda frame: None)
    try:
        clock[0] = 1100.0
        changes.signal("conversation.since", "s1")
        scheduled.pop()()
        clock[0] = 1105.0
        changes.signal("conversation.since", "s2")
        changes.signal("settings.since")
        scheduled.pop()()
        clock[0] = 1110.0
        # A page loaded 8 s ago missed the second frame of each topic only.
        assert changes.changed_since(8) == [{"topic": "conversation.since", "keys": ["s2"]},
                                            {"topic": "settings.since", "keys": None}]
        assert changes.changed_since(20) == [{"topic": "conversation.since", "keys": ["s1", "s2"]},
                                             {"topic": "settings.since", "keys": None}]
        assert changes.changed_since(1) == []
        # Older than the publisher: this Worker cannot tell.
        assert changes.changed_since(200) is None
        # Frames past the kept window are dropped, and with them what they told.
        clock[0] = 1100.0 + changes._RECENT_SECONDS + 1
        changes.signal("settings.since")
        scheduled.pop()()
        assert changes.changed_since(changes._RECENT_SECONDS + 1) is None
        assert changes.changed_since(2) == [{"topic": "settings.since", "keys": None}]
    finally:
        changes.set_publisher(None)
    assert changes.changed_since(1) is None

def test_without_a_publisher_nothing_is_queued(monkeypatch):
    frames = []
    changes.publish("conversation.quiet")
    changes.signal("conversation.quiet", "s1")
    assert frames == []
    assert "conversation.quiet" not in changes._publish_pending


def test_a_watched_folder_changing_only_its_own_metadata_wakes_no_one(tmp_path):
    """A store that chmods its folder on every lock must not wake its own loop."""
    folder = tmp_path / "store"
    folder.mkdir()
    changes.watch(folder, "store.files", recursive=True)
    for entry in changes._watched:  # anchored as the watcher threads would, which unit tests do not start
        entry.anchor = changes._anchor(entry.path)
    try:
        with changes.listen("store.files") as listener:
            changes._dispatch([changes._real(folder)])
            assert listener.wait(0) == set()
            changes._dispatch([changes._real(folder) / "record.json"])
            assert listener.wait(0) == {"store.files"}
    finally:
        changes.unwatch(folder, "store.files")


def test_watch_filter_rejects_unrelated_siblings_like_worker_log(tmp_path):
    """Unrelated files in a watched dir (e.g. worker.log) must be dropped before watchfiles logs or yields."""
    state_dir = tmp_path / "state"
    skills_dir = tmp_path / "skills"
    state_dir.mkdir()
    skills_dir.mkdir()
    changes.watch(state_dir, "cfg", names={"config.json"})
    changes.watch(skills_dir, "skills", recursive=True)
    try:
        with changes._lock:
            entries = tuple(changes._watched)
            for entry in entries:
                entry.anchor = changes._anchor(entry.path)
        filt = changes._make_watch_filter(entries)
        assert filt(object(), str(changes._real(state_dir) / "worker.log")) is False
        assert filt(object(), str(changes._real(state_dir) / "config.json")) is True
        assert filt(object(), str(changes._real(state_dir) / "nested" / "config.json")) is False
        assert filt(object(), str(changes._real(skills_dir) / "a" / "SKILL.md")) is True
    finally:
        changes.unwatch(state_dir, "cfg")
        changes.unwatch(skills_dir, "skills")


