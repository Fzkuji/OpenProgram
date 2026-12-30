"""What stays true of a conversation that follows another agent's, whatever happens to either."""
from __future__ import annotations

import contextlib
import json
import os
import random
import signal
import subprocess
import sys
import time
import traceback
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


def test_codex_rewind_after_openprogram_turn_migrates_thread_record_to_new_active_branch(
    store: SessionStore, tmp_path: Path,
) -> None:
    """When OpenProgram already ran a turn on a Codex thread (branch_A owns ``own_turns``)
    and Codex later rewinds onto a new path (causing ``bring`` + ``set_head`` to activate
    branch_B), ``harness_threads`` must migrate thread ownership to branch_B so the next
    OpenProgram turn resumes the same Codex thread instead of forking a second one."""
    from openprogram.runtime.harnesses import handoff

    codex = Codex(tmp_path / "codex")
    t1 = _turn("codex-t1", "first question", "first answer", 1)
    t2 = _turn("codex-t2", "second question", "second answer", 2)
    codex.thread("thread-rewind", [t1, t2], updated=1000)
    [created] = codex_sync.sync(home=codex.home, store=store, agent_id="main")
    session_id = created["session_id"]

    meta_before = store.get_session(session_id)
    branch_a = meta_before["active_branch_id"]
    head_before = meta_before["head_id"]
    assert branch_a and head_before

    # Simulate a turn run by OpenProgram on branch_A (which takes ownership of thread-rewind).
    store.append_message(session_id, {
        "id": "op_u3", "role": "user", "content": "continued in openprogram",
        "predecessor": head_before, "caller": "ROOT", "created_at": 1100,
    })
    store.append_message(session_id, {
        "id": "op_u3_reply", "role": "assistant", "content": "codex reply via openprogram",
        "predecessor": "op_u3", "caller": "ROOT", "created_at": 1101,
    })
    store.set_head(session_id, "op_u3_reply")
    write_record(store, session_id, "codex-harness", branch_a, {
        "thread_id": "thread-rewind",
        "seen": "op_u3_reply",
        "own_turns": ["codex-op-turn-3"],
        "at": time.time() + 1,
    })
    # Codex rollout also contains that OpenProgram turn before rewinding.
    t3_op = _turn("codex-op-turn-3", "continued in openprogram", "codex reply via openprogram", 3)
    codex.thread("thread-rewind", [t1, t2, t3_op], updated=1200)
    codex_sync.sync(home=codex.home, store=store, agent_id="main")

    # Now Codex Desktop rewinds back to turn 1 and takes a new turn (t2_alt).
    t2_alt = _turn("codex-t2-alt", "rewound question in codex", "rewound answer in codex", 4)
    codex.thread("thread-rewind", [t1, t2_alt], updated=2000)
    [synced] = codex_sync.sync(home=codex.home, store=store, agent_id="main")
    assert synced["status"] == "appended"

    meta_after = store.get_session(session_id)
    branch_b = meta_after["active_branch_id"]
    head_after = meta_after["head_id"]
    assert branch_b and branch_b != branch_a

    records = handoff.read_records(store, session_id, "codex-harness", "")
    assert records[branch_b]["thread_id"] == "thread-rewind"
    assert records[branch_b]["seen"] == head_after
    assert records[branch_b]["shared"] is False
    assert "codex-op-turn-3" in records[branch_b].get("own_turns", [])
    assert records[branch_a]["handed_over"] is True

    # Next turn on branch_B must RESUME thread-rewind instead of forking a brand-new thread.
    history_b = store.get_branch(session_id, head_after)
    plan = handoff.plan_thread(records, branch_b, history_b, "follow up in openprogram")
    assert plan.action == "resume"
    assert plan.thread_id == "thread-rewind"
    assert plan.missed == []

    # After branch_B is reset/compacted, _tip must fall back to last_node_id rather than
    # the abandoned handed_over branch_A record when Codex appends another turn.
    handoff.reset_branch(store, session_id, "codex-harness", branch_b)
    t3_alt = _turn("codex-t3-alt", "third question on rewound path", "third answer", 5)
    codex.thread("thread-rewind", [t1, t2_alt, t3_alt], updated=3000)
    [synced2] = codex_sync.sync(home=codex.home, store=store, agent_id="main")
    assert synced2["status"] == "appended" and synced2["turns_added"] == 1
    assert _shown(store, session_id)[-2:] == ["third question on rewound path", "third answer"]


def test_codex_paginated_rollout_rollover_continues_on_same_branch_without_splitting(
    store: SessionStore, tmp_path: Path,
) -> None:
    """Codex paginated threads (``history_mode='paginated'``) roll over into new segment files
    whose ``session_meta`` carries a non-null ``history_base`` and only contain turns from the
    rollover onward. Syncing the new segment must append seamlessly onto the existing branch
    instead of treating it as a rewind to ROOT, and ``list_candidates`` must deduplicate segments."""
    import sqlite3
    from openprogram.runtime.harnesses import handoff
    from openprogram.state.store.session.external_import import service

    codex = Codex(tmp_path / "codex")
    t1 = _turn("seg1-t1", "page 1 question 1", "page 1 answer 1", 1)
    t2 = _turn("seg1-t2", "page 1 question 2", "page 1 answer 2", 2)
    seg1 = codex.home / "sessions" / "2026" / "12" / "28" / "rollout-2026-12-28T03-10-21-thread-pag.jsonl"
    seg1.parent.mkdir(parents=True, exist_ok=True)
    seg1_records = [
        {"type": "session_meta", "timestamp": "2026-12-28T03:10:21Z",
         "payload": {"id": "thread-pag", "cwd": "/work/repo", "originator": "Codex Desktop",
                     "history_mode": "paginated", "history_base": None}},
        *t1, *t2,
    ]
    seg1.write_text("".join(json.dumps(r) + "\n" for r in seg1_records), encoding="utf-8")
    os.utime(seg1, (1000, 1000))
    with sqlite3.connect(codex.home / "state_5.sqlite") as con:
        con.execute(
            "INSERT OR REPLACE INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("thread-pag", str(seg1), "/work/repo", "ACL 2027 · 实验", "ACL 2027 · 实验",
             "gpt-test", "openai", 1000, 1_000_000, "vscode", "Codex Desktop", 0, 1),
        )

    [created] = codex_sync.sync(home=codex.home, store=store, agent_id="main")
    session_id = created["session_id"]
    branch_before = store.get_session(session_id)["active_branch_id"]
    assert _shown(store, session_id) == [
        "page 1 question 1", "page 1 answer 1", "page 1 question 2", "page 1 answer 2",
    ]

    # Codex rolls over to segment 2 with non-null history_base.
    t3 = _turn("seg2-t1", "page 2 question 1", "page 2 answer 1", 3)
    seg2 = codex.home / "sessions" / "2026" / "12" / "29" / "rollout-2026-12-29T06-57-21-thread-pag_seg2.jsonl"
    seg2.parent.mkdir(parents=True, exist_ok=True)
    seg2_records = [
        {"type": "session_meta", "timestamp": "2026-12-29T06:57:21Z",
         "payload": {"id": "thread-pag", "cwd": "/work/repo", "originator": "Codex Desktop",
                     "history_mode": "paginated",
                     "history_base": {"thread_id": "thread-pag", "end_ordinal_exclusive": 998, "end_byte_offset": 12345}}},
        *t3,
    ]
    seg2.write_text("".join(json.dumps(r) + "\n" for r in seg2_records), encoding="utf-8")
    os.utime(seg2, (2000, 2000))
    with sqlite3.connect(codex.home / "state_5.sqlite") as con:
        con.execute(
            "UPDATE threads SET rollout_path = ?, updated_at = ?, updated_at_ms = ? WHERE id = ?",
            (str(seg2), 2000, 2_000_000, "thread-pag"),
        )

    [synced] = codex_sync.sync(home=codex.home, store=store, agent_id="main")
    assert synced["status"] == "appended" and synced["turns_added"] == 1
    meta_after = store.get_session(session_id)
    assert meta_after["active_branch_id"] == branch_before
    assert _shown(store, session_id) == [
        "page 1 question 1", "page 1 answer 1",
        "page 1 question 2", "page 1 answer 2",
        "page 2 question 1", "page 2 answer 1",
    ]
    records = handoff.read_records(store, session_id, "codex-harness", "")
    plan = handoff.plan_thread(records, branch_before, store.get_branch(session_id, meta_after["head_id"]), "next")
    assert plan.action == "resume" and plan.thread_id == "thread-pag" and plan.missed == []

    # Candidate listing deduplicates the two segments into one candidate pointing at seg2.
    cands = service.list_candidates(["codex"], homes={"codex": codex.home}, store=store)
    pag_cands = [c for c in cands if c["source_id"] == "thread-pag"]
    assert len(pag_cands) == 1
    assert pag_cands[0]["path"] == str(seg2)


def test_external_sync_takes_over_hijacked_branch_and_protects_primary_title(
    store: SessionStore, tmp_path: Path,
) -> None:
    """End-to-end Legion regression: when an OpenProgram session's active branch was bound to a
    stray split-off Codex thread (``stray-latex``) while the primary external thread
    (``acl-exp``) continues appending onto the active branch:
    1. Syncing ``acl-exp`` takes back ``records[active_branch_id]`` so the next OpenProgram turn
       resumes ``acl-exp`` directly with zero missed history.
    2. Syncing the stray ``engine`` thread ``stray-latex`` must NOT overwrite the session title.
    """
    import sqlite3
    from openprogram.runtime.harnesses import handoff

    codex = Codex(tmp_path / "codex")
    t1 = _turn("acl-t1", "what dataset", "LongBench", 1)
    codex.thread("acl-exp", [t1], updated=1000)
    with sqlite3.connect(codex.db) as con:
        con.execute("UPDATE threads SET title = ?, name = ? WHERE id = ?", ("ACL 2027 · 实验", "ACL 2027 · 实验", "acl-exp"))
    [created] = codex_sync.sync(home=codex.home, store=store, agent_id="main")
    session_id = created["session_id"]
    meta = store.get_session(session_id)
    active_branch = meta["active_branch_id"]
    head_1 = meta["head_id"]
    assert meta["title"] == "ACL 2027 · 实验"

    # Simulate a stray split-off Codex thread spawned from OpenProgram on active_branch.
    store.append_message(session_id, {
        "id": "op_latex", "role": "user", "content": "我是让你吧latex文本发我",
        "predecessor": head_1, "caller": "ROOT", "created_at": 1100,
    })
    store.append_message(session_id, {
        "id": "op_latex_reply", "role": "assistant", "content": "latex源码",
        "predecessor": "op_latex", "caller": "ROOT", "created_at": 1101,
    })
    store.set_head(session_id, "op_latex_reply")
    write_record(store, session_id, "codex-harness", active_branch, {
        "thread_id": "stray-latex",
        "seen": "op_latex_reply",
        "own_turns": ["stray-t1"],
        "at": time.time(),
    })

    # Stray engine thread syncs back: must NOT overwrite the primary session title.
    s1 = _turn("stray-t1", "我是让你吧latex文本发我", "latex源码", 2)
    s2 = _turn("stray-t2", "autodl那边呢", "查了autodl", 3)
    codex.thread("stray-latex", [s1, s2], updated=1200)
    with sqlite3.connect(codex.db) as con:
        con.execute("UPDATE threads SET title = ?, name = ? WHERE id = ?", ("我是让你吧latex文本发我", "我是让你吧latex文本发我", "stray-latex"))
    codex_sync.sync(home=codex.home, store=store, agent_id="main")
    assert store.get_session(session_id)["title"] == "ACL 2027 · 实验"

    # User continues in the real Codex thread (acl-exp): sync appends onto active_branch and
    # MUST reclaim active_branch ownership from stray-latex.
    t2 = _turn("acl-t2", "optimize fig2", "done optimizing", 4)
    t3 = _turn("acl-t3", "run remaining experiments", "running now", 5)
    codex.thread("acl-exp", [t1, t2, t3], updated=2000)
    with sqlite3.connect(codex.db) as con:
        con.execute("UPDATE threads SET title = ?, name = ? WHERE id = ?", ("ACL 2027 · 实验", "ACL 2027 · 实验", "acl-exp"))
    codex_sync.sync(home=codex.home, store=store, agent_id="main")

    meta_after = store.get_session(session_id)
    assert meta_after["title"] == "ACL 2027 · 实验"
    records = handoff.read_records(store, session_id, "codex-harness", "")
    assert records[active_branch]["thread_id"] == "acl-exp"
    assert records[active_branch]["seen"] == meta_after["head_id"]
    assert any(lt["id"] == "stray-latex" for lt in records[active_branch].get("left_threads") or [])

    # Next OpenProgram turn resumes acl-exp directly with ZERO missed history.
    history = store.get_branch(session_id, meta_after["head_id"])
    plan = handoff.plan_thread(records, active_branch, history, "继续完成呀")
    assert plan.action == "resume"
    assert plan.thread_id == "acl-exp"
    assert plan.missed == []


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


def followers(kind: str, folder: Path) -> None:
    """One for each line it reads, from a process that has loaded the product, where a process can be forked."""
    for _ in sys.stdin:
        child = os.fork() if FORKS else 0
        if not child:
            print(os.getpid(), flush=True)
            try:
                follow_for_ever(kind, folder)
            finally:
                traceback.print_exc()
                sys.stderr.flush()
                os._exit(1)
        os.waitpid(child, 0)
        print("over", flush=True)


FORKS = hasattr(os, "fork")
SCRIPT = ("import sys; from pathlib import Path; from tests.component.store.session.test_import_following import followers; "
          "followers(sys.argv[1], Path(sys.argv[2]))")


class _Followers:
    def __init__(self, kind: str, folder: Path) -> None:
        self.command = [sys.executable, "-c", SCRIPT, kind, str(folder)]
        self.process: subprocess.Popen[str] | None = None
        self.pid = 0

    def start(self) -> None:
        if self.process is None:
            env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1", "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES"}
            self.process = subprocess.Popen(self.command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, text=True)
        assert self.process.stdin is not None
        self.process.stdin.write("\n")
        self.process.stdin.flush()
        self.pid = int(self.line())
        assert self.line() == "follows\n", self.failure()

    def line(self) -> str:
        assert self.process is not None and self.process.stdout is not None
        return self.process.stdout.readline()

    def kill(self) -> None:
        assert self.process is not None
        if not FORKS:
            self.close()
            return
        os.kill(self.pid, signal.SIGKILL)
        while (line := self.line()) != "over\n":
            assert line, self.failure()
        self.pid = 0

    def close(self) -> None:
        if self.process is not None:
            self.failure()

    def failure(self) -> str:
        """What the process said before it was ended here."""
        assert self.process is not None
        process, self.process = self.process, None
        process.kill()
        if FORKS and self.pid:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, signal.SIGKILL)
        return process.communicate()[1][-3000:]


def _killed_again_and_again(kind: str, folder: Path, times: int, most: int) -> int:
    """Whether every call is here once and in its order after each kill; how many there were."""
    chance, count = random.Random(11), 0
    with contextlib.closing(_Followers(kind, folder)) as followers:
        for _ in range(times):
            followers.start()
            for _step in range(3 + chance.randint(0, most)):
                began = time.monotonic()
                assert followers.line() == "step\n", followers.failure()
            time.sleep(chance.uniform(0.0, time.monotonic() - began))       # anywhere in the step after that
            followers.kill()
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
    assert _killed_again_and_again(kind, tmp_path, 4, 10) > 10


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["Claude", "Codex"])
def test_a_follower_killed_forty_times(kind: str, tmp_path: Path) -> None:
    assert _killed_again_and_again(kind, tmp_path, 40, 30) > 500
