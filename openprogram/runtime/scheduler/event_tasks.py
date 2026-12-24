"""Tasks that start when something happens: their checks, waiting events and limits.

A Scheduler task of type ``event`` names what it waits for (``event``,
signed with the rest of its execution spec); :mod:`.event_sources` knows how
each kind is looked at. This module decides what comes of a look:

* The first look is the baseline: what is there already starts nothing.
  Pausing and resuming a task, or changing where it looks, begins again.
* Everything a look finds waits in a file, and one run takes up to
  :data:`MOST_IN_RUN` waiting events. While the previous run goes on, or the
  task has started its runs of the hour, the events stay there; past
  :data:`MOST_WAITING` the oldest are left out, and listed.
* After sleep or a stop of the Worker the next tick looks at once. What came
  meanwhile is found by the comparison with the last look; what is older than
  :data:`OLD_S` is listed and starts nothing.
* Tasks must not start themselves or each other. A file that a run of any task
  saved in the watched folder is listed with that task's name and starts
  nothing (``task_files``); the event's ``task_files`` lets in those of tasks
  that nothing starts but the clock or a webhook. Where nothing tells whose an
  event is (a command wrote the file outside the project, the run commented
  with the owner's account), runs that each bring about the next event are
  held further and further apart (:func:`_chain_pause`), also when they are
  runs of two tasks in turn.
* Three failed looks in a row are told to the user (``task_runs``), and from
  then on the looks are further apart, up to an hour.

``<schedule dir>/events/`` holds for each task ``<id>.json`` (the last look
and the list of what happened), ``<id>.seen.json`` (what the next look is
compared with) and, only while there are any, ``<id>.waiting.json``.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
import re
import time
from typing import Any, Iterator
import uuid

from openprogram.host._platform import changes, locking
from openprogram.host._platform.filesystem import write_json_atomic
from openprogram.runtime.scheduler import event_sources as sources
from openprogram.runtime.scheduler import store
from openprogram.runtime.scheduler.cron_expression import _latest_match, _next_match, match

_LOG = logging.getLogger(__name__)

MOST_WAITING = 50
MOST_IN_RUN = 20
RUN_TEXT = 24_000
KEEP = 60
#: Rows one look adds for what did not fit the filter.
_MOST_PASSED = 10
OLD_S = 7 * 86400.0
_HOUR = 3600.0
#: Runs that may each bring about the next one before they are held apart, by this much at first.
_CHAIN = 3
_CHAIN_PAUSE_S = 300.0
#: Turns of a waking reminder that are remembered, to know the files they save.
_WAKES = 5
#: A run that was refused (its folder is gone, a spending limit) is tried again after this long.
_REFUSED_S = 600.0

#: What a row of a task's list says happened.
BASELINE, STARTED, PASSED, HELD, DROPPED, REFUSED, FAILED, GAP = (
    "baseline", "started", "passed", "held", "dropped", "refused", "failed", "gap")


def _path(task_id: str, name: str = "") -> str:
    directory = os.path.join(os.path.dirname(store._resolve_path()) or ".", "events")
    return os.path.join(directory, f"{task_id}{name}.json")


def _read(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: str, data: dict[str, Any]) -> None:
    write_json_atomic(path, data, indent=None, ensure_ascii=False, mode=0o600)


@contextlib.contextmanager
def _data(task_id: str) -> Iterator[None]:
    """Hold a task's files for a short change."""
    with store._store_lock(_path(task_id)):
        yield


@contextlib.contextmanager
def _looking(task_id: str) -> Iterator[bool]:
    """Whether this caller may look and start runs for the task now; one at a time, in any process."""
    path = _path(task_id) + ".look"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+b") as handle:
        try:
            locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            locking.flock(handle.fileno(), locking.LOCK_UN)


def _row(state: dict[str, Any], what: str, en: str, zh: str, *, title: str = "", now: float, count: int = 1,
         titles: list[str] | None = None) -> None:
    """Add to the list of what happened; the same thing again counts up instead."""
    rows = state.setdefault("activity", [])
    if rows and what != STARTED and not title and rows[0]["what"] == what and rows[0]["en"] == en:
        rows[0].update(at=now, count=rows[0]["count"] + count)
        return
    row = {"at": now, "what": what, "en": en, "zh": zh, "count": count}
    if title:
        row["title"] = title
    if titles:
        row["titles"] = titles
    rows.insert(0, row)
    while len(rows) > KEEP:  # what did not fit goes before the runs do
        rows.pop(next((at for at in range(len(rows) - 1, 0, -1) if rows[at]["what"] == PASSED), len(rows) - 1))


def _event(entry: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    """(the verified spec, its event, why there is none)."""
    spec, error = store._verify_execution_spec(entry.get("execution"))
    if error or spec is None:
        return None, None, error or "invalid execution spec"
    if not isinstance(spec.get("event"), dict):
        return spec, None, "the task names no event"
    return spec, spec["event"], ""


def _session(spec: dict[str, Any] | None) -> str:
    """The conversation whose permission rules hold for the task's looks."""
    return str((spec or {}).get("session_id") or "")


def _in_own_words(entry: dict[str, Any], en: str, zh: str) -> str:
    """The language the task is written in: a report reaches chats, which have no language setting."""
    written = f"{entry.get('title') or ''}{entry.get('prompt') or ''}{entry.get('reminder') or ''}"
    return zh if re.search(r"[一-鿿]", written) else en


# --- when ------------------------------------------------------------------

def _waiting(task_id: str) -> bool:
    return os.path.exists(_path(task_id, ".waiting"))


def _last_look(state: dict[str, Any]) -> float:
    """When the task last looked, whether or not it could."""
    return max(float(state.get("checked_at") or 0), float(state.get("tried_at") or 0))


def _until(state: dict[str, Any], name: str, now: float) -> float:
    """A time the task waits for. One further off than any wait can be was set by a clock that ran ahead."""
    at = float(state.get(name) or 0)
    return at if at <= now + _HOUR + 120 else 0.0


def due(entry: dict[str, Any], now: dt.datetime, stamp: str | None) -> bool:
    """Whether the task looks, or starts what waits, at this minute."""
    task_id = str(entry["id"])
    if stamp == now.strftime("%Y-%m-%dT%H:%M"):
        return False
    state = _read(_path(task_id))
    seconds = now.timestamp()
    if "checked_at" not in state:  # the baseline
        return _until(state, "not_before", seconds) < seconds + 60
    if _waiting(task_id) and _until(state, "held_until", seconds) < seconds + 60:
        return True
    cron = str(entry.get("cron") or "")
    if not cron or _until(state, "not_before", seconds) > seconds:
        return False
    here = now.replace(tzinfo=None)
    return match(cron, here) or _latest_match(cron, _minute(_last_look(state)), here) is not None


def next_due(entry: dict[str, Any], minute: dt.datetime) -> float | None:
    """When the task next has something to do (``time.time()``); the caller waits a minute at least."""
    task_id = str(entry["id"])
    state = _read(_path(task_id))
    if "checked_at" not in state:
        return max(minute.timestamp(), _until(state, "not_before", minute.timestamp()))
    found = []
    if _waiting(task_id):
        found.append(_until(state, "held_until", minute.timestamp()))
    following = next_check(entry, state, minute)
    if following is not None:
        found.append(following)
    return min(found) if found else None


def next_check(entry: dict[str, Any], state: dict[str, Any], minute: dt.datetime) -> float | None:
    cron = str(entry.get("cron") or "")
    following = _next_match(cron, minute) if cron else None
    return max(following.timestamp(), _until(state, "not_before", minute.timestamp())) if following else None


# --- looking ---------------------------------------------------------------

def begin_soon(entry: dict[str, Any]) -> None:
    """A task was made, resumed or looks somewhere else: take the baseline now, in the Worker.

    Until then an event would count as one that was there already. Elsewhere the Worker's next tick does it."""
    from openprogram.host.worker import lock
    from openprogram.runtime.scheduler import worker

    if entry.get("enabled", True) is not False and lock.this_process_is_the_worker():
        begin(entry, worker._logs_dir())


def begin(entry: dict[str, Any], log_dir: str) -> Any:
    """From the Scheduler's tick: look and start in the background."""
    from types import SimpleNamespace

    from openprogram.runtime.scheduler import worker

    def work() -> None:
        try:
            look(entry, log_dir)
        except Exception as exc:  # noqa: BLE001 - one task must not stop the Scheduler
            _LOG.warning("event task %s not checked: %s: %s", entry.get("id"), type(exc).__name__, exc, exc_info=True)

    worker._get_sched_io_executor().submit(work)
    return SimpleNamespace(pid=os.getpid())


def look(entry: dict[str, Any], log_dir: str | None = None, *, by_hand: bool = False) -> dict[str, Any]:
    """Look for new events, and start a run for what waits. Says what came of it.

    ``by_hand`` looks although nothing is due.
    """
    from openprogram.runtime.scheduler import worker

    task_id = str(entry["id"])
    if by_hand and entry.get("enabled", True) is False:
        raise sources.SourceError("The task is paused. Resume it to look for new events.", "任务已暂停。请先恢复任务，再检查新事件。")
    with _looking(task_id) as mine:
        if not mine:
            return {"busy": True}
        state, now = _read(_path(task_id)), time.time()
        here = dt.datetime.now().replace(second=0, microsecond=0)
        cron = str(entry.get("cron") or "")
        if by_hand or "checked_at" not in state or cron and _until(state, "not_before", now) < now + 60 and (
                match(cron, here) or _latest_match(cron, _minute(_last_look(state)), here) is not None):
            _look(entry, by_hand=by_hand)
        started = _start(entry, log_dir or worker._logs_dir(), by_hand=by_hand)
    if _waiting(task_id):
        changes.signal(store.TOPIC)
    return {**view(entry), "started_now": started}


def _minute(seconds: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(float(seconds)).replace(second=0, microsecond=0)


def _look(entry: dict[str, Any], *, by_hand: bool) -> None:
    from openprogram.runtime.scheduler import task_runs, worker

    task_id = str(entry["id"])
    _spec, event, refused = _event(entry)
    with _data(task_id):
        state = _read(_path(task_id))
        if "since" not in state:
            state = {"since": uuid.uuid4().hex}
            _write(_path(task_id), state)
        since = state["since"]
        seen = _read(_path(task_id, ".seen")).get("seen")
    now = time.time()
    first = "checked_at" not in state
    failure: tuple[str, str] | None = None
    reading = sources.Reading()
    if event is None:
        failure = (f"The task cannot run: {refused}", f"任务无法运行：{refused}")
    else:
        try:
            sources.refuse_denied(event, _session(_spec), now)
            reading = sources.check(event, None if first else seen, now)
        except sources.SourceError as exc:
            failure = (exc.en, exc.zh)
        except Exception as exc:  # noqa: BLE001 - what a server sends can break a reader in any way
            _LOG.warning("event source %s failed: %s", event.get("kind"), exc, exc_info=True)
            failure = (f"The answer could not be read ({type(exc).__name__}).", f"无法解析返回的内容（{type(exc).__name__}）。")
    with _data(task_id):
        state = _read(_path(task_id))
        if state.get("since") != since:
            return  # paused, changed or deleted while the look went on
        shown = json.dumps([state.get("activity"), state.get("error")])
        if failure is not None:
            _failed(state, failure, now)
            _write(_path(task_id), state)
        else:
            _found(entry, state, reading, seen, first=first, now=now)
    said = failure or reading.problem
    if said is not None:
        if not by_hand and (failure is not None or reading.asked):
            worker._record_run(entry, entry.get("execution") or {}, task_runs.FAILED,
                               _in_own_words(entry, *said), failed_check=True)
    else:
        task_runs.clear_failed_checks(task_id)
    if json.dumps([state.get("activity"), state.get("error")]) != shown:  # most looks find nothing the windows would show
        task_runs.tasks_changed()


def _failed(state: dict[str, Any], failure: tuple[str, str], now: float) -> None:
    from openprogram.runtime.scheduler.task_runs import FAILURE_NOTICE

    failures = int(state.get("failures") or 0) + 1
    state.update(failures=failures, error=list(failure), tried_at=now)
    if "checked_at" not in state:
        # No baseline yet: the next minute tries again, later ones follow the pause below.
        state["not_before"] = now + 60 * min(60, 2 ** failures)
    elif failures >= FAILURE_NOTICE:
        state["not_before"] = now + min(_HOUR, 300 * 2 ** (failures - FAILURE_NOTICE))
    _row(state, FAILED, *failure, now=now)


def _found(entry: dict[str, Any], state: dict[str, Any], reading: sources.Reading, seen: Any, *, first: bool, now: float) -> None:
    """Put what a look found with what waits, and say it in the list. The caller holds the task's files."""
    task_id = str(entry["id"])
    looked = float(state.get("checked_at") or 0)
    during = not first and _ran_since(task_id, state, looked, now)
    if first or reading.begun_again:
        en, zh = reading.note
        _row(state, BASELINE, f"Waiting from now on. {en}".strip(), f"从现在开始等待。{zh}", now=now)
    if not first:
        cron, last = str(entry.get("cron") or ""), float(state["checked_at"])
        expected = _next_match(cron, _minute(last)) if cron and not state.get("not_before") else None
        if expected is not None and now - expected.timestamp() > 300:
            _row(state, GAP, "OpenProgram was not running, or the computer was asleep. What came meanwhile was looked for now.",
                 "OpenProgram 未运行，或电脑处于睡眠状态。现已检查这段时间内的新内容。", now=now)
    for title, en, zh in reading.passed_over[:_MOST_PASSED]:
        _row(state, PASSED, en, zh, title=title, now=now)
    if len(reading.passed_over) > _MOST_PASSED:
        _row(state, PASSED, "more did not fit the filter", "还有其他内容不符合条件", now=now,
             count=len(reading.passed_over) - _MOST_PASSED)
    items = []
    for item in reading.items:
        if item.at is not None and now - item.at > OLD_S:
            _row(state, PASSED, "it is more than 7 days old", "已超过 7 天", title=item.title, now=now)
        else:
            items.append(item)
    marks = {"during": during, "after": _linked(entry, looked, now) if items else 0, "looked": looked}
    _wait(task_id, state, items, now, marks)
    # Last what the next look is compared with: a stop before this finds the same again, and _wait knows it.
    if first or reading.seen != seen:
        _write(_path(task_id, ".seen"), {"seen": reading.seen})
    state.update(checked_at=now, failures=0)
    for name in ("error", "not_before", "tried_at"):
        state.pop(name, None)
    if reading.problem is not None:
        state["error"] = list(reading.problem)
        if reading.asked:
            _row(state, FAILED, *reading.problem, now=now)
    _write(_path(task_id), state)


def _ran_since(task_id: str, state: dict[str, Any], last_look: float, now: float) -> bool:
    """Whether a run the task started went on at some time after the last look."""
    from openprogram.runtime.scheduler import task_runs

    started = state.get("started") or []
    if not started:
        return False
    ended = next((float(run.get("at") or 0) for run in task_runs.recent(task_id)), 0.0)
    return last_look <= (ended if ended >= started[-1] else now)


def _linked(entry: dict[str, Any], last_look: float, now: float) -> int:
    """How many runs led to what came while another task that could have made it ran; 0 when none did.

    Only a task that is itself started by such events counts: a file for this one is the next link
    of the chain of runs that the other's run was part of."""
    from openprogram.runtime.scheduler import service

    event, most = entry.get("event") or {}, 0
    if event.get("kind") not in ("folder", "repository") or entry.get("reminder"):
        return 0
    for other in service.list_tasks():
        its, other_id = other.get("event") or {}, str(other.get("id"))
        if other_id == str(entry["id"]) or its.get("kind") != event["kind"] or other.get("reminder") \
                or its.get("repository") != event.get("repository"):
            continue
        state = _read(_path(other_id))
        if _ran_since(other_id, state, last_look, now):
            most = max(most, 1 + int((state.get("chain") or [0])[0]))
    return most


def _wait(task_id: str, state: dict[str, Any], items: list[sources.Item], now: float,
          marks: dict[str, Any] | None = None) -> None:
    if not items:
        return
    held = _waiting_rows(task_id)
    recent = list(state.get("recent") or [])
    waiting, known = {row["key"] for row in held}, set(recent)
    new = [{"key": item.key, "title": item.title, "text": item.text, "at": item.at, "by": item.by, **(marks or {})}
           for item in items if item.key not in waiting and (item.again or item.key not in known)]
    held += new
    if len(held) > MOST_WAITING:
        dropped = held[:-MOST_WAITING]
        held = held[-MOST_WAITING:]
        _row(state, DROPPED, f"more than {MOST_WAITING} events were waiting; the oldest were left out",
             f"等待的事件超过 {MOST_WAITING} 个，最早的已略去", now=now, count=len(dropped),
             titles=[row["title"] for row in dropped[:5]])
    state["recent"] = [*recent, *(row["key"] for row in new)][-200:]
    starting = _read(_path(task_id, ".waiting")).get("starting") or {}
    if held or _going_on(starting):
        _write(_path(task_id, ".waiting"), {"events": held, **({"starting": starting} if _going_on(starting) else {})})


def _going_on(starting: dict[str, Any]) -> bool:
    """Whether the process that is starting a run with these events still exists."""
    from openprogram.runtime.execution.process_owner import process_owner_may_be_alive

    return bool(starting.get("events")) and process_owner_may_be_alive({"process_owner": starting.get("owner")})


def _waiting_rows(task_id: str) -> list[dict[str, Any]]:
    """The events that wait; those of a start that a stop of the Worker cut off come first again."""
    data = _read(_path(task_id, ".waiting"))
    rows = [row for row in data.get("events") or [] if isinstance(row, dict) and row.get("key")]
    starting = data.get("starting") or {}
    if starting.get("events") and not _going_on(starting):
        rows = [*starting["events"], *rows]
    return rows


def _drop_waiting(task_id: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(_path(task_id, ".waiting"))


# --- starting --------------------------------------------------------------

def _busy(entry: dict[str, Any], spec: dict[str, Any]) -> bool:
    """Whether the task's previous run goes on. A reminder has none."""
    from openprogram.runtime.scheduler import worker

    task_id = str(entry["id"])
    if spec["kind"] == "prompt":
        return worker._previous_run_active(task_id, spec.get("session_id") or "")
    if spec["kind"] == "command":
        with worker._commands_file():
            return worker._command_active(task_id)
    if spec["kind"] == "workflow":
        with worker._RUNNING_LOCK:
            run = worker._RUNNING.get(task_id)
        return run is not None and run.is_alive()
    return False


def _not_by_tasks(entry: dict[str, Any], event: dict[str, Any], state: dict[str, Any],
                  held: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """The waiting files without those that runs of tasks saved, which are listed. Each is judged once."""
    if event["kind"] != "folder":
        return held
    from openprogram.runtime.scheduler import task_files
    from openprogram.runtime.scheduler.event_sources import folder

    paths, files = {}, {}
    for row in held:
        if not row.get("judged"):
            path, changed = folder.path_of(event, str(row["key"]))
            paths[row["key"]] = path
            files[path] = (changed, float(row.get("looked") or 0))
    saved = task_files.saved_by_tasks(files)
    kept = []
    for row in held:
        by = saved.get(paths.get(row["key"], ""))
        if by is not None and not (event.get("task_files") and not task_files.started_by_events(by.task)):
            _row(state, PASSED, *_saved_by(by, own=str(by.task.get("id")) == str(entry["id"]),
                                           let_in=not task_files.started_by_events(by.task)), title=row["title"], now=now)
        else:
            kept.append({**row, "judged": True})
    return kept


def _saved_by(saved: Any, *, own: bool, let_in: bool) -> tuple[str, str]:
    """Why a file of a task starts nothing. ``let_in``: the event can be set to start for this one."""
    title = sources.one_line(saved.task.get("title") or saved.task.get("id"), 60)
    if saved.observed:
        en, zh = (("it appeared while a command of this task's own run went on", "在此任务自己的运行执行命令期间出现") if own else
                  (f"it appeared while a command of the task “{title}” ran", f"在任务“{title}”执行命令期间出现"))
    else:
        en, zh = (("this task's own run saved it", "由此任务自己的运行保存") if own else
                  (f"the task “{title}” saved it", f"由任务“{title}”保存"))
    return (f"{en}; files of scheduled and webhook tasks are switched off here",
            f"{zh}；此处未开启定时任务和 webhook 任务保存的文件") if let_in else (en, zh)


def _chain_after(event: dict[str, Any], spec: dict[str, Any], state: dict[str, Any], batch: list[dict[str, Any]]) -> list[Any]:
    """[how many runs each found only what came during the one before, all by one person; that person]."""
    who = {str(row.get("by") or "") for row in batch}
    if event["kind"] not in ("folder", "repository") or spec["kind"] == "reminder" \
            or len(who) != 1 or not all(row.get("during") or row.get("after") for row in batch):
        return [0, ""]
    count, before = state.get("chain") or [0, ""]
    name = who.pop()
    own = int(count) + 1 if not count or before == name else 1
    return [max(own if any(row.get("during") for row in batch) else 0, *(int(row.get("after") or 0) for row in batch)), name]


def _chain_pause(chain: list[Any]) -> float:
    return min(_HOUR, _CHAIN_PAUSE_S * 2 ** min(chain[0] - _CHAIN, 10)) if chain[0] >= _CHAIN else 0.0


#: Told to a run with its event. OpenProgram's own words, beside the event and not in it.
_ADVICE = {
    "folder": "A file that a command of this run writes in the watched folder can start a task again: save results elsewhere, unless the task says where.",
    "repository": "What this run posts in the repository can start the task again: do not answer what this task wrote itself.",
}


def run_event(event: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """What a run receives: the events, as data (``worker.event_note``)."""
    each = RUN_TEXT // max(1, len(rows))
    texts = [sources.cut(str(row["text"]), each) for row in rows]
    text = texts[0] if len(rows) == 1 else "\n\n".join(
        [f"{len(rows)} events, oldest first."]
        + [f"--- event {number} of {len(rows)} ---\n{part}" for number, part in enumerate(texts, 1)])
    return {"source": event["kind"], "text": text, "titles": [row["title"] for row in rows],
            **({"advice": _ADVICE[event["kind"]]} if event["kind"] in _ADVICE else {}),
            **({"folder": event["path"]} if event["kind"] == "folder" else {})}


def _start(entry: dict[str, Any], log_dir: str, *, by_hand: bool = False) -> int:
    """Start a run for what waits, if one may start now; the number of events it took."""
    from openprogram.runtime.execution.process_owner import identified_process
    from openprogram.runtime.scheduler import service, task_runs, worker

    task_id = str(entry["id"])
    if not _waiting(task_id):
        return 0
    current = service.get_task(task_id)
    if current is None:
        forget(task_id)
        return 0
    if current.get("enabled", True) is False:
        with _data(task_id):
            _drop_waiting(task_id)
        return 0
    entry = current
    spec, event, _refused = _event(entry)
    if spec is None or event is None:
        return 0
    busy = _busy(entry, spec)
    now = time.time()
    most = int(event.get("most_runs") or sources.DEFAULT_MOST_RUNS)
    with _data(task_id):
        state, held = _read(_path(task_id)), _waiting_rows(task_id)
        started = [at for at in state.get("started") or [] if 0 <= now - at < _HOUR]
        if not busy and not all(row.get("judged") for row in held):
            held = _not_by_tasks(entry, event, state, held, now)
            _write(_path(task_id), state)
            _write(_path(task_id, ".waiting"), {"events": held})
        if not held:
            _drop_waiting(task_id)
            return 0
        chain = [0, ""] if by_hand else _chain_after(event, spec, state, held[:MOST_IN_RUN])
        pause = _chain_pause(chain)
        apart = bool(pause and started and now < started[-1] + pause)
        if busy or apart or len(started) >= most:
            if apart and not busy and len(started) < most:
                state["held_until"] = started[-1] + pause
                mutual = max(int(row.get("after") or 0) for row in held[:MOST_IN_RUN]) == chain[0]
                _row(state, HELD, f"the last {chain[0]} runs each found only what came while the one before ran, as if "
                     + ("this task and another one started each other" if mutual else "the task started itself")
                     + f"; the next run waits {round(pause / 60)} minutes",
                     f"最近 {chain[0]} 次运行都只发现上一次运行期间出现的内容，"
                     + ("此任务可能在与另一个任务互相触发" if mutual else "任务可能在触发自己")
                     + f"；下一次运行等待 {round(pause / 60)} 分钟", now=now)
            elif busy:
                state["held_until"] = now
                _row(state, HELD, "the previous run has not finished; the events wait for it",
                     "上一次运行尚未结束，事件正在等待", now=now)
            else:
                state["held_until"] = started[0] + _HOUR
                _row(state, HELD, f"{most} runs in the last hour, which is this task's limit; the events wait",
                     f"过去一小时已运行 {most} 次，达到此任务的上限，事件正在等待", now=now)
            _write(_path(task_id), state)
            task_runs.tasks_changed()
            return 0
        batch, rest = held[:MOST_IN_RUN], held[MOST_IN_RUN:]
        _write(_path(task_id, ".waiting"), {"events": rest, "starting": {"events": batch, "owner": identified_process()}})
    refused = ""
    try:
        proc = worker._spawn(entry, log_dir, event=run_event(event, batch))
        if proc is None:
            refused = store.read_refusals().get(task_id) or "the run was refused"
    except Exception as exc:  # noqa: BLE001 - _spawn has recorded it as a failed run
        _LOG.warning("event run failed %s: %s: %s", task_id, type(exc).__name__, exc, exc_info=True)
        proc, refused = None, f"{type(exc).__name__}: {exc}"
    now = time.time()
    with _data(task_id):
        state = _read(_path(task_id))
        # A message may have come meanwhile.
        later = [row for row in _read(_path(task_id, ".waiting")).get("events") or [] if isinstance(row, dict)]
        if proc is None or proc is worker.PREVIOUS_RUN_ACTIVE:
            _write(_path(task_id, ".waiting"), {"events": [*batch, *later][-MOST_WAITING:]})
            state["held_until"] = now + (_REFUSED_S if refused else 0)
            if refused:
                _row(state, REFUSED, f"the run could not start: {refused}", f"无法启动运行：{refused}", now=now)
            batch = []
        else:
            if later:
                _write(_path(task_id, ".waiting"), {"events": later})
            else:
                _drop_waiting(task_id)
            state.update(started=[*started, now], chain=chain)
            state.pop("held_until", None)
            _row(state, STARTED, "", "", now=now, count=len(batch), titles=[row["title"] for row in batch[:5]])
        if state:  # empty when the task was deleted meanwhile
            _write(_path(task_id), state)
        else:
            _drop_waiting(task_id)
    task_runs.tasks_changed()
    return len(batch)


def note_wake(task_id: str, turn: str) -> None:
    """An event woke the agent with a reminder: ``turn`` begins, whose files are the task's."""
    with _data(task_id):
        state = _read(_path(task_id))
        if state:  # empty when the task was deleted meanwhile
            state["wakes"] = [*(state.get("wakes") or []), [turn, time.time()]][-_WAKES:]
            _write(_path(task_id), state)


def wakes(task_id: str) -> list[tuple[str, float]]:
    """The last turns a task's reminders began, and when."""
    return [(str(turn), float(at)) for turn, at in _read(_path(task_id)).get("wakes") or []]


def chat_message(message: dict[str, Any]) -> None:
    """A chat channel took a message (``event_sources.chat.item`` names its fields)."""
    from openprogram.runtime.scheduler import service, task_runs, worker

    waiting = [entry for entry in service.list_tasks()
               if entry.get("type") == "event" and entry.get("enabled", True) is not False
               and (entry.get("event") or {}).get("kind") == "chat"]
    if not waiting:
        return
    from openprogram.runtime.scheduler.event_sources import chat

    for entry in waiting:
        task_id = str(entry["id"])
        _spec, event, _error = _event(entry)
        if event is None or not chat.meant(event, message):
            continue
        now, found = time.time(), chat.item(message)
        wrong = chat.why_not(event, message)
        with _data(task_id):
            state = _read(_path(task_id)) or {"since": uuid.uuid4().hex}
            state.setdefault("checked_at", now)
            state["last_event"] = now
            state.pop("error", None)
            if wrong:
                _row(state, PASSED, *wrong, title=found.title, now=now)
            else:
                _wait(task_id, state, [found], now)
            _write(_path(task_id), state)
        task_runs.tasks_changed()
        if wrong is None:
            # In the background: the chat's own answer does not wait for it.
            worker._get_sched_io_executor().submit(_start_for_chat, entry)


def _start_for_chat(entry: dict[str, Any]) -> None:
    from openprogram.runtime.scheduler import worker

    task_id = str(entry["id"])
    try:
        with _looking(task_id) as mine:
            if mine:
                _start(entry, worker._logs_dir())
    except Exception as exc:  # noqa: BLE001 - the message waits for the next tick
        _LOG.warning("event task %s not started: %s: %s", task_id, type(exc).__name__, exc, exc_info=True)
    if _waiting(task_id):
        changes.signal(store.TOPIC)


def run_newest(entry: dict[str, Any], log_dir: str | None = None) -> dict[str, Any]:
    """Run the task now with the newest event that fits, whether or not it ran for it before."""
    from openprogram.runtime.scheduler import task_runs, worker

    task_id = str(entry["id"])
    spec, event, refused = _event(entry)
    if spec is None or event is None:
        raise sources.SourceError(f"The task cannot run: {refused}", f"任务无法运行：{refused}")
    if _busy(entry, spec):
        raise sources.SourceError("The previous run has not finished.", "上一次运行尚未结束。")
    sources.refuse_denied(event, _session(spec), time.time())
    reading = sources.newest(event, time.time())
    if not reading.items:
        raise sources.SourceError(*(reading.note if reading.note[0] else (
            "Nothing there fits the filter now.", "目前没有符合条件的内容。")))
    item = reading.items[0]
    proc = worker._spawn(entry, log_dir or worker._logs_dir(),
                         event=run_event(event, [{"title": item.title, "text": item.text}]))
    if proc is None or proc is worker.PREVIOUS_RUN_ACTIVE:
        why = store.read_refusals().get(task_id) or "the previous run has not finished"
        raise sources.SourceError(f"The run could not start: {why}", f"无法启动运行：{why}")
    now = time.time()
    with _data(task_id):
        state = _read(_path(task_id)) or {"since": uuid.uuid4().hex}
        _row(state, STARTED, "started by hand", "手动启动", now=now, titles=[item.title])
        _write(_path(task_id), state)
    task_runs.tasks_changed()
    return {**view(entry), "started_now": 1}


# --- for the clients -------------------------------------------------------

def attempt(event: Any, session_id: str = "") -> dict[str, Any]:
    """What an event would find now, for the form's test. ``ValueError`` names a wrong field.

    ``session_id`` is the conversation whose agent asks; its deny rules hold."""
    checked = sources.normalized(event)
    try:
        sources.refuse_denied(checked, session_id, time.time())
        reading = sources.newest(checked, time.time())
    except sources.SourceError as exc:
        return {"items": [], "passed_over": [], "note": ["", ""], "error": [exc.en, exc.zh]}
    except Exception as exc:  # noqa: BLE001 - what a server sends can break a reader in any way
        _LOG.warning("event source %s failed: %s", checked["kind"], exc, exc_info=True)
        name = type(exc).__name__
        return {"items": [], "passed_over": [], "note": ["", ""],
                "error": [f"The answer could not be read ({name}).", f"无法解析返回的内容（{name}）。"]}
    return {"items": [{"title": item.title, "text": item.text, "at": item.at} for item in reading.items],
            "passed_over": [{"title": title, "en": en, "zh": zh} for title, en, zh in reading.passed_over],
            "note": list(reading.note), "error": None}


def view(entry: dict[str, Any]) -> dict[str, Any]:
    """A task's checks and what came of them, for its page."""
    task_id = str(entry["id"])
    state = _read(_path(task_id))
    now = time.time()
    started = [at for at in state.get("started") or [] if 0 <= now - at < _HOUR]
    event = entry.get("event") or {}
    if event.get("kind") == "chat" and entry.get("enabled", True) is not False:
        # Nothing looks for messages at intervals, so whether the channel is connected is asked here.
        from openprogram.runtime.scheduler.event_sources import chat

        try:
            chat.connected(event)
            state.pop("error", None)
        except sources.SourceError as exc:
            state["error"] = [exc.en, exc.zh]
    return {
        "checked_at": state.get("tried_at") or state.get("checked_at"),
        "last_event": state.get("last_event"),
        "error": state.get("error"),
        "next_check": (next_check(entry, state, _minute(now)) if entry.get("enabled", True) is not False else None),
        "waiting": len(_waiting_rows(task_id)) if _waiting(task_id) else 0,
        "held_until": state.get("held_until") if _waiting(task_id) else None,
        "runs_last_hour": len(started),
        "most_runs": int(event.get("most_runs") or sources.DEFAULT_MOST_RUNS),
        "activity": state.get("activity") or [],
    }


def restart(task_id: str) -> None:
    """Begin with a new baseline: the task was resumed, or looks somewhere else. Its list stays."""
    with _data(task_id):
        state = _read(_path(task_id))
        if not state:
            return
        _drop_waiting(task_id)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_path(task_id, ".seen"))
        _write(_path(task_id), {"since": uuid.uuid4().hex, "activity": state.get("activity") or [],
                                "started": state.get("started") or [], "wakes": state.get("wakes") or []})


def forget(task_id: str) -> None:
    """The task was deleted."""
    with _data(task_id):
        for name in ("", ".seen", ".waiting"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(_path(task_id, name))
    for left in (_path(task_id) + ".look", _path(task_id) + ".lock"):
        with contextlib.suppress(OSError):  # held by a look on Windows; empty, and reused by nothing
            os.unlink(left)


__all__ = ["attempt", "begin", "begin_soon", "chat_message", "due", "forget", "look", "next_check", "next_due",
           "note_wake", "restart", "run_event", "run_newest", "view", "wakes"]
