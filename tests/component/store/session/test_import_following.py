"""What stays true of a conversation that follows another agent's, whatever happens to either."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from openprogram.runtime.harnesses.handoff import write_record
from openprogram.state.store import SessionStore
from openprogram.state.store.catalog.removal import purge
from openprogram.state.store.session.external_import import codex_sync
from openprogram.state.store.session.external_import.model import CODEX, CURSOR, ExternalSession, ToolBlock, Turn
from tests.component.store.session.test_codex_sync import Codex, _turn
from tests.component.store.session.test_import_costs import Claude, Following
from tests.component.store.session.test_import_costs import Codex as Rollout
from tests.support.conversation_record import raw
from tests.support.sources import bring_in, entry_of

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def store(tmp_path: Path):
    made = SessionStore(tmp_path / "sessions")
    yield made
    made.close()


def _session(*turns: Turn) -> ExternalSession:
    return ExternalSession(agent=CURSOR, source_id="one", path=Path("/work/one.db"), title="one", turns=list(turns))


def _asked(number: int, answer: str = "", **more: Any) -> Turn:
    return Turn(user_text=f"question {number}", timestamp=100.0 + number, ended_at=100.5 + number, model="m",
                blocks=more.pop("blocks", None) or [{"type": "text", "text": answer or f"answer {number}"}], **more)


def _shown(store: SessionStore, session_id: str) -> list[str]:
    return [message["content"] for message in store.get_branch(session_id) if message["role"] in ("user", "assistant")]


def _heads(store: SessionStore, session_id: str) -> set[str]:
    return {branch["head_msg_id"] for branch in store.list_branches(session_id)}


# -- A source that is corrected, and one that takes another path ----------------------------


def test_a_last_turn_that_is_rewritten_a_hundred_times_stays_one_turn(store: SessionStore) -> None:
    [row] = bring_in(store, _session(_asked(0), _asked(1, "draft")), at=1.0)
    session_id = row["session_id"]
    nodes = len(store.get_nodes(session_id))
    for n in range(100):
        blocks = [{"type": "text", "text": f"version {n}"},
                  ToolBlock(call_id="c", name="Bash", arguments={"command": f"make {n}"}, result=f"made {n}")]
        [row] = bring_in(store, _session(_asked(0), _asked(1, blocks=blocks[:1 + n % 2])), at=2.0 + n, running=n % 3 == 0)
        assert row["session_id"] == session_id
    assert len(store.list_branches(session_id)) == 1
    assert _shown(store, session_id) == ["question 0", "answer 0", "question 1", "version 99"]
    reply = store.get_branch(session_id)[-1]
    [_text, tool] = json.loads(reply["extra"])["blocks"]
    assert (json.loads(tool["input"]), tool["result"]) == ({"command": "make 99"}, "made 99")
    left = raw(store._session_dir(session_id))
    assert b"version 98" not in left and b"made 97" not in left and b"draft" not in left
    assert nodes < len(store.get_nodes(session_id)) < nodes + 60


def test_a_source_that_was_rewound_and_goes_on_makes_one_new_branch(store: SessionStore) -> None:
    [row] = bring_in(store, _session(*(_asked(n) for n in range(4))), at=1.0)
    session_id = row["session_id"]
    [head] = _heads(store, session_id)

    # Rewound, and nothing said yet: what is here stays.
    assert not [row for row in bring_in(store, _session(_asked(0), _asked(1)), at=2.0) if row["turns_added"]]
    assert _heads(store, session_id) == {head}

    other = [_asked(0), _asked(1), _asked(7), _asked(8)]
    for count in (3, 4, 4):
        bring_in(store, _session(*other[:count]), at=2.0 + count)
    heads = _heads(store, session_id)
    assert len(heads) == 2 and head in heads
    assert _shown(store, session_id) == [text for n in (0, 1, 7, 8) for text in (f"question {n}", f"answer {n}")]
    # The turns both have are here once.
    assert len([node for node in store.get_nodes(session_id) if node.role == "user" and node.output]) == 6


def test_a_result_that_came_late_is_put_where_its_call_is(store: SessionStore) -> None:
    def asked(result: str | None) -> Turn:
        return _asked(0, blocks=[ToolBlock(call_id="c", name="Bash", arguments={"command": "make"}, result=result),
                                 {"type": "text", "text": "it runs"}])

    [row] = bring_in(store, _session(asked(None), _asked(1)), at=1.0)
    before = store.get_nodes(row["session_id"])
    [late] = bring_in(store, _session(asked("made"), _asked(1), _asked(2)), at=2.0)
    assert (late["status"], late["session_id"]) == ("appended", row["session_id"])
    after = store.get_nodes(row["session_id"])
    assert [node.id for node in after][:len(before)] == [node.id for node in before]
    assert [node.output for node in after if node.role == "code"] == ["made"]
    assert len(store.list_branches(row["session_id"])) == 1


@pytest.mark.parametrize("named", [True, False], ids=["with ids", "without"])
@pytest.mark.parametrize("at", [0, 2])
def test_a_text_removed_from_its_source_is_in_no_file_afterwards(store: SessionStore, at: int, named: bool) -> None:
    word = "the-word-that-was-taken-out-" * 3
    said = [_asked(n) for n in range(3)]
    said[at] = _asked(at, blocks=[
        {"type": "text", "text": f"it is {word}"},
        ToolBlock(call_id="c", name="Bash", arguments={"command": f"echo {word}"}, result=word), {"type": "text", "text": "done"}])
    said[at].user_text = f"question {word}"
    if named:
        for n, turn in enumerate(said):
            turn.message_id = f"m{n}"
    [row] = bring_in(store, _session(*said), at=1.0)
    folder = store._session_dir(row["session_id"])
    assert word.encode() in raw(folder)

    said[at] = _asked(at, blocks=[
        {"type": "text", "text": "it is [removed]"},
        ToolBlock(call_id="c", name="Bash", arguments={"command": "echo"}, result="[removed]"), {"type": "text", "text": "done"}],
        message_id=said[at].message_id)
    said[at].user_text = "question [removed]"
    bring_in(store, _session(*said, _asked(3)), at=2.0)
    asked, answered = _shown(store, row["session_id"])[2 * at:2 * at + 2]
    assert asked == "question [removed]" and "it is [removed]" in answered
    assert len(store.list_branches(row["session_id"])) == 1
    assert word.encode() not in raw(folder)
    store.close()
    for path in store.conversations_path.rglob("*"):
        assert not path.is_file() or word.encode() not in path.read_bytes(), path


# -- What the owner deleted ------------------------------------------------------------------


@pytest.mark.parametrize("named, timed", [(True, True), (False, True), (True, False)], ids=["ids", "times", "neither time"])
@pytest.mark.parametrize("at", [1, 2])
@pytest.mark.parametrize("gone", [("question",), ("answer",), ("question", "answer")], ids="+".join)
def test_a_purged_message_does_not_come_back_when_every_turn_is_compared(
        store: SessionStore, gone: tuple[str, ...], at: int, named: bool, timed: bool) -> None:
    def said(count: int, first: str = "") -> ExternalSession:
        turns = [_asked(n, first if n == 0 else "") for n in range(count)]
        for n, turn in enumerate(turns):
            turn.message_id = f"m{n}" if named else None
            turn.timestamp = turn.timestamp if timed else None
        return _session(*turns)

    [row] = bring_in(store, said(3), at=1.0)
    session_id = row["session_id"]
    ids = {node.output: node.id for node in store.get_nodes(session_id) if node.role in ("user", "llm")}
    words = [f"{word} {at}" for word in gone]
    assert purge(store._open(session_id)[0].record, [ids[word] for word in words])

    # The source corrects its first turn, so all of it is read again, and then goes on.
    bring_in(store, said(3, "corrected"), at=2.0)
    bring_in(store, said(4, "corrected"), at=3.0)
    told = raw(store._session_dir(session_id))
    assert not [word for word in words if word.encode() in told]
    whole = [f"{word} {n}" for n in range(4) for word in ("question", "answer")]
    assert _shown(store, session_id) == ["corrected" if text == "answer 0" else text for text in whole if text not in words]


def test_a_deleted_conversation_that_ran_in_a_codex_thread_does_not_come_back_from_it(store: SessionStore, tmp_path: Path) -> None:
    codex = Codex(tmp_path / "codex")
    store.create_session("native", "main", title="native")
    write_record(store, "native", "codex-harness", "main", {"thread_id": "thread", "seen": None, "at": 1})
    codex.thread("thread", [_turn("t1", "asked here", "answered", 1)])
    store.delete_session("native")
    assert entry_of(store, CODEX, "thread")["deleted"] is True

    def sync() -> list[dict[str, Any]]:
        return codex_sync.sync(home=codex.home, store=store, agent_id="main")

    assert sync() == [] and store.list_sessions(limit=5, include_archived=True) == []
    codex.thread("thread", [_turn("t1", "asked here", "answered", 1), _turn("t2", "asked there", "answered", 2)], updated=2000)
    assert sync() == [] and store.list_sessions(limit=5, include_archived=True) == []
    # Also when the list of sources was lost: the mark of the deletion names them.
    store.close()
    for path in store.conversations_path.glob("catalog*"):
        path.unlink()
    again = SessionStore(tmp_path / "sessions")
    assert codex_sync.sync(home=codex.home, store=again, agent_id="main") == []
    assert again.list_sessions(limit=5, include_archived=True) == []
    again.close()


# -- Killed at any moment ----------------------------------------------------------------------


def follow_for_ever(kind: str, folder: Path) -> None:
    """Goes on with the source where the process before was ended: a call more, and its result, each time."""
    source = {"Claude": Claude, "Codex": Rollout}[kind](folder)
    following = Following(SessionStore(folder / "sessions"), source)
    print("follows", flush=True)
    while True:
        source.add(1)
        following.step()
        print("step", flush=True)


SCRIPT = ("import sys; from pathlib import Path; from tests.component.store.session.test_import_following import follow_for_ever; "
          "follow_for_ever(sys.argv[1], Path(sys.argv[2]))")


def _killed_again_and_again(kind: str, folder: Path, times: int, longest: float) -> int:
    """Whether every call is here once and in its order after each kill; how many there were."""
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    chance, count = random.Random(11), 0
    for _ in range(times):
        with subprocess.Popen([sys.executable, "-c", SCRIPT, kind, str(folder)], env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            assert process.stdout is not None and process.stderr is not None
            line, until = process.stdout.readline(), time.monotonic() + chance.uniform(0.0, longest)
            for _step in range(3):      # so that a machine whose disk is busy gets on as well
                line = line and process.stdout.readline()
            while line and time.monotonic() < until:
                line = process.stdout.readline()
            time.sleep(chance.uniform(0.0, 0.01))       # anywhere in the step after that
            process.kill()
            process.stdout.read()       # on Windows python.exe is a launcher, whose child ends a moment later
            assert line, process.stderr.read()[-3000:]
        store = SessionStore(folder / "sessions")
        source = {"Claude": Claude, "Codex": Rollout}[kind](folder)
        following = Following(store, source)
        if source.calls:
            following.step()
            nodes = [node for node in store.get_nodes(following.session_id) if node.role == "code"]
            assert [json.loads(node.input)["command"] for node in nodes] == [f"make part-{n}" for n in range(source.calls)]
            blocks = json.loads(store.get_branch(following.session_id)[-1]["extra"])["blocks"]
            assert [block["tool_call_id"] for block in blocks] == [f"t{n}" for n in range(source.calls)]
            assert len(store.list_branches(following.session_id)) == 1
        assert source.calls >= count
        count = source.calls
        store.close()
    return count


@pytest.mark.parametrize("kind", ["Claude", "Codex"])
def test_a_follower_killed_at_any_moment_leaves_no_gap_and_writes_nothing_twice(kind: str, tmp_path: Path) -> None:
    assert _killed_again_and_again(kind, tmp_path, 4, 0.3) > 10


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["Claude", "Codex"])
def test_a_follower_killed_for_a_minute(kind: str, tmp_path: Path) -> None:
    assert _killed_again_and_again(kind, tmp_path, 40, 1.0) > 500
