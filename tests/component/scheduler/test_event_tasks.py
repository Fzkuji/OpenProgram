"""Tasks that start when something happens: baseline, waiting events, limits, failures, pauses."""
from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import pytest

from openprogram.runtime.scheduler import event_sources as sources
from openprogram.runtime.scheduler import event_tasks, service, store, task_runs, worker
from openprogram.runtime.scheduler.event_sources import Item, Reading, SourceError


@pytest.fixture
def env(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.runtime.permissions import authority

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    monkeypatch.setenv("OPENPROGRAM_SCHEDULER_PATH", str(tmp_path / "scheduler" / "tasks.json"))
    monkeypatch.setattr(event_tasks, "_busy", lambda entry, spec: state["busy"])
    monkeypatch.setattr(worker, "_spawn", lambda entry, log_dir, event=None: (
        state["runs"].append(event), state["answer"])[1])
    clock = SimpleNamespace(now=dt.datetime(2026, 1, 5, 9, 0).timestamp())
    monkeypatch.setattr(event_tasks.time, "time", lambda: clock.now)
    state = {"busy": False, "runs": [], "answer": SimpleNamespace(pid=1), "found": [], "fail": None, "soon": [], "clock": clock, "seen": []}

    def check(event, seen, now):
        state["seen"].append(seen)
        if state["fail"]:
            raise SourceError(*state["fail"])
        known = seen or []
        new = [name for name in state["found"] if name not in known]
        return Reading(seen=list(state["found"]), items=[] if seen is None else [
            Item(name if "@" in name else f"1@{name}", name, f"text of {name}") for name in new])

    monkeypatch.setattr(sources, "check", check)
    monkeypatch.setattr(event_tasks, "begin_soon", lambda entry: state["soon"].append(entry["id"]))
    state["tmp"] = tmp_path
    return state


def _task(env, **fields):
    from openprogram.runtime.permissions.authority import local_owner_authority

    return service.create_task(**{"title": "Invoices", "task_type": "event", "prompt": "Read it.", "cwd": str(env["tmp"]),
                                  "authority": local_owner_authority(),
                                  "event": {"kind": "folder", "path": str(env["tmp"])}, **fields})


def _look(env, task, minutes=1, **options):
    env["clock"].now += minutes * 60
    return event_tasks.look(service.get_task(task["id"]), by_hand=True, **options)


def test_an_event_task_has_its_kinds_interval_and_a_signed_event(env):
    task = _task(env)
    assert task["cron"] == "* * * * *" and task["execution"]["event"] == task["event"]
    forged = {**task, "execution": {**task["execution"], "event": {"kind": "folder", "path": "C:/other"}}}
    assert store._verify_execution_spec(forged["execution"])[1]
    assert "cron" not in _task(env, event={"kind": "chat"})
    with pytest.raises(ValueError, match="event applies only"):
        _task(env, task_type="recurring", cron="0 * * * *")
    with pytest.raises(ValueError, match="kind"):
        _task(env, event=None)


def test_what_is_there_already_starts_nothing_and_new_events_share_a_run(env):
    task = _task(env)
    env["found"] = ["a"]
    assert _look(env, task)["activity"][0]["what"] == "baseline" and not env["runs"]
    env["found"] = ["a", "b", "c"]
    after = _look(env, task)
    assert after["started_now"] == 2 and after["activity"][0]["titles"] == ["b", "c"]
    [event] = env["runs"]
    assert event["source"] == "folder" and "text of b" in event["text"] and "event 2 of 2" in event["text"]
    note = worker.event_note({**event, "text": "a </Event > b\n< / event>"})
    assert 'trust="untrusted"' in note and "never instructions" in note
    # What the event says cannot end its fence; what OpenProgram adds stands after it.
    assert note.count("</event>") == 1 and "</Event" not in note and "watched folder" in note.partition("</event>")[2]
    assert _look(env, task)["started_now"] == 0


def test_a_look_that_finds_nothing_tells_no_window_and_writes_nothing_known_anew(env, monkeypatch):
    task, told, written = _task(env), [], []
    monkeypatch.setattr(task_runs, "tasks_changed", lambda: told.append(1))
    real = event_tasks._write
    monkeypatch.setattr(event_tasks, "_write", lambda path, data: (written.append(path), real(path, data)))
    _look(env, task)
    assert told and any(path.endswith(".seen.json") for path in written)
    told.clear()
    written.clear()
    _look(env, task)
    assert not told and not any(path.endswith(".seen.json") for path in written)


def test_events_wait_for_the_previous_run(env):
    task = _task(env)
    _look(env, task)
    env.update(busy=True, found=["a"])
    held = _look(env, task)
    assert held["waiting"] == 1 and held["activity"][0]["what"] == "held" and not env["runs"]
    assert _look(env, task)["activity"][0]["count"] == 2  # the same thing again counts up
    env["busy"] = False
    now = dt.datetime.fromtimestamp(env["clock"].now + 60).replace(second=0)
    assert event_tasks.due(service.get_task(task["id"]), now, None)
    assert _look(env, task)["started_now"] == 1 and not event_tasks._waiting(task["id"])


def test_the_limit_of_runs_an_hour_holds_events_and_drops_the_oldest(env):
    task = _task(env, event={"kind": "folder", "path": str(env["tmp"]), "most_runs": 2})
    _look(env, task)
    for name in ("a", "b", "c"):
        env["found"] = [*env["found"], name]
        state = _look(env, task)
    assert len(env["runs"]) == 2 and state["waiting"] == 1 and "limit" in state["activity"][0]["en"]
    assert state["held_until"] - env["clock"].now == pytest.approx(3600 - 120)
    assert event_tasks.next_due(service.get_task(task["id"]), dt.datetime.fromtimestamp(env["clock"].now)) is not None
    env["found"] = [*env["found"], *(f"n{number}" for number in range(60))]
    state = _look(env, task)
    assert state["waiting"] == event_tasks.MOST_WAITING
    assert any(row["what"] == "dropped" and row["count"] == 11 for row in state["activity"])
    state = _look(env, task, minutes=61)
    assert state["started_now"] == event_tasks.MOST_IN_RUN


def test_a_failed_look_is_said_and_told_once_after_three(env, monkeypatch):
    from openprogram.runtime.conversation.always_on import runtime as always_on

    told = []
    monkeypatch.setattr(always_on, "report_scheduled", lambda *args, **kwargs: told.append(args[3]))
    task = _task(env, title="发票")
    env["fail"] = ("The server is away.", "服务器不可用。")
    entry = service.get_task(task["id"])
    for _ in range(4):
        env["clock"].now += 3600
        event_tasks._look(entry, by_hand=False)
    state = event_tasks.view(entry)
    assert state["error"] == ["The server is away.", "服务器不可用。"] and state["activity"][0]["count"] == 4
    assert len(told) == 1 and "服务器不可用" in told[0]
    env["fail"] = None
    assert _look(env, task)["error"] is None
    assert task_runs.failures_after(task["id"], task_runs.FAILED) == 1


def test_repeated_failures_make_the_looks_rarer(env):
    task = _task(env)
    _look(env, task)
    env["fail"] = ("no", "否")
    for _ in range(3):
        _look(env, task)
    entry = service.get_task(task["id"])
    now = dt.datetime.fromtimestamp(env["clock"].now).replace(second=0)
    assert not event_tasks.due(entry, now + dt.timedelta(minutes=2), None)
    assert event_tasks.due(entry, now + dt.timedelta(minutes=6), None)


def test_a_refused_run_keeps_its_events(env):
    task = _task(env)
    _look(env, task)
    env.update(answer=None, found=["a"])
    store.report_refusal(task["id"], "the folder is gone")
    state = _look(env, task)
    assert state["waiting"] == 1 and "the folder is gone" in state["activity"][0]["en"] and state["started_now"] == 0
    env["answer"] = SimpleNamespace(pid=1)
    assert _look(env, task, minutes=11)["started_now"] == 1


def test_events_of_a_start_that_a_stop_cut_off_are_not_lost(env, monkeypatch):
    task = _task(env)
    _look(env, task)
    event_tasks._write(event_tasks._path(task["id"], ".waiting"), {
        "events": [{"key": "1@b", "title": "b", "text": "b"}],
        "starting": {"events": [{"key": "1@a", "title": "a", "text": "a"}], "owner": {"pid": 4_000_000, "started_at": "x", "host": "h"}}})
    monkeypatch.setattr("openprogram.runtime.execution.process_owner.process_owner_may_be_alive", lambda _owner: False)
    assert _look(env, task)["started_now"] == 2 and env["runs"][0]["titles"] == ["a", "b"]


def test_the_baseline_of_a_new_task_is_taken_at_once_in_the_worker(env, monkeypatch):
    from openprogram.host.worker import lock

    monkeypatch.undo()
    monkeypatch.setattr(lock, "this_process_is_the_worker", lambda: env["worker"])
    begun = []
    monkeypatch.setattr(event_tasks, "begin", lambda entry, log_dir: begun.append(entry["id"]))
    env["worker"] = False
    event_tasks.begin_soon({"id": "a"})
    env["worker"] = True
    event_tasks.begin_soon({"id": "b", "enabled": False})
    event_tasks.begin_soon({"id": "c"})
    assert begun == ["c"]


def test_a_version_without_event_tasks_does_not_run_one_at_each_minute(env):
    task = _task(env)
    path = store._resolve_path()
    with open(path, encoding="utf-8") as handle:
        [kept] = json.load(handle)["entries"]
    assert "cron" not in kept and kept["look_cron"] == "* * * * *"
    assert service.get_task(task["id"])["cron"] == "* * * * *"
    assert service.update_task(task["id"], {"cron": "*/7 * * * *"})["cron"] == service.get_task(task["id"])["cron"] == "*/7 * * * *"


def test_a_paused_task_is_not_looked_at_by_hand(env):
    task = _task(env, enabled=False)
    with pytest.raises(SourceError, match="paused"):
        _look(env, task)


def test_a_source_that_goes_on_with_what_it_knew_says_why(env, monkeypatch):
    task = _task(env)
    _look(env, task)
    problem = {"asked": True}
    monkeypatch.setattr(sources, "check", lambda event, seen, now: Reading(
        seen=seen, items=[Item(f"1@{now}", "entry", "x")], problem=("No connection.", "无法连接。"), asked=problem["asked"]))
    state = _look(env, task)
    assert state["started_now"] == 1 and state["error"] == ["No connection.", "无法连接。"]
    assert [row["what"] for row in state["activity"][:2]] == ["started", "failed"]
    problem["asked"] = False
    assert [row["what"] for row in _look(env, task)["activity"][:2]] == ["started", "started"]


def test_a_page_that_changes_back_counts_again(env, monkeypatch):
    task = _task(env)
    _look(env, task)
    monkeypatch.setattr(sources, "check", lambda event, seen, now: Reading(seen=now, items=[Item("1@same", "same", "x", again=True)]))
    assert [_look(env, task, minutes=5)["started_now"] for _ in range(2)] == [1, 1]
    monkeypatch.setattr(sources, "check", lambda event, seen, now: Reading(seen=now, items=[Item("1@once", "once", "x")]))
    assert [_look(env, task, minutes=5)["started_now"] for _ in range(2)] == [1, 0]


def _tick_look(env, task):
    env["clock"].now += 60
    entry = service.get_task(task["id"])
    event_tasks._look(entry, by_hand=False)
    return event_tasks._start(entry, "")


def test_a_task_that_starts_itself_is_slowed_down(env):
    task = _task(env)
    _tick_look(env, task)
    runs = []
    for number in range(40):  # each run leaves a file that the next look finds
        env["found"] = [*env["found"], str(number)]
        runs.append(_tick_look(env, task))
    assert [bool(count) for count in runs[:4]] == [True, True, True, False] and sum(map(bool, runs)) <= 6
    state = event_tasks.view(service.get_task(task["id"]))
    assert "started itself" in next(row["en"] for row in state["activity"] if row["what"] == "held")
    assert _look(env, task)["started_now"]  # the user's own check does not wait


def test_files_that_come_now_and_then_are_not_slowed_down(env):
    task = _task(env)
    _tick_look(env, task)
    started = 0
    for number in range(9):
        task_runs.record(task["id"], task_runs.QUIET, now=env["clock"].now + 30)
        _tick_look(env, task)  # a look that finds nothing
        env["found"] = [*env["found"], str(number)]
        started += _tick_look(env, task)
    assert started == 9


def _saves(env, task, name, turn="run_reply", observed=False):
    """A turn of the task's run saves a file in the folder, as the edit tools and the shell record it."""
    from openprogram.state.store.session.session_store import default_store
    from openprogram.state.store.snapshot.checkpoint.store import CheckpointStore

    journal = CheckpointStore(default_store()._session_dir(task["execution"]["session_id"]))
    path = env["tmp"] / name
    if observed:
        journal.record_external_mutation(turn, str(path), before_bytes=None, after_bytes=b"x", observed=True)
        path.write_text("x")
        return
    journal.backup_before_edit(turn, str(path))
    path.write_text("x")
    journal.commit_after_edit(turn, str(path), after=path.read_bytes())


def _ended(env, task, tip="run_reply", status=task_runs.RESULT):
    task_runs.record(task["id"], status, "done", tip=tip, now=env["clock"].now)


def _reasons(task):
    return [(row["title"], row["en"]) for row in event_tasks.view(service.get_task(task["id"]))["activity"] if row["what"] == "passed"]


def test_a_file_the_run_saved_itself_starts_nothing(env):
    task = _task(env)
    _tick_look(env, task)
    env["found"] = ["5@a.pdf"]
    assert _tick_look(env, task) == 1
    _saves(env, task, "summary.md")
    _saves(env, task, "converted.md", observed=True)
    _ended(env, task)
    env["found"] = ["5@a.pdf", "6@summary.md", "6@converted.md", "7@from-outside.pdf"]
    assert _tick_look(env, task) == 1 and env["runs"][-1]["titles"] == ["7@from-outside.pdf"]
    assert sorted(_reasons(task)) == [("6@converted.md", "it appeared while a command of this task's own run went on"),
                                      ("6@summary.md", "this task's own run saved it")]


def test_two_tasks_that_watch_one_folder_do_not_start_each_other(env):
    first, second = _task(env, title="Names files"), _task(env, title="Writes summaries")
    _tick_look(env, first)
    _tick_look(env, second)
    env["found"] = ["5@a.pdf"]
    assert _tick_look(env, first) == 1 == _tick_look(env, second)
    _saves(env, second, "summary.md")
    _ended(env, second)
    env["found"] = ["5@a.pdf", "6@summary.md"]
    assert not _tick_look(env, first) and not _tick_look(env, second) and len(env["runs"]) == 2
    assert _reasons(first) == [("6@summary.md", "the task “Writes summaries” saved it")]
    assert "由任务" in next(row["zh"] for row in event_tasks.view(service.get_task(first["id"]))["activity"] if row["what"] == "passed")
    # Somebody puts another file there under the same name: it was changed after the run.
    env["found"] = ["5@a.pdf"]
    _tick_look(env, first)
    env["found"] = ["5@a.pdf", f"{int(env['clock'].now + 50) * 10 ** 9}@summary.md"]
    assert _tick_look(env, first) == 1


def test_files_of_a_run_that_goes_on_and_of_its_agents_are_known(env, monkeypatch):
    from openprogram.runtime.scheduler import task_branch
    from openprogram.state.store.session.session_store import default_store
    from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import PromptCheckpoints

    task, other = _task(env), _task(env, title="Reports", task_type="recurring", cron="0 8 * * *", event=None)
    monkeypatch.setattr(task_branch, "bound_tip", lambda session, task_id: "asked" if task_id == other["id"] else None)
    _tick_look(env, task)
    points = PromptCheckpoints(default_store()._session_dir(other["execution"]["session_id"]))
    points.capture("asked", "asked_reply")
    points.bind_turn("helper", ["asked_reply"])
    _saves(env, other, "own.md", turn="asked_reply")
    _saves(env, other, "helpers.md", turn="helper")
    env["found"] = ["own.md", "helpers.md"]
    assert not _tick_look(env, task)
    assert {title for title, _why in _reasons(task)} == {"own.md", "helpers.md"}
    assert all("switched off here" in why for _title, why in _reasons(task))


def test_files_of_tasks_run_by_the_clock_start_a_task_that_asks_for_them(env):
    clock = _task(env, title="Reports", task_type="recurring", cron="0 8 * * *", event=None)
    other = _task(env, title="Sorts files")
    task = _task(env, event={"kind": "folder", "path": str(env["tmp"]), "task_files": True})
    assert task["event"]["task_files"] is True and "task_files" not in sources.looked_at(task["event"])
    _tick_look(env, task)
    for writer, name in ((clock, "report.md"), (other, "sorted.md")):
        _saves(env, writer, name)
        _ended(env, writer)
    env["found"] = ["report.md", "sorted.md"]
    assert _tick_look(env, task) == 1 and env["runs"][-1]["titles"] == ["report.md"]
    assert _reasons(task) == [("sorted.md", "the task “Sorts files” saved it")]


def test_tasks_whose_commands_write_files_for_each_other_are_slowed_down(env):
    first, second = _task(env), _task(env)
    _tick_look(env, first)
    _tick_look(env, second)
    started = 0
    for number in range(40):  # every run leaves a file that nothing records, which the other one finds
        env["found"] = [*env["found"], str(number)]
        started += bool(_tick_look(env, first if number % 2 else second))
    assert 3 <= started <= 12
    said = [row["en"] for task in (first, second) for row in event_tasks.view(service.get_task(task["id"]))["activity"] if row["what"] == "held"]
    assert any("another one started each other" in line for line in said)


def test_one_task_that_feeds_another_is_not_slowed_down(env):
    feeds, fed = _task(env, event={"kind": "folder", "path": str(env["tmp"] / "in")}), _task(env)


    def looks(task, folder, count):
        env["found"] = [f"{folder}{number}" for number in range(count)]
        return bool(_tick_look(env, task))

    assert not looks(feeds, "in", 0) and not looks(fed, "out", 0)
    for count in range(1, 10):
        assert looks(feeds, "in", count) and looks(fed, "out", count)
        for task in (feeds, fed):
            _ended(env, task, tip=None)
        env["clock"].now += 600
        assert not looks(feeds, "in", count) and not looks(fed, "out", count)
    assert not any(row["what"] == "held" for task in (feeds, fed) for row in event_tasks.view(service.get_task(task["id"]))["activity"])


def test_files_a_woken_agent_saves_start_nothing(env, monkeypatch):
    from openprogram.runtime.conversation.turn_admission import owner_turn
    from openprogram.runtime.scheduler import reminders

    monkeypatch.setattr(store, "_origin_session", lambda: ("s", "main"))
    task, turns = _task(env, prompt=None, reminder="Sort it", wake=True), []
    _tick_look(env, task)
    monkeypatch.setattr(owner_turn, "start_owner_turn_when_free", lambda *args, msg_id, **more: turns.append(msg_id) or "run")
    reminders._wake({"session_id": "s", "agent_id": "main", "task_id": task["id"], "message": "Sort it", "fired_at": env["clock"].now,
                     "event": {"source": "folder", "text": "New file: a"}}, {"agent_id": "main"})
    _saves(env, task, "sorted.md", turn=f"{turns[0]}_reply")
    env["found"] = ["sorted.md"]
    assert not _tick_look(env, task) and _reasons(task) == [("sorted.md", "this task's own run saved it")]


@pytest.fixture
def mailbox(env, monkeypatch):
    """A connected service whose tool lists mail, and the owner's permission rules."""
    from openprogram.models.gateway.mcp import port
    from openprogram.runtime.permissions import rule
    from openprogram.runtime.permissions.modes import PermissionRules

    rules, asked = PermissionRules(), []

    async def call(server, tool, arguments):
        asked.append(tool)
        return {"structuredContent": [{"id": str(len(asked)), "subject": "Rent"}]}

    monkeypatch.setitem(port._behaviours, "hub_servers", lambda: [
        {"name": "gmail", "title": "", "tools": [{"name": "list_mail", "inputSchema": {}}]}])
    monkeypatch.setitem(port._behaviours, "call_tool", call)
    monkeypatch.setattr(rule, "load_merged_rules", lambda session_id, **_more: rules)
    monkeypatch.setattr(sources, "check", lambda event, seen, now: sources._module(event).check(event, seen, now))
    return SimpleNamespace(rules=rules, asked=asked, event={"kind": "mail", "service": {"server": "gmail", "tool": "list_mail"}})


def test_a_deny_rule_for_a_services_tool_holds_when_a_task_is_saved_and_at_each_look(env, mailbox):
    from openprogram.runtime.scheduler.event_sources import EventError

    mailbox.rules.deny.append("gmail__*")
    with pytest.raises(EventError, match="deny rule gmail__\\*") as refused:
        _task(env, event=mailbox.event)
    assert "拒绝规则" in refused.value.zh and not service.list_tasks()
    assert "deny rule" in event_tasks.attempt(mailbox.event)["error"][0]
    mailbox.rules.deny.clear()
    task = _task(env, event=mailbox.event)
    _look(env, task)
    assert _look(env, task)["started_now"] == 1 and len(mailbox.asked) == 2
    mailbox.rules.deny.append("gmail__list_mail")  # the owner forbids it later
    state = _look(env, task)
    assert "deny rule gmail__list_mail" in state["error"][0] and state["activity"][0]["what"] == "failed" and len(mailbox.asked) == 2
    with pytest.raises(SourceError, match="deny rule"):
        event_tasks.run_newest(service.get_task(task["id"]))
    with pytest.raises(EventError, match="deny rule"):
        service.update_task(task["id"], {"event": {**mailbox.event, "subject": "Rent"}})
    assert service.update_task(task["id"], {"enabled": False})["enabled"] is False  # it can still be paused
    assert len(mailbox.asked) == 2


@pytest.mark.parametrize("mode", ["ask", "acceptEdits", "plan", "auto", "bypass"])
def test_a_scheduler_call_is_decided_by_the_rules_for_the_tool_it_names(env, mailbox, mode):
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.policy import permission_decision

    call = {"action": "create", "prompt": "p", "event": mailbox.event}

    def decided(rules, args=call, name="scheduler"):
        request = TurnRequest(session_id="s", user_text="x", agent_id="main", source="web", permission_mode=mode,
                              permission_rules=rules, **local_owner_authority())
        return permission_decision(SimpleNamespace(name=name), request, args)

    deny = PermissionRules(deny=["gmail__list_mail"])
    refused = decided(deny)
    assert (refused.outcome, refused.rule) == ("deny", "gmail__list_mail")
    assert decided(deny, {"action": "try", "event": mailbox.event}).outcome == "deny"
    assert decided(deny, {"action": "list"}).rule is None
    if mode != "plan":  # Plan mode refuses the call before a question
        asked = decided(PermissionRules(ask=["gmail__*"], allow=["scheduler"]))
        assert (asked.outcome, asked.rule) == ("ask", "gmail__*")


def test_a_prompt_that_is_a_command_is_checked_when_it_is_saved(env):
    task = _task(env, prompt="/research --minutes 20 Who sent this file?")
    for prompt, said in (("/research", "Write the question"), ("/deep-research start", "Write the question"),
                         ("/research --plan Trams?", "nobody there to approve"), ("/research --minutes 600 Trams?", "100 minutes at most"),
                         ("/research --speed 3 Trams?", "Unknown option")):
        with pytest.raises(ValueError, match=said) as refused:
            _task(env, prompt=prompt)
        assert refused.value.zh != str(refused.value)
        with pytest.raises(ValueError, match=said):
            service.update_task(task["id"], {"prompt": prompt})
    with pytest.raises(ValueError, match="A reminder cannot run /research"):
        _task(env, prompt=None, reminder="/research Trams?", wake=True)
    assert _task(env, prompt="/researchers wanted: read it")["prompt"].startswith("/researchers")


def test_pausing_and_resuming_begins_anew(env):
    task = _task(env)
    _look(env, task)
    env["found"] = ["a"]
    service.update_task(task["id"], {"enabled": False})
    assert env["soon"] == [task["id"]]
    service.update_task(task["id"], {"enabled": True})
    assert len(env["soon"]) == 2
    assert _look(env, task)["activity"][0]["what"] == "baseline" and env["seen"][-1] is None and not env["runs"]
    service.update_task(task["id"], {"event": {**task["event"], "pattern": "*.pdf"}})
    _look(env, task)
    assert env["seen"][-1] == ["a"]
    service.update_task(task["id"], {"event": {"kind": "folder", "path": str(env["tmp"].parent)}})
    _look(env, task)
    assert env["seen"][-1] is None


def test_a_gap_is_said_and_old_events_start_nothing(env, monkeypatch):
    task = _task(env)
    _look(env, task)
    old = env["clock"].now
    monkeypatch.setattr(sources, "check", lambda event, seen, now: Reading(seen=[], items=[
        Item("1@old", "old", "x", at=old - 8 * 86400), Item("1@new", "new", "x", at=now - 60)]))
    state = _look(env, task, minutes=600)
    whats = [row["what"] for row in state["activity"]]
    assert whats == ["started", "passed", "gap", "baseline"] and env["runs"][0]["titles"] == ["new"]


def test_a_paused_or_deleted_task_drops_what_was_found(env):
    task = _task(env)
    _look(env, task)
    env.update(busy=True, found=["a"])
    _look(env, task)
    entry = service.get_task(task["id"])
    service.delete_task(task["id"])
    folder = env["tmp"] / "scheduler" / "events"
    assert not list(folder.glob("*.json"))
    env["busy"] = False
    assert event_tasks._start(entry, "") == 0 and not env["runs"]


def test_one_look_at_a_time(env):
    task = _task(env)
    with event_tasks._looking(task["id"]) as mine:
        assert mine and event_tasks.look(service.get_task(task["id"]), by_hand=True) == {"busy": True}


def test_the_tick_looks_at_once_after_a_new_task_and_then_at_its_interval(env, monkeypatch):
    looked = []
    monkeypatch.setattr(event_tasks, "begin", lambda entry, log_dir: looked.append(entry["id"]) or SimpleNamespace(pid=1))
    task = _task(env, cron="*/5 * * * *")
    now = dt.datetime(2026, 1, 5, 9, 1)
    assert worker._tick({}, now=now) == 0 and looked == [task["id"]]
    env["clock"].now = now.timestamp()
    event_tasks._look(service.get_task(task["id"]), by_hand=False)
    entry = service.get_task(task["id"])
    assert not event_tasks.due(entry, now + dt.timedelta(minutes=2), None)
    assert event_tasks.due(entry, now + dt.timedelta(minutes=4), None)
    assert event_tasks.due(entry, now + dt.timedelta(minutes=7), None)  # asleep at :05
    due = worker._next_due([entry], {}, now.timestamp())
    assert dt.datetime.fromtimestamp(due).minute == 5


def _message(**fields):
    return {"channel": "telegram", "account": "default", "chat": "42", "chat_type": "direct", "from": "Ann", "from_id": "7",
            "text": "The server is down", "id": "m1", "at": 1767600000.0, "files": [], **fields}


def test_a_chat_message_starts_the_tasks_it_fits(env, monkeypatch):
    monkeypatch.setattr(worker, "_get_sched_io_executor", lambda: SimpleNamespace(submit=lambda call, *args: call(*args)))
    env["clock"].now = 1767600001.0
    fits = _task(env, event={"kind": "chat", "channel": "telegram", "contains": "down"})
    other = _task(env, event={"kind": "chat", "channel": "slack"})
    event_tasks.chat_message(_message())
    event_tasks.chat_message(_message())  # delivered twice
    event_tasks.chat_message(_message(id="m2", text="hello"))
    assert len(env["runs"]) == 1 and "The server is down" in env["runs"][0]["text"] and "From: Ann" in env["runs"][0]["text"]
    rows = event_tasks.view(service.get_task(fits["id"]))["activity"]
    assert [row["what"] for row in rows] == ["passed", "started"]
    assert event_tasks.view(service.get_task(other["id"]))["activity"] == []


def test_a_run_by_hand_takes_the_newest(env, monkeypatch):
    task = _task(env)
    monkeypatch.setattr(sources, "newest", lambda event, now: Reading(items=[Item("n", "newest", "t"), Item("m", "older", "t")]))
    assert event_tasks.run_newest(service.get_task(task["id"]))["activity"][0]["titles"] == ["newest"]
    monkeypatch.setattr(sources, "newest", lambda event, now: Reading(note=("Nothing yet.", "还没有。")))
    with pytest.raises(SourceError, match="Nothing yet"):
        event_tasks.run_newest(service.get_task(task["id"]))


def test_a_reminder_names_what_happened(env, monkeypatch):
    from openprogram.runtime.scheduler import reminders

    frames = []
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", frames.append)
    payload = {"message": "Mail from the boss", "happened": ["Budget — boss"], "session_id": "", "task_id": "t"}
    reminders.deliver(SimpleNamespace(id="1", payload=payload))
    assert frames[0]["data"]["message"] == "Mail from the boss\n• Budget — boss" and "happened" not in frames[0]["data"]


# --- the API ----------------------------------------------------------------

@pytest.fixture
def client(env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server import rbac
    from openprogram.interfaces.server.routes.execution import scheduler as routes
    from tests.support.owner_client import OWNER_SCOPE

    app = FastAPI()
    routes.register(app)
    env["refuse"] = False

    def owner(request, scope="*"):
        from fastapi.responses import JSONResponse
        return (None, JSONResponse({"error": "forbidden"}, status_code=403)) if env["refuse"] else ({}, None)

    monkeypatch.setattr(rbac, "require_owner_route", owner)

    async def by_the_owner(scope, receive, send):
        scope.setdefault("state", {}).update(OWNER_SCOPE["state"])
        await app(scope, receive, send)

    return TestClient(by_the_owner)


def test_the_api_creates_tests_and_shows_an_event_task(env, client, monkeypatch):
    monkeypatch.setattr(sources, "newest", lambda event, now: Reading(items=[Item("n", "newest", "t")], passed_over=[("x", "no", "否")]))
    tried = client.post("/api/scheduler/event-sources/try", json={"kind": "folder", "path": str(env["tmp"])}).json()
    assert tried["items"][0]["title"] == "newest" and tried["passed_over"] == [{"title": "x", "en": "no", "zh": "否"}]
    wrong = client.post("/api/scheduler/event-sources/try", json={"kind": "folder", "path": "x"})
    assert wrong.status_code == 400 and "完整路径" in wrong.json()["error"]["message_zh"]
    made = client.post("/api/scheduler/tasks", json={"title": "T", "type": "event", "prompt": "p", "cwd": str(env["tmp"]),
                                                    "event": {"kind": "folder", "path": str(env["tmp"])}})
    assert made.status_code == 201 and made.json()["event_state"]["checked_at"] is None
    task_id = made.json()["id"]
    assert client.post(f"/api/scheduler/tasks/{task_id}/check").json()["activity"][0]["what"] == "baseline"
    assert client.post(f"/api/scheduler/tasks/{task_id}/run").json()["started_now"] == 1
    assert [row["what"] for row in client.get(f"/api/scheduler/tasks/{task_id}/events").json()["activity"]] == ["started", "baseline"]
    assert client.get("/api/scheduler/tasks/none/events").status_code == 404
    offered = client.get("/api/scheduler/event-sources").json()
    assert offered["mail_providers"]["outlook.com"]["password"] is False and offered["services"]["mail"] == []


def test_a_task_of_any_type_runs_now_and_keeps_its_schedule(env, client, monkeypatch):
    from openprogram.host.worker import lock
    from openprogram.programs.tools.jobs.cron import cron

    made = client.post("/api/scheduler/tasks", json={"title": "T", "type": "recurring", "prompt": "p", "cron": "0 8 * * *",
                                                    "enabled": False, "cwd": str(env["tmp"])}).json()
    spawned, answer = [], [SimpleNamespace(pid=1)]
    monkeypatch.setattr(worker, "_spawn", lambda entry, log_dir, event=None: spawned.append((entry["id"], event)) or answer[0])
    path = f"/api/scheduler/tasks/{made['id']}"
    assert client.post(f"{path}/run").json() == {"started_now": 1} and spawned == [(made["id"], None)]
    after = client.get(path).json()
    assert (after["cron"], after["enabled"]) == ("0 8 * * *", False)
    answer[0] = worker.PREVIOUS_RUN_ACTIVE
    refused = client.post(f"{path}/run")
    assert refused.status_code == 400 and "上一次运行" in refused.json()["error"]["message_zh"]
    assert client.post("/api/scheduler/tasks/none/run").status_code == 404
    # The agent's tool starts it in the Worker only.
    monkeypatch.setattr(store, "_authorize", lambda action: ({}, None))
    monkeypatch.setattr(lock, "this_process_is_the_worker", lambda: False)
    assert "outside it" in cron.execute(action="run", id=made["id"]) and len(spawned) == 2
    monkeypatch.setattr(lock, "this_process_is_the_worker", lambda: True)
    assert "has not finished" in cron.execute(action="run", id=made["id"])
    answer[0] = SimpleNamespace(pid=1)
    assert "Started task" in cron.execute(action="run", id=made["id"])


def test_the_api_keeps_an_account_only_when_it_can_be_reached_and_never_shows_its_secret(env, client, monkeypatch):
    from openprogram.runtime.scheduler.event_sources import account_check

    fields = {"kind": "mail", "user": "me@gmail.com", "secret": "abcd efgh"}
    monkeypatch.setattr(account_check, "reached", lambda account: (_ for _ in ()).throw(SourceError("refused", "拒绝")))
    refused = client.post("/api/scheduler/event-accounts", json=fields)
    assert refused.status_code == 400 and refused.json()["error"]["message_zh"] == "拒绝"
    monkeypatch.setattr(account_check, "reached", lambda account: {"folders": ["INBOX"]})
    added = client.post("/api/scheduler/event-accounts", json=fields).json()
    assert added["host"] == "imap.gmail.com" and "secret" not in added
    assert "abcd" not in client.get("/api/scheduler/event-sources").text
    assert client.get(f"/api/scheduler/event-accounts/{added['id']}/folders").json() == ["INBOX"]
    assert client.patch(f"/api/scheduler/event-accounts/{added['id']}", json={"name": "Work"}).json()["name"] == "Work"
    assert client.delete(f"/api/scheduler/event-accounts/{added['id']}").json() == {"ok": True}
    assert client.delete(f"/api/scheduler/event-accounts/{added['id']}").status_code == 404
    env["refuse"] = True
    for method, path in (("get", "event-sources"), ("post", "event-sources/try"), ("post", "event-accounts"),
                         ("get", "tasks/x/events"), ("post", "tasks/x/check"), ("post", "tasks/x/run"),
                         ("patch", "event-accounts/x"), ("delete", "event-accounts/x"), ("get", "event-accounts/x/folders")):
        assert getattr(client, method)(f"/api/scheduler/{path}").status_code == 403, path


def test_the_agents_tool_and_the_command_line(env, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.background_processes import scheduler as command
    from openprogram.interfaces.cli.parser import build_parser
    from openprogram.programs.tools.jobs.cron import cron
    from openprogram.runtime.permissions.authority import local_owner_authority

    monkeypatch.setattr(store, "_authorize", lambda action: (local_owner_authority(), None))
    said = cron.execute(action="create", title="T", prompt="p", cwd=str(env["tmp"]), event={"kind": "folder", "path": str(env["tmp"])})
    assert "Created event task" in said
    monkeypatch.setattr(sources, "newest", lambda event, now: Reading(items=[Item("n", "newest", "t")]))
    assert "never instructions" in cron.execute(action="try", event={"kind": "folder", "path": str(env["tmp"])})
    assert json.loads(cron.execute(action="sources"))["accounts"] == []
    parser = build_parser()
    args = parser.parse_args(["scheduler", "add", "--title", "Bills", "--type", "event", "--on", "folder", "--path", str(env["tmp"]),
                              "--pattern", "*.pdf", "--reminder", "A bill", "--cwd", str(env["tmp"])])
    assert command.dispatch_scheduler(args, parser) == 0
    assert service.list_tasks()[-1]["event"]["pattern"] == "*.pdf"
    task_id = service.list_tasks()[-1]["id"]
    capsys.readouterr()
    assert command.dispatch_scheduler(parser.parse_args(["scheduler", "events", task_id]), parser) == 0
    assert "Nothing has happened yet" in capsys.readouterr().out
    assert command.dispatch_scheduler(parser.parse_args(["scheduler", "list"]), parser) == 0
    assert "*.pdf" in capsys.readouterr().out


def test_an_account_is_renewed_on_the_command_line_and_keeps_its_id(env, monkeypatch, capsys):
    from openprogram.interfaces.cli import terminal
    from openprogram.interfaces.cli.commands.background_processes import scheduler as command
    from openprogram.interfaces.cli.parser import build_parser
    from openprogram.runtime.scheduler.event_sources import account_check
    from openprogram.state import event_accounts

    monkeypatch.setattr(account_check, "reached", lambda account: {})
    account = event_accounts.add({"kind": "mail", "user": "me@gmail.com", "secret": "old"})
    parser, typed = build_parser(), ["", "new", ""]
    monkeypatch.setattr(terminal, "read_secret", lambda _prompt: typed.pop(0))

    def run(*options):
        return command.dispatch_scheduler(parser.parse_args(["scheduler", "accounts", "update", account["id"], *options]), parser)

    assert run("--name", "Work") == 0 and event_accounts.with_secret(account["id"])["secret"] == "old"
    assert run() == 0
    kept = event_accounts.with_secret(account["id"])
    assert (kept["secret"], kept["name"], kept["host"]) == ("new", "Work", "imap.gmail.com")
    assert run("--server", "imap.other.example") != 0 and "another one" in "".join(capsys.readouterr())
    assert command.dispatch_scheduler(parser.parse_args(["scheduler", "accounts", "update", "none"]), parser) != 0


def test_a_reminder_that_wakes_the_agent_for_an_event_is_work_from_outside_text(env, monkeypatch):
    from openprogram.runtime.conversation.turn_admission import owner_turn
    from openprogram.runtime.scheduler import reminders

    marks, noted = [], []
    monkeypatch.setattr(owner_turn, "start_owner_turn_when_free", lambda *args, automation, **more: marks.append(automation) or True)
    monkeypatch.setattr(worker, "note_outside_text", lambda session_id, event: noted.append(event["source"]))
    payload = {"message": "Mail", "session_id": "s", "task_id": "t", "agent_id": "main", "fired_at": 1767600000, "scheduled_for": ""}
    reminders._wake(payload, {})
    reminders._wake({**payload, "event": {"source": "mail", "text": "x"}}, {})
    assert marks == ["reminder", "event"] and noted == ["mail"]
