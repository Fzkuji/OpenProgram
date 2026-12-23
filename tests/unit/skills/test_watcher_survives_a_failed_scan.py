"""The skills watcher wakes on file events and keeps watching after one reading of the folders fails."""
import os
import time

from openprogram.extensions.skills import watcher
from openprogram.host._platform.filesystem import deep_directory


def test_a_failed_reading_is_retried_soon(monkeypatch):
    readings = iter([({"a": 1.0}, {}, {}, []), RuntimeError("folder vanished"), ({"a": 2.0}, {}, {}, [])])

    def reading():
        value = next(readings)
        if isinstance(value, Exception):
            raise value
        return value

    waits = []
    ticks = iter([False, False, True])
    emitted = []
    monkeypatch.setattr(watcher, "_walk", reading)
    monkeypatch.setattr(watcher, "_same", lambda seen: False)
    monkeypatch.setattr(watcher, "_watch_roots", lambda watched: watched)
    monkeypatch.setattr(watcher, "_wait", lambda due: waits.append(due) or next(ticks))
    monkeypatch.setattr(watcher, "_emit", lambda: emitted.append(True))
    watcher._run()
    assert emitted == [True]
    assert waits[0] is None, "nothing to look at until something changes"
    assert waits[1] is not None, "the failed reading is taken again without waiting for a change"


def test_every_root_is_watched_and_a_plugin_root_wakes_the_watcher(tmp_path, monkeypatch):
    from openprogram.host._platform import changes
    from openprogram.state.paths import get_state_dir

    # A folder of the user's own stays free to be renamed; the state folder is OpenProgram's.
    roots = [("user", get_state_dir() / "skills")]
    registered = []
    monkeypatch.setattr(watcher, "_source_dirs", lambda: roots)
    monkeypatch.setattr(changes, "watch", lambda path, topic, **kw: registered.append((path, topic, kw)))
    monkeypatch.setattr(changes, "unwatch", lambda path, topic: registered.append(("-", path, topic)))
    watched = watcher._watch_roots(set())
    assert registered == [(str(get_state_dir() / "skills"), watcher.TOPIC, {"recursive": True, "movable": False})]
    roots.append(("plugin:x", tmp_path / "plugin"))
    watcher._watch_roots(watched)
    assert registered[-1] == (str(tmp_path / "plugin"), watcher.TOPIC, {"recursive": True, "movable": True})
    with changes.listen(watcher.TOPIC) as listener:
        from openprogram.extensions.skills import loader
        monkeypatch.setattr(loader, "_PLUGIN_SKILL_DIRS", {})
        loader.register_plugin_skills("x", tmp_path / "plugin")
        assert listener.wait(0) == {watcher.TOPIC}


def _age(folder, seconds=60):
    """Set the change time of ``folder`` and all below it to a while ago."""
    then = time.time() - seconds
    for current, _folders, files in os.walk(folder):
        for path in [current, *(os.path.join(current, name) for name in files)]:
            os.utime(path, (then, then))


def test_a_folder_added_in_the_same_clock_step_as_the_walk_is_found(tmp_path, monkeypatch):
    from openprogram.extensions.skills import loader

    def write(name):
        (tmp_path / name).mkdir()
        (tmp_path / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")

    monkeypatch.setattr(watcher, "_source_dirs", lambda: [("user", tmp_path)])
    write("one")
    os.utime(tmp_path)
    step = os.stat(tmp_path)
    seen = watcher._scan()
    assert [s.name for s in loader.load_skills([tmp_path])] == ["one"]
    write("two")
    os.utime(tmp_path, ns=(step.st_atime_ns, step.st_mtime_ns))  # the clock has not moved on
    assert not watcher._same(seen)
    assert [s.name for s in loader.load_skills([tmp_path])] == ["one", "two"]


def test_folders_are_walked_again_only_after_a_change(tmp_path, monkeypatch):
    skill = tmp_path / "one" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text("---\nname: one\n---\n", encoding="utf-8")
    later = tmp_path / "later"
    monkeypatch.setattr(watcher, "_source_dirs", lambda: [("user", tmp_path), ("project", later)])
    _age(tmp_path)
    seen = watcher._scan()
    assert list(seen[0]) == [str(deep_directory(skill.parent) / "SKILL.md")]
    assert watcher._same(seen)
    (tmp_path / "two").mkdir()
    assert not watcher._same(seen)
    _age(tmp_path)
    seen = watcher._scan()
    assert watcher._same(seen)
    later.mkdir()
    assert not watcher._same(seen)
