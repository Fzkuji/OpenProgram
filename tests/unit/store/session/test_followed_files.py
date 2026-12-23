"""Files other apps write are read as they grow, however many of them there are."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from openprogram.state.store.session.external_import import antigravity, claude_live, codex_live, followed_files


def _claude_lines(index):
    return [{"type": "user", "uuid": f"u{index}", "parentUuid": f"a{index - 1}" if index else None,
             "timestamp": f"2026-10-01T10:00:{index * 2:02d}Z", "message": {"role": "user", "content": f"question {index}"}},
            {"type": "assistant", "uuid": f"a{index}", "parentUuid": f"u{index}",
             "timestamp": f"2026-10-01T10:00:{index * 2 + 1:02d}Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}], "stop_reason": "tool_use"}}]


def _codex_lines(index):
    return [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": f"t{index}", "started_at": 100}}]


def _append(path: Path, records) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(record) + "\n" for record in records))


@pytest.mark.parametrize("app", ["claude", "codex"])
def test_twenty_sessions_being_answered_are_each_read_only_as_they_grow(app, tmp_path, monkeypatch) -> None:
    module, lines = (claude_live, _claude_lines) if app == "claude" else (codex_live, _codex_lines)
    live = claude_live.LiveTranscripts() if app == "claude" else codex_live.LiveRollouts()
    read, reads = module.read_new, []

    def counted(path, mark):
        found = read(path, mark)
        if found is not None:
            reads.append((path, mark is None or found.restarted))
        return found

    monkeypatch.setattr(module, "read_new", counted)
    paths = [tmp_path / f"s{n}.jsonl" for n in range(20)]
    for path in paths:
        _append(path, lines(0))

    def look():
        reads.clear()
        doing = [live.activity(path, {}) if app == "claude" else live.activity(path) for path in paths]
        assert {activity.state for activity in doing} == {"thinking"}
        return list(reads)

    assert look() == [(str(path), True) for path in paths]
    assert look() == []
    _append(paths[3], lines(1))
    assert look() == [(str(paths[3]), False)]


def test_a_file_nobody_looks_at_is_let_go(monkeypatch) -> None:
    now = [0.0]
    monkeypatch.setattr(followed_files.time, "monotonic", lambda: now[0])
    files = followed_files.FollowedFiles()
    for path in ("quiet", "looked at"):
        files.keep(path, path)
    now[0] = followed_files.KEPT_SECONDS - 1
    files.keep("looked at", files.take("looked at"))
    assert len(files) == 2
    now[0] += 2
    files.keep("new", "new")
    assert (files.take("quiet"), files.take("looked at")) == (None, "looked at")


def test_there_is_a_limit_all_the_same(monkeypatch) -> None:
    monkeypatch.setattr(followed_files, "LIMIT", 3)
    files = followed_files.FollowedFiles()
    for n in range(5):
        files.keep(str(n), n)
    assert [files.take(str(n)) for n in range(5)] == [None, None, 2, 3, 4]


def _step(index, source, kind, **fields):
    return {"step_index": index, "source": source, "type": kind, "status": "DONE",
            "created_at": f"2026-10-01T10:00:{index % 60:02d}Z", **fields}


def _size(value) -> int:
    if isinstance(value, dict):
        return sys.getsizeof(value) + sum(_size(k) + _size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sys.getsizeof(value) + sum(map(_size, value))
    return sys.getsizeof(value)


def test_finished_subagents_leave_little_in_memory(tmp_path, monkeypatch) -> None:
    live = antigravity.LiveTranscripts()
    paths = [tmp_path / f"sub{n}.jsonl" for n in range(100)]
    output = "word " * 10_000
    for path in paths:
        _append(path, [_step(0, "USER_EXPLICIT", "USER_INPUT", content="go on"),
                       _step(1, "MODEL", "PLANNER_RESPONSE", tool_calls=[
                           {"name": "write_to_file", "args": {"CodeContent": output}}], thinking=output),
                       _step(2, "MODEL", "GENERIC", content=output),
                       _step(3, "MODEL", "PLANNER_RESPONSE", content=output)])
        assert live.activity(path) is None
    held = sum(_size(vars(live._tails.take(str(path)))) for path in paths[1:])
    assert held < 1_000_000  # their files hold 20 MB

    # Written on, or written again, it still says what it is doing.
    path = paths[0]
    monkeypatch.setattr(antigravity, "read_new", lambda file, mark, read=antigravity.read_new:
                        pytest.fail("read from the start") if mark is None else read(file, mark))
    _append(path, [_step(4, "MODEL", "PLANNER_RESPONSE", tool_calls=[
        {"name": "run_command", "args": {"CommandLine": '"make ' + "x" * 5000 + '"'}}])])
    assert (live.activity(path).state, live.activity(path).tool) == ("tool", "run_command")
    _append(path, [_step(5, "MODEL", "GENERIC", content=(
        "Tool is running as a background task with task id: job-1\nTask Description: build it\n" + output))])
    doing = live.activity(path)
    _append(path, [_step(6, "MODEL", "PLANNER_RESPONSE", content="I wait.")])
    waits = live.activity(path)
    assert (doing.state, waits.state) == ("thinking", "waiting")
    assert [(task["id"], task["label"]) for task in waits.tasks] == [("job-1", "build it")]

    path.unlink()
    assert live.activity(path) is None and len(live._tails) == 0
