"""The files an outside agent changes in its turn are recorded, listed and put back by a rewind.

Each agent is its stand-in; what it does to the files are programs it runs."""
from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.runtime.harnesses.execution import external_turn
from openprogram.state.store.snapshot import project_snapshots
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, helpers
from tests.support.bound_project import bind_project
from tests.unit.dag.test_rewind_modes import _append

from .test_antigravity_agy import agy_cli  # noqa: F401 - fixture
from .test_claude_code_engine import claude  # noqa: F401 - fixture
from .test_codex_engine import codex  # noqa: F401 - fixture
from .test_cursor_engine import cursor_agent  # noqa: F401 - fixture
from .test_deepseek_engine import dsh  # noqa: F401 - fixture
from .test_gemini_cli_engine import gemini  # noqa: F401 - fixture
from .test_hermes_engine import hermes  # noqa: F401 - fixture

CHUNK = {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Done."}}}
SAID = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}}
#: Each agent: its fixture, a model, and a turn of its stand-in that runs some programs.
AGENTS = {
    "claude": ("claude-code-harness/sonnet", lambda steps: steps),
    "codex": ("codex-harness/gpt-fake", lambda steps: steps),
    "cursor_agent": ("cursor-harness/auto", lambda steps: [*steps, SAID]),
    "gemini": ("gemini-cli-harness/gemini-2.5-pro", lambda steps: [*steps, CHUNK]),
    "agy_cli": ("antigravity-harness/gemini-3-pro", lambda steps: {"steps": steps, "envelope": {"response": "Done."}}),
    "hermes": ("hermes-harness/nous:hermes-4-405b", lambda steps: [*steps, CHUNK]),
    "dsh": ("deepseek-harness/deepseek-official:deepseek-pro", lambda steps: [*steps, CHUNK]),
}


def _python(source: str) -> dict:
    return {"run": [sys.executable, "-c", source]}


def _bind(fake, monkeypatch, tmp_path) -> SimpleNamespace:
    """Make the folder the agent works in the conversation's project."""
    from openprogram.state.store.session.session_store import shared

    monkeypatch.setattr(shared, "_default_store", fake.sessions, raising=False)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    bind_project(monkeypatch, fake.workdir)
    _append(fake.sessions, "s1", "ROOT", "user", None, display="root")
    if hasattr(fake, "sign_in"):
        fake.sign_in()
    return fake


@pytest.fixture(params=AGENTS)
def agent(request, monkeypatch, tmp_path):
    fake = _bind(request.getfixturevalue(request.param), monkeypatch, tmp_path)
    fake.name = request.param
    fake.model, turn = AGENTS[request.param]
    script = fake.script
    fake.script = lambda *turns: script([turn(list(steps)) for steps in turns])
    return fake


@contextmanager
def _turn(fake, user, reply, before):
    """One prompt and its reply, with the records of the turn bound as the dispatcher binds them."""
    _append(fake.sessions, "s1", user, "user", before)
    helpers.capture_prompt_checkpoint(fake.sessions, "s1", user, reply)
    token = helpers._checkpoint_owner.set((SimpleNamespace(store=fake.sessions, session_id="s1"), reply))
    try:
        yield
    finally:
        helpers._checkpoint_owner.reset(token)
        _append(fake.sessions, "s1", reply, "assistant", user)
        fake.sessions.set_head("s1", reply)


def _run(fake, user="u1", reply="a1", before="ROOT", *, cancel=None):
    req = SimpleNamespace(
        session_id="s1", user_msg_id=user, user_text="go", model_override=fake.model, permission_mode="bypass",
        thinking_effort=None, attachments=None, branch_id=None, agent_id="main", source="web")
    with _turn(fake, user, reply, before):
        return external_turn(req).run_turn(
            req=req, history=[], on_event=lambda _frame: None, cancel_event=cancel or threading.Event(),
            assistant_msg_id=reply, ordered_blocks_out=[], execution_context=None)


def _put(folder, files):
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _files(folder):
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def _rewind_all(user="u1", mode="code"):
    paths = [row["path"] for row in plan_rewind("s1", user)["observed"]]
    plan = plan_rewind("s1", user, mode=mode, restore_observed=paths)
    assert plan["status"] == "ready", plan
    result = rewind_to("s1", user, mode=mode, restore_observed=paths,
                       idempotency_key=plan["idempotency_key"], expected_plan_hash=plan["plan_hash"])
    assert result["status"] == "committed", result
    return plan


def _changed(fake, reply="a1"):
    rows = CheckpointStore(fake.sessions._session_dir("s1")).list_file_history(reply)
    return {os.path.basename(row["path"]): row["operation"] for row in rows}


def test_what_the_agent_changed_is_listed_and_put_back(agent):
    big = os.urandom(700_000)
    earlier = {"kept.txt": b"k\r\n", "edited.txt": b"one\r\ntwo\r\n", "model.bin": big, "docs/gone.md": b"# gone\n"}
    _put(agent.workdir, earlier)
    at = lambda name: str(agent.workdir / name)
    agent.script([
        _python(f"open({at('edited.txt')!r}, 'wb').write(b'three'); open({at('model.bin')!r}, 'wb').write(b'x')"),
        _python(f"import os; os.remove({at('docs/gone.md')!r}); open({at('new.txt')!r}, 'wb').write(b'n')"),
    ])
    _run(agent)
    assert _files(agent.workdir) == {
        "kept.txt": b"k\r\n", "edited.txt": b"three", "model.bin": b"x", "new.txt": b"n"}
    assert _changed(agent) == {"edited.txt": "modify", "model.bin": "modify", "gone.md": "delete", "new.txt": "create"}
    _rewind_all()
    assert _files(agent.workdir) == earlier


def _until(happened, seconds=20.0):
    end = time.monotonic() + seconds
    while not happened():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.02)


#: How each stand-in waits for a Stop, and how it fails.
WAITS = {
    "claude": {"wait_interrupt": True}, "codex": {"wait_for": "turn/interrupt"}, "cursor_agent": {"sleep": 20},
    "gemini": {"wait_cancel": True}, "agy_cli": {"run": [sys.executable, "-c", "import time; time.sleep(20)"]},
    "hermes": {"wait_cancel": True}, "dsh": {"wait_cancel": True},
}
FAILS = {
    "claude": {"fail": "it broke"}, "codex": {"exit": 3}, "cursor_agent": {"exit": 1, "stderr": "it broke"},
    "gemini": {"error": "it broke"}, "agy_cli": {"run": [sys.executable, "-c", "raise SystemExit(1)"]},
    "hermes": {"error": "it broke"}, "dsh": {"error": "it broke"},
}


def _deletes(path):
    return _python(f"import os; os.remove({str(path)!r})")


def test_a_stopped_turn_is_recorded(agent):
    _put(agent.workdir, {"a.txt": b"a"})
    agent.script([_deletes(agent.workdir / "a.txt"), WAITS[agent.name]])
    cancel = threading.Event()

    def stop():
        _until(lambda: not (agent.workdir / "a.txt").exists())
        time.sleep(0.1)
        cancel.set()

    threading.Thread(target=stop, daemon=True).start()
    _run(agent, cancel=cancel)
    assert _changed(agent) == {"a.txt": "delete"}
    _rewind_all()
    assert _files(agent.workdir) == {"a.txt": b"a"}


def test_a_failed_turn_is_recorded(agent):
    _put(agent.workdir, {"a.txt": b"a"})
    agent.script([_deletes(agent.workdir / "a.txt"), FAILS[agent.name]])
    with pytest.raises(Exception):  # noqa: B017 - each engine says it its own way
        _run(agent)
    assert _changed(agent) == {"a.txt": "delete"}
    _rewind_all()
    assert _files(agent.workdir) == {"a.txt": b"a"}


@pytest.fixture
def one(claude, monkeypatch, tmp_path):  # noqa: F811
    """A conversation with Claude Code, for what does not depend on the agent."""
    fake = _bind(claude, monkeypatch, tmp_path)
    fake.model = AGENTS["claude"][0]
    return fake


def test_a_turn_that_changed_nothing_records_nothing(one):
    _put(one.workdir, {"a.txt": b"a"})
    one.script([[]])
    _run(one)
    assert _changed(one) == {} and plan_rewind("s1", "u1")["observed"] == []


def test_two_turns_go_back_one_by_one(one):
    path = one.workdir / "a.txt"
    _put(one.workdir, {"a.txt": b"0"})
    one.script([[_python(f"open({str(path)!r}, 'wb').write(b'{n}')")] for n in (1, 2)])
    _run(one)
    _run(one, "u2", "a2", "a1")
    _rewind_all("u2", "code_and_conversation")
    assert path.read_bytes() == b"1"
    _rewind_all("u1")
    assert path.read_bytes() == b"0"


def test_a_command_of_another_conversation_is_in_both_and_each_names_the_other(one):
    _put(one.workdir, {"a.txt": b"a", "b.txt": b"b"})
    here = one.workdir.parent
    said = here / "said"
    wait = _python(f"import os, time\nwhile not os.path.exists({str(said)!r}): time.sleep(0.02)")
    one.script([[_deletes(one.workdir / "a.txt"), wait]])
    one.sessions.create_session("s2", "main")
    _append(one.sessions, "s2", "R", "user", None, display="root")

    def other():
        _until(lambda: not (one.workdir / "a.txt").exists())
        token = helpers._checkpoint_owner.set((SimpleNamespace(store=one.sessions, session_id="s2"), "b1"))
        try:
            before = helpers.prepare_bash_checkpoint(str(one.workdir))
            (one.workdir / "b.txt").unlink()
            helpers.record_bash_mutations(str(one.workdir), before)
        finally:
            helpers._checkpoint_owner.reset(token)
            said.write_bytes(b"")

    beside = threading.Thread(target=other)
    beside.start()
    _run(one)
    beside.join()
    rows = {(sid, os.path.basename(row["path"])): row.get("beside")
            for sid, reply in (("s1", "a1"), ("s2", "b1"))
            for row in CheckpointStore(one.sessions._session_dir(sid)).list_file_history(reply)}
    assert rows == {("s1", "a.txt"): ["s2"], ("s1", "b.txt"): ["s2"], ("s2", "b.txt"): ["s1"]}


def test_without_a_project_the_scan_covers_the_turn_with_its_limits(one, monkeypatch):
    bind_project(monkeypatch, one.workdir).is_default = True
    earlier = {"small.txt": b"small", "big.bin": b"b" * 600_000}
    _put(one.workdir, earlier)
    one.script([[_deletes(one.workdir / name) for name in earlier]])
    _run(one)
    actions = {os.path.basename(row["path"]): row["action"] for row in plan_rewind("s1", "u1")["observed"]}
    assert actions == {"small.txt": "restore", "big.bin": "skip"}


def test_a_folder_on_another_computer_is_left_alone(one, monkeypatch):
    from openprogram.runtime.harnesses import turn_files

    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
                        lambda *_a, **_k: {"workdir": "/home/someone/on/another/computer"})
    monkeypatch.setattr(helpers, "prepare_bash_checkpoint", lambda *_a, **_k: pytest.fail("read here"))
    with turn_files.recorded(SimpleNamespace(session_id="s1"), "claude-code-harness", lambda: False):
        turn_files.ready("/home/someone/on/another/computer")


def test_a_thread_that_goes_on_in_its_own_folder_is_recorded_there(one, tmp_path):
    from openprogram.runtime.harnesses import turn_files

    other = tmp_path / "other"
    _put(other, {"a.txt": b"a"})
    with _turn(one, "u1", "a1", "ROOT"):
        with turn_files.recorded(SimpleNamespace(session_id="s1"), "claude-code-harness", lambda: False):
            turn_files.ready(str(other))
            (other / "a.txt").unlink()
    assert _changed(one) == {"a.txt": "delete"}


def test_what_the_agent_left_running_does_later_is_recorded(one, monkeypatch):
    from openprogram.runtime.harnesses import turn_files

    _put(one.workdir, {"a.txt": b"a", "b.txt": b"b", "c.txt": b"c"})
    with _turn(one, "u1", "a1", "ROOT"):
        with turn_files.recorded(SimpleNamespace(session_id="s1"), "codex-harness", lambda: False):
            turn_files.ready(None)
            (one.workdir / "a.txt").unlink()
            turn_files.goes_on()
    assert _changed(one) == {"a.txt": "delete"}
    (one.workdir / "b.txt").unlink()
    assert {os.path.basename(row["path"]) for row in plan_rewind("s1", "u1")["observed"]} == {"a.txt", "b.txt"}
    # The next turn ends that: what is changed then is not the earlier turn's.
    assert helpers.record_left_running("s1", last=True) == []
    (one.workdir / "c.txt").unlink()
    assert {os.path.basename(row["path"]) for row in plan_rewind("s1", "u1")["observed"]} == {"a.txt", "b.txt"}
    _rewind_all()
    assert _files(one.workdir) == {"a.txt": b"a", "b.txt": b"b"}


def test_work_that_ends_after_a_stop_is_recorded_without_another_turn(one, monkeypatch):
    from openprogram.runtime.harnesses import turn_files

    monkeypatch.setattr(turn_files, "STOPPED_SECONDS", 0.5)
    _put(one.workdir, {"a.txt": b"a", "b.txt": b"b"})
    with _turn(one, "u1", "a1", "ROOT"):
        with turn_files.recorded(SimpleNamespace(session_id="s1"), "antigravity-harness", lambda: True):
            turn_files.ready(None)
            turn_files.goes_on()
    (one.workdir / "a.txt").unlink()
    _until(lambda: _changed(one) == {"a.txt": "delete"})
    _until(lambda: not project_snapshots.left_running("s1"))
    (one.workdir / "b.txt").unlink()
    assert helpers.record_left_running("s1") == [] and _changed(one) == {"a.txt": "delete"}


def test_a_command_codex_keeps_in_its_background_is_recorded(codex, monkeypatch, tmp_path):  # noqa: F811
    fake = _bind(codex, monkeypatch, tmp_path)
    fake.model = AGENTS["codex"][0]
    _put(fake.workdir, {"a.txt": b"a"})
    started = {"send": {"method": "item/started", "params": {"item": {
        "type": "commandExecution", "id": "c1", "command": "watch", "cwd": str(fake.workdir), "status": "inProgress"}}}}
    fake.script([[started]])
    _run(fake)
    assert _changed(fake) == {}
    (fake.workdir / "a.txt").unlink()
    _rewind_all()
    assert _files(fake.workdir) == {"a.txt": b"a"}


def test_a_turn_whose_worker_ended_is_recorded_afterwards(one):
    _put(one.workdir, {"a.txt": b"a"})
    with _turn(one, "u1", "a1", "ROOT"):
        state = helpers.prepare_bash_checkpoint(str(one.workdir), tool="claude-code-harness", wait=5)
        assert project_snapshots.left_running("s1") == []
        (one.workdir / "a.txt").unlink()
    project_snapshots._live.discard(state["snapshot"].mark.name)  # Nothing in this process runs it any more.
    assert helpers.record_left_running("s1") == ["a1"]
    assert _changed(one) == {"a.txt": "delete"} and project_snapshots.left_running("s1") == []
    _rewind_all()
    assert _files(one.workdir) == {"a.txt": b"a"}


def test_a_long_first_copy_does_not_hold_the_turn_up_and_is_used(one, monkeypatch):
    """The scan has what changed until the copy was complete, and the copy what changed after."""
    from openprogram.runtime.harnesses import turn_files
    from openprogram.state.store.snapshot.project_snapshots.store import ProjectSnapshots

    earlier = {"early.txt": b"early", "early.bin": b"b" * 600_000, **{f"data/{n}.txt": b"%d" % n for n in range(100)}}
    _put(one.workdir, earlier)
    listed, go_on = threading.Event(), threading.Event()
    whole = ProjectSnapshots._start_from_checkout

    def slow(self):
        listed.set()
        assert go_on.wait(30)
        return whole(self)

    monkeypatch.setattr(ProjectSnapshots, "_start_from_checkout", slow)
    monkeypatch.setattr(turn_files, "FIRST_COPY_SECONDS", 0.2)
    with _turn(one, "u1", "a1", "ROOT"):
        with turn_files.recorded(SimpleNamespace(session_id="s1"), "claude-code-harness", lambda: False):
            turn_files.ready(str(one.workdir))
            assert listed.wait(30)
            assert not project_snapshots.open_store(one.workdir).complete()
            (one.workdir / "early.txt").unlink()
            (one.workdir / "early.bin").unlink()
            go_on.set()
            _until(lambda: project_snapshots.retention.read_running(project_snapshots.open_store(one.workdir).folder))
            for name in earlier:
                if name.startswith("data/"):
                    (one.workdir / name).unlink()
    assert len(_changed(one)) == 101
    plan = _rewind_all()
    assert {os.path.basename(row["path"]) for row in plan["observed"] if row["action"] == "skip"} == {"early.bin"}
    assert _files(one.workdir) == {name: content for name, content in earlier.items() if name != "early.bin"}
