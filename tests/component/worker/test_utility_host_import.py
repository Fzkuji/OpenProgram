"""Other apps' conversations read in the ``follow`` process and written by the Worker.

Every test follows generated Claude Code transcripts in folders of its own with
``live.run``, as the Worker does; the ones about a process start real ones.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import random
import signal
import subprocess
import sys
import textwrap
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from openprogram.host._platform import changes, file_events
from openprogram.host._platform.processes import process_alive
from openprogram.operations.utility_host import service
from openprogram.operations.utility_host.jobs import JOBS, PROCESSES
from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import app_sync, bring, claude_code, engine_turns, live
from openprogram.state.store.session.external_import import service as imports
from openprogram.state.store.session.external_import.feed import FILES_TOPIC, Feed
from openprogram.state.store.session.external_import.followed import Followed
from openprogram.state.store.session import change_notices
from tests.support.file_notices import tell

pytestmark = pytest.mark.timeout(300)

ROOT = Path(__file__).resolve().parents[3]
SECRET = "ghp_" + "a1B2" * 9


def known() -> dict[str, dict]:
    """What the catalog knows of the Claude Code conversations."""
    return {f"claude-code:{source_id}": entry for source_id, entry in Followed().all("claude-code").items()}


class Apps:
    """A Claude Code folder, and OpenProgram's own state beside it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.folder = root / "claude" / "projects" / "-work"
        self.folder.mkdir(parents=True)
        self.env = {"HOME": str(root / "home"), "USERPROFILE": str(root / "home"),
                    "CLAUDE_CONFIG_DIR": str(root / "claude"), "CODEX_HOME": str(root / "codex"),
                    "CLAUDE_APP_DIR": str(root / "app"), "OPENPROGRAM_DATA_DIR": str(root / "state")}
        for name in ("home", "state"):
            (root / name).mkdir()
        self.turns: dict[str, int] = {}

    def write(self, name: str, turns: int = 1, said: str = "", age: float = 3 * 86400) -> None:
        """Add ``turns`` turns to the conversation ``name``, last written ``age`` seconds ago."""
        path = self.folder / f"{name}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            for _ in range(turns):
                index = self.turns.get(name, 0)
                self.turns[name] = index + 1
                base = {"sessionId": name, "cwd": "/work/none", "entrypoint": "cli",
                        "timestamp": f"2026-10-01T{index // 60:02d}:{index % 60:02d}:00Z"}
                records = [
                    {**base, "type": "user", "uuid": f"u{index}", "parentUuid": f"a{index - 1}" if index else None,
                     "message": {"role": "user", "content": f"question {index} of {name}"}},
                    {**base, "type": "assistant", "uuid": f"a{index}", "parentUuid": f"u{index}",
                     "message": {"id": f"m{index}", "role": "assistant", "model": "m", "stop_reason": "end_turn",
                                 "content": [{"type": "text", "text": f"answer {index} of {name}{said}"}]}}]
                fh.write("".join(json.dumps(record) + "\n" for record in records))
        written = time.time() - age
        os.utime(path, (written, written))

    def expected(self) -> dict[str, list[str]]:
        return {name: [text for index in range(turns)
                       for text in (f"question {index} of {name}", f"answer {index} of {name}")]
                for name, turns in self.turns.items()}


def _conversations(store: SessionStore) -> dict[str, list[str]]:
    """What is said in each conversation here, by the first question's source; a second one of
    the same source gets a name of its own."""
    found: dict[str, list[str]] = {}
    for row in store.list_sessions(limit=1000, include_archived=True):
        said = [message["content"] for message in
                store.get_branch(row["id"], store.get_session(row["id"])["head_id"])
                if message["role"] in ("user", "assistant")]
        name = said[0].rsplit(" ", 1)[-1] if said else row["id"]
        found[name if name not in found else f"{name} again"] = said
    return found


@pytest.fixture
def apps(tmp_path, monkeypatch):
    made = Apps(tmp_path)
    for name, value in made.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(service.SWITCH, "on")
    return made


@pytest.fixture
def store(apps, monkeypatch):
    from openprogram.state.store.session.session_store import shared

    made = SessionStore()
    monkeypatch.setattr(shared, "_default_store", made)
    yield made
    made.close()


@pytest.fixture
def follow(monkeypatch):
    """The ``follow`` process of the Worker; fails a test that leaves one behind."""
    pids = []
    start = service._Child.__init__

    def counted(self, *args):
        start(self, *args)
        pids.append(self.process.pid)

    monkeypatch.setattr(service._Child, "__init__", counted)
    monkeypatch.setattr(service, "RESTART_DELAYS", (0.05,))
    process = service._Follow()
    process.pids = pids
    yield process
    process.end()
    deadline = time.monotonic() + 5
    while any(map(process_alive, pids)) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not any(map(process_alive, pids)), "a child outlived its host"


@contextlib.contextmanager
def _running(monkeypatch, process=None):
    """``live.run`` on a loop of its own thread, as in the Worker; the ids it told of."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)  # with it ``run`` follows nothing
    monkeypatch.setattr(live, "_process", process)
    monkeypatch.setattr(live, "PAUSED_SECONDS", 0.1)
    told: list[set[str]] = []
    ready, end = threading.Event(), {}

    def work():
        async def main():
            stop = asyncio.Event()
            end["now"] = lambda loop=asyncio.get_running_loop(): loop.call_soon_threadsafe(stop.set)
            ready.set()
            await live.run(stop, told.append)
        asyncio.run(main())

    thread = threading.Thread(target=work)
    thread.start()
    assert ready.wait(10)
    try:
        yield told
    finally:
        end["now"]()
        thread.join(20)
        assert not thread.is_alive()


def test_the_setting_is_read_when_the_configuration_changed_and_not_every_few_seconds(monkeypatch):
    from openprogram.host._platform import changes
    from openprogram.state.user.config import CONFIG_TOPIC

    class Follows:
        """A follower that has nothing to say."""
        usable, asked, ended = True, 0, 0

        def next(self, *_args):
            Follows.asked += 1
            return asyncio.get_running_loop().create_future()

        def tell(self, *_args):
            return True

        def end(self):
            Follows.ended += 1

    reads, on = [], [True]
    monkeypatch.setattr(live, "sync_enabled", lambda: (reads.append(1), on[0])[1])

    def soon(condition):
        deadline = time.monotonic() + 5
        while not condition():
            assert time.monotonic() < deadline
            time.sleep(0.01)

    with _running(monkeypatch, Follows()):
        soon(lambda: Follows.asked == 1)
        time.sleep(2.5)
        assert len(reads) == 1
        on[0] = False
        changes.signal(CONFIG_TOPIC)
        soon(lambda: Follows.ended == 1)
        on[0] = True
        changes.signal(CONFIG_TOPIC)
        soon(lambda: Follows.asked == 2)


#: A late file notice is made up for by the full pass, so nothing here is late before it.
PASS_SECONDS = live.RECONCILE_SECONDS + 40.0


def _until(condition, seconds=PASS_SECONDS):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def _all_here(apps) -> bool:
    entries = known()
    return all((entries.get(f"claude-code:{name}") or {}).get("turns") == turns
               for name, turns in apps.turns.items())


def _pid(process) -> int | None:
    host = process._host
    child = host and host._child
    return child.process.pid if child else None


def test_the_worker_writes_what_the_follow_process_read(apps, store, follow, monkeypatch):
    here = []
    monkeypatch.setattr(live.transcripts, "read", lambda *a, **k: here.append(a))
    monkeypatch.setattr(claude_code, "parse", lambda *a, **k: here.append(a))
    apps.write("one", 3)
    with _running(monkeypatch, follow) as told:
        assert _until(lambda: _all_here(apps))
        apps.write("one", 1, age=0)
        apps.write("two", 2, age=0)
        assert _until(lambda: _all_here(apps))
        # At most once a second, and once more when it rests.
        assert _until(lambda: set().union(*told) == {row["id"] for row in store.list_sessions(limit=9)}, 5)
        assert _pid(follow) not in (None, os.getpid())
    assert _conversations(store) == apps.expected()
    assert here == []  # the Worker read no transcript


def test_the_same_conversations_without_a_process(apps, store, monkeypatch):
    monkeypatch.setenv(service.SWITCH, "off")
    process = service._Follow()
    assert not process.usable
    apps.write("one", 3)
    file_events.start()  # the Worker's own
    try:
        with _running(monkeypatch, process):
            assert _until(lambda: _all_here(apps))
            apps.write("one", 1, age=0)
            assert _until(lambda: _all_here(apps))
    finally:
        file_events.stop()
    assert process._host is None
    assert _conversations(store) == apps.expected()


def test_turning_the_sync_off_ends_the_process_and_on_begins_anew(apps, store, follow, monkeypatch):
    from openprogram.host._platform import changes
    from openprogram.state.user.config import CONFIG_TOPIC

    on = threading.Event()
    on.set()
    monkeypatch.setattr(live, "sync_enabled", on.is_set)
    apps.write("one")
    with _running(monkeypatch, follow):
        assert _until(lambda: _all_here(apps))
        first = _pid(follow)
        began = time.monotonic()
        on.clear()
        changes.signal(CONFIG_TOPIC)  # as each write of the configuration does
        assert _until(lambda: not process_alive(first), 5), "still there 5 s after it was turned off"
        assert time.monotonic() - began < 5
        apps.write("one")
        time.sleep(0.5)
        assert _pid(follow) is None and not _all_here(apps)
        on.set()
        changes.signal(CONFIG_TOPIC)  # as each write of the configuration does
        assert _until(lambda: _all_here(apps))
        assert _pid(follow) not in (None, first)


def test_a_process_killed_at_any_moment_costs_and_doubles_nothing(apps, store, follow, monkeypatch):
    for index in range(16):
        apps.write(f"c{index}", 3)
    chance = random.Random(5)
    killed = 0
    with _running(monkeypatch, follow):
        for _ in range(8):
            time.sleep(chance.uniform(0.0, 0.8))
            pid = _pid(follow)
            if pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
                    killed += 1
            apps.write(f"c{chance.randrange(16)}", 1, age=0)
        assert killed
        monkeypatch.setattr(live, "RECONCILE_SECONDS", 0)
        assert _until(lambda: _all_here(apps), 60)
    assert _conversations(store) == apps.expected()


def test_a_process_killed_while_it_waits_is_started_again_each_time(apps, store, follow, monkeypatch):
    """It is asked the same each time nothing happened, which must not count as a job that kills it."""
    apps.write("one")
    with _running(monkeypatch, follow):
        assert _until(lambda: _all_here(apps))
        for _ in range(4):
            assert _until(lambda: _pid(follow) and process_alive(_pid(follow)), 10)
            time.sleep(0.4)  # the pass is over
            os.kill(_pid(follow), getattr(signal, "SIGKILL", signal.SIGTERM))
        apps.write("one", age=0)
        assert _until(lambda: _all_here(apps), 20)


@pytest.mark.parametrize("read_before", [0, 2])
def test_a_conversation_that_ends_the_process_is_left_out(apps, store, follow, monkeypatch, read_before):
    """Before it was named, and in a later part of it; the others still come in."""
    setup = f"""
        import os, sys; sys.path.insert(0, {str(ROOT)!r})
        from openprogram.operations.utility_host import __main__ as child
        from openprogram.state.store.session.external_import import claude_code, live
        live.READ_CHARACTERS = 1
        parse = claude_code.parse_parts
        def deadly(path, characters):
            for count, part in enumerate(parse(path, characters)):
                if path.stem == "bad" and count >= {read_before}:
                    os._exit(3)
                yield part
        claude_code.parse_parts = deadly
        child.main()
    """
    monkeypatch.setattr(service, "child_command",
                        lambda process: [sys.executable, "-B", "-c", textwrap.dedent(setup), process])
    apps.write("one", 2)
    apps.write("bad", 5, age=2 * 86400)  # read first
    del apps.turns["bad"]
    with _running(monkeypatch, follow):
        assert _until(lambda: _all_here(apps), 25)
    assert (known().get("claude-code:bad") or {}).get("turns", 0) == read_before


def test_a_process_of_another_version_of_the_reader_is_not_used(monkeypatch, tmp_path):
    from openprogram.operations.utility_host import jobs

    reader = tmp_path / "reading.py"
    reader.write_text("1")
    monkeypatch.setitem(jobs._ALSO, "follow", (reader,))
    before = {process: jobs.version(process) for process in PROCESSES}
    reader.write_text("2")
    assert [process for process in PROCESSES if jobs.version(process) != before[process]] == ["follow"]


def test_a_stop_of_the_worker_is_no_failure(apps, store, follow, monkeypatch, caplog):
    apps.write("one")
    with _running(monkeypatch, follow):
        assert _until(lambda: _all_here(apps))
        follow.begin_stop()  # ``stop`` is set some seconds later
        time.sleep(0.5)
    assert "app conversations not read" not in caplog.text


WORKER = textwrap.dedent("""
    import asyncio, sys
    from openprogram.operations.utility_host.service import follow
    from openprogram.state.store.session.external_import import live

    live.use_process(follow)
    asyncio.run(live.run(asyncio.Event(), lambda ids: None))
""")


def test_a_worker_killed_at_any_moment_costs_and_doubles_nothing(apps, store, monkeypatch):
    store.reconcile_index()  # as a Worker does soon after its first start
    env = {**{k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}, "PYTHONPATH": str(ROOT),
           "PYTHONDONTWRITEBYTECODE": "1"}
    chance = random.Random(7)
    for turn in range(5):
        for index in range(4):
            apps.write(f"c{turn}-{index}", 3)
        apps.write(f"c{chance.randrange(turn + 1)}-0")
        with subprocess.Popen([sys.executable, "-c", WORKER], env=env, cwd=apps.root,
                              stderr=subprocess.DEVNULL) as worker:
            began = len(known())
            _until(lambda: len(known()) > began or worker.poll() is not None, 15)
            time.sleep(chance.uniform(0.0, 0.4))
            worker.kill()
    app_sync.sync(store=store)
    store.reconcile_index()
    assert _conversations(store) == apps.expected()


def test_an_import_by_hand_during_a_pass_makes_no_second_conversation(apps, store, follow, monkeypatch):
    for index in range(20):
        apps.write(f"c{index}", 2)
    paths = [str(path) for path in sorted(apps.folder.glob("*.jsonl"), reverse=True)]
    with _running(monkeypatch, follow):
        assert _until(lambda: known())
        rows = imports.import_transcripts(paths=paths, store=store)
        assert _until(lambda: _all_here(apps))
    assert not [row for row in rows if row["status"] == "failed"]
    assert _conversations(store) == apps.expected()


def test_a_conversation_made_since_the_importer_looked_is_not_made_a_second_time(apps, store, monkeypatch):
    apps.write("one", 2)
    paths = [str(path) for path in apps.folder.glob("*.jsonl")]
    first, = imports.import_transcripts(paths=paths, store=store)
    looked, entry = [], Followed.entry

    def before_it_was_made(self, agent, source_id):
        looked.append(source_id)
        return {} if len(looked) == 1 else entry(self, agent, source_id)

    monkeypatch.setattr(Followed, "entry", before_it_was_made)
    second, = imports.import_transcripts(paths=paths, store=store)
    assert len(looked) > 1 and second["session_id"] == first["session_id"]
    assert _conversations(store) == apps.expected()


def test_no_secret_leaves_the_process(apps, store, follow, monkeypatch):
    apps.write("one", 2, said=f" {SECRET}")
    answers = []
    apply = live._apply
    monkeypatch.setattr(live, "_apply", lambda writer, answer, *rest: answers.append(json.dumps(answer)) or
                        apply(writer, answer, *rest))
    with _running(monkeypatch, follow):
        assert _until(lambda: _all_here(apps))
    assert any("answer 1 of one [secret removed]" in answer for answer in answers)
    assert not [answer for answer in answers if SECRET in answer]


def test_a_turn_an_engine_runs_here_is_not_written_by_the_follow_process(apps, store, follow, monkeypatch):
    apps.write("one", 2)
    with _running(monkeypatch, follow):
        assert _until(lambda: _all_here(apps))
        key = (bring.ENGINES["claude-code"][0], "one")
        engine_turns.enter_running(key)
        try:
            apps.write("one", 1, age=0)
            time.sleep(3)
            assert not _all_here(apps)
        finally:
            engine_turns.leave_running(key)
        live.request_pass(30.0)
        assert _all_here(apps)


def test_a_caller_waits_for_a_pass_and_is_told_when_it_is_not_over(apps, store, follow, monkeypatch):
    assert live.request_pass(1.0) is None  # nothing follows: the caller syncs by itself
    apps.write("one")
    with _running(monkeypatch, follow):
        assert _until(lambda: _all_here(apps))
        apps.write("one", age=0)
        done = live.sync_now({"claude-code"}, 30.0, store=store)
        assert done.finished and _all_here(apps)
        write = live.Writer.write
        gate = threading.Event()
        monkeypatch.setattr(live.Writer, "write", lambda self, batch: gate.wait(20) and write(self, batch))
        apps.write("one", age=0)
        began = time.monotonic()
        waited = live.sync_now(None, 1.0, store=store)
        assert not waited.finished and time.monotonic() - began < 3
        gate.set()
        assert _until(lambda: _all_here(apps))


def test_the_tools_say_when_the_sync_is_not_over(monkeypatch):
    package = "openprogram.programs.tools.agents.send_message."  # each exports a tool of its module's name
    listing = importlib.import_module(package + "list_agents.list_agents")
    managing = importlib.import_module(package + "manage_session.manage_session")

    asked = []

    class Db:
        def list_sessions(self, **_kw):
            return []

    def sync_now(agents, wait, *, store):
        asked.append((agents, wait))
        return live.Pass([{"session_id": "", "status": "created", "turns_added": 2}], finished)

    monkeypatch.setattr(live, "sync_now", sync_now)
    monkeypatch.setattr(listing, "_db", Db)
    monkeypatch.setattr(managing, "_check_mutation_security", lambda db: (None, None, None))
    for finished in (True, False):
        listed = listing._list_agents_impl(scope="all", harness="codex", sync=True)
        managed = managing._action_sync(Db(), "claude")
        assert ("still being synced" in listed) is not finished
        assert ("goes on after 5 s" in managed) is not finished
        assert "+2 turns" in managed
    assert asked == [({"codex"}, 5.0), ({"claude-code"}, 5.0)] * 2


def test_the_process_cannot_write_a_conversation_and_takes_file_events(monkeypatch):
    from openprogram.state.store.session.external_import import feed

    called = []
    monkeypatch.setattr(change_notices, "forbid_writes", lambda: called.append("no writes"))
    monkeypatch.setattr(feed.file_events, "start", lambda *args, **kwargs: called.append("file events"))
    monkeypatch.setattr(feed, "_feed", None)
    monkeypatch.setattr(feed, "Feed", object)
    feed._this_process()
    feed._this_process()
    assert called == ["no writes", "file events"]
    monkeypatch.setattr(feed, "_feed", None)


def test_the_follow_process_is_never_done_in_the_worker_and_has_its_limits(monkeypatch):
    job = JOBS["follow.next"]
    assert job.process == "follow" and job.child_only
    limits = PROCESSES["follow"]
    assert (limits.resident, limits.hard, limits.idle) == (512 * 1024 ** 2, 800 * 1024 ** 2, None)
    monkeypatch.setenv(service.SWITCH, "off")
    host = service.UtilityHost("follow")
    try:
        with pytest.raises(service.JobFailed) as failed:
            host.call("follow.next", {"written": None, "turns": [], "opened": [], "asked": 0})
        assert failed.value.code == "unavailable"
    finally:
        host.stop()


def test_a_process_grown_large_is_ended_between_two_answers(apps, store, follow, monkeypatch):
    monkeypatch.setitem(service.PROCESSES, "follow", replace(PROCESSES["follow"], resident=1, least=0.0))
    for index in range(30):  # more than one batch
        apps.write(f"c{index}")
    with _running(monkeypatch, follow):
        assert _until(lambda: _all_here(apps), 60)
    assert len(set(follow.pids)) > 1
    assert _conversations(store) == apps.expected()


def test_a_transcript_imported_by_hand_is_read_in_the_other_process(apps, store, monkeypatch):
    apps.write("one", 2, said=f" {SECRET}")
    path = str(apps.folder / "one.jsonl")
    host = service.UtilityHost()
    monkeypatch.setattr(service, "bulk", host)
    monkeypatch.setattr(claude_code, "parse", lambda *_a: pytest.fail("read in the Worker"))
    try:
        rows = imports.import_transcripts(paths=[path, str(apps.folder / "gone.jsonl")], store=store,
                                          read_transcript=service.import_transcript)
    finally:
        host.stop()
    assert [row["status"] for row in rows if row["path"] == path] == ["created"]
    said = _conversations(store)["one"]
    assert said[-1] == "answer 1 of one [secret removed]"


def test_a_conversation_rests_for_what_its_writing_took(apps, store):
    apps.write("one", 2)
    follower, writer = live.Follower(), live.Writer(store)

    def cost(paths=None):
        steps = follower.steps(paths=paths)
        written = writer.write(next(steps))
        with contextlib.suppress(StopIteration):
            steps.send(written)
        return written["took"]

    assert [took[:2] for took in cost()] == [["claude-code", "one"]]
    apps.write("one", age=0)
    follower._rests.clear()
    assert [took[:2] for took in cost([str(apps.folder / "one.jsonl")])] == [["claude-code", "one"]]


def test_a_batch_that_was_not_written_is_read_again(apps, store):
    apps.write("one", 2)
    feed = Feed()
    try:
        batch = feed.next()["batch"]
        assert batch["found"] and known() == {}
        feed.tell(asked=1)
        # The Worker says it could not be written: this pass ends, the one asked for reads it anew.
        again = feed.next({"batch": batch["batch"]})
        while "batch" not in again:
            again = feed.next()
        assert again["batch"]["batch"] == batch["batch"] + 1
        live.Writer(store).write(again["batch"])
    finally:
        feed.close()
    assert _conversations(store) == apps.expected()


def test_a_notice_of_a_transcript_is_read_and_an_unnamed_one_asks_for_a_full_pass(apps, store, monkeypatch):
    monkeypatch.setattr(live, "MIN_WAKE_INTERVAL_SECONDS", 0.0)
    apps.write("one", 2)
    feed, writer = Feed(), live.Writer(store)

    def until(name):
        answer, written = {}, None
        while name not in answer:
            answer = feed.next(written)
            batch = answer.get("batch")
            written = {**writer.write(batch), "batch": batch["batch"]} if batch else None
        return answer

    try:
        until("standing")  # the first pass, a full one
        roots = {str(root.resolve()) for root in feed.follower.roots()}
        assert {entry.path for entry in file_events._watched if entry.topic == FILES_TOPIC} == roots
        apps.write("two", 2)
        transcript = apps.folder / "two.jsonl"
        tell(transcript, apps.folder / "notes.txt")
        assert feed._moved == {str(transcript)}
        changes.signal(FILES_TOPIC)
        assert feed._last_full == float("-inf")
        until("standing")
    finally:
        feed.close()
    assert _all_here(apps)
    assert not [entry for entry in file_events._watched if entry.topic == FILES_TOPIC]


def test_a_pass_asked_for_lists_the_apps_once(apps, store, monkeypatch):
    monkeypatch.setattr(live, "MIN_WAKE_INTERVAL_SECONDS", 0.0)
    for index in range(30):  # three batches
        apps.write(f"c{index}")
    feed, writer, listed, answer, written = Feed(), live.Writer(store), [], {}, None
    list_app = feed.follower._list
    monkeypatch.setattr(feed.follower, "_list", lambda agent: listed.append(agent) or list_app(agent))
    feed.tell(asked=1)
    try:
        while "through" not in answer:
            answer = feed.next(written)
            batch = answer.get("batch")
            written = {**writer.write(batch), "batch": batch["batch"]} if batch else None
    finally:
        feed.close()
    assert _all_here(apps)
    assert sorted(listed) == sorted({*app_sync.APPS, "codex"})


def test_a_question_that_starts_after_the_end_leaves_nothing_behind(monkeypatch):
    made = []
    monkeypatch.setattr("openprogram.state.store.session.external_import.feed.Feed", lambda *_a: made.append(1))
    here, late = live._Here(), []
    monkeypatch.setattr(live.asyncio, "to_thread", late.append)
    monkeypatch.setattr(live.asyncio, "ensure_future", lambda made: made)
    here.next(None, [], 0)
    here.end()
    assert late[0]() == {} and made == []


def test_an_activity_said_before_a_process_ended_is_taken_back(apps, store, monkeypatch):
    """The conversation was finished while no process looked at it."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    shown = []

    class Ended:
        """A process that said what is going on and is another one the next time it is asked."""
        usable, asked = True, 0

        def next(self, written, _opened, _asked):
            self.asked += 1
            if self.asked == 1:
                self.feed = Feed()
                return asyncio.ensure_future(asyncio.sleep(0, {"activity": {"s": {"state": "thinking"}}}))
            return asyncio.ensure_future(asyncio.to_thread(self.feed.next, written))

        def tell(self, _opened, _asked):
            return True

        def end(self):
            self.feed.close()

    async def main():
        stop = asyncio.Event()
        monkeypatch.setattr(live, "_process", Ended())
        loop = asyncio.create_task(live.run(stop, lambda _ids: None, shown.append))
        for _ in range(200):
            await asyncio.sleep(0.05)
            if len(shown) > 1:
                break
        stop.set()
        await loop

    asyncio.run(main())
    assert shown == [{"s": {"state": "thinking"}}, {}]
