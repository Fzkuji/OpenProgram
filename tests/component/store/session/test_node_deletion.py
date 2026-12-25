"""Deleting single DAG nodes: splice, ownership, undo."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from openprogram.state.store.session.nodes import Call, ROLE_CODE
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.record import Purged
from openprogram.state.store.record.export import lines
from openprogram.state.store import SessionStore
from openprogram.operations.utility_host import upkeep
from openprogram.runtime.context.compaction.persistence import default_persister
from openprogram.state.store.session.session_store.node_deletion import NodeDeletionError, UNDO_FOR
from tests.support.conversations import writes_since


@pytest.fixture
def db(tmp_path: Path) -> SessionStore:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", agent_id="a")
    return store


def _msg(db, mid, role="user", parent=None):
    db.append_message("s1", {
        "id": mid, "role": role, "content": mid,
        "predecessor": parent, "timestamp": time.time(),
    })


def _chain(db):
    # u1 → a1 (calls c1) → u2 → a2 (calls c2) → u3 → a3
    _msg(db, "u1")
    _msg(db, "a1", "assistant", "u1")
    _msg(db, "u2", parent="a1")
    _msg(db, "a2", "assistant", "u2")
    _msg(db, "u3", parent="a2")
    _msg(db, "a3", "assistant", "u3")
    shim = SessionNodeWriter(db, "s1")
    for cid, owner in (("c1", "a1"), ("c2", "a2")):
        shim.append(Call(id=cid, role=ROLE_CODE, name="bash", caller=owner,
                         output="ok", metadata={"tool_call_id": cid}))
    db.set_head("s1", "a3")


def _ids(db):
    return [m["id"] for m in db.get_branch("s1")]


def test_deleting_a_mid_turn_splices_what_followed(db):
    _chain(db)
    journal = db.delete_nodes("s1", ["u2", "a2"])
    assert _ids(db) == ["u1", "a1", "u3", "a3"]
    # a2's tool call is its own work and goes with it; a1's stays.
    assert set(journal["deleted"]) == {"u2", "a2", "c2"}
    assert db.message_exists("s1", "c1") and not db.message_exists("s1", "c2")
    assert journal["reparented"] == [{"id": "u3", "old": "a2", "new": "a1"}]


def test_deleting_a_single_node_is_allowed(db):
    _chain(db)
    db.delete_nodes("s1", ["u2"])
    assert _ids(db) == ["u1", "a1", "a2", "u3", "a3"]
    db.delete_nodes("s1", ["c1"])
    assert not db.message_exists("s1", "c1") and db.message_exists("s1", "a1")


def test_deleting_head_moves_it_to_the_survivor_above(db):
    _chain(db)
    db.set_branch_name("s1", "a3", "mine")
    db.delete_nodes("s1", ["a3"])
    assert db.get_session("s1")["head_id"] == "u3"
    assert db.get_branch_meta("s1", "u3")["name"] == "mine"


def test_undo_puts_everything_back(db):
    _chain(db)
    db.set_branch_name("s1", "a3", "mine")
    before = _ids(db)
    journal = db.delete_nodes("s1", ["u2", "a2", "a3"])
    db.restore_deleted_nodes("s1", journal["op_id"])
    assert _ids(db) == before
    assert db.get_session("s1")["head_id"] == "a3"
    assert db.message_exists("s1", "c2")
    assert db.get_branch_meta("s1", "a3")["name"] == "mine"
    assert db.get_branch_meta("s1", "u3") == {}
    with pytest.raises(NodeDeletionError):
        db.restore_deleted_nodes("s1", journal["op_id"])


def test_a_deletion_is_one_change_and_leaves_no_file(db):
    """The nodes, HEAD, the branches and what undoes them are written together or not at all."""
    _chain(db)
    record = db._open("s1")[0]
    files, before = sorted(path.name for path in db._session_dir("s1").iterdir()), record.stamp()
    journal = db.delete_nodes("s1", ["u2"])
    assert writes_since(record, before) == 1
    assert sorted(path.name for path in db._session_dir("s1").iterdir()) == files
    assert "u2" in journal["deleted"]


def test_structure_nodes_refuse(db):
    _chain(db)
    with pytest.raises(NodeDeletionError):
        db.delete_nodes("s1", ["ghost"])
    root = db.spawn_branch("s1", "c1", source="agent_spawn", prompt="go",
                           register_head=False)
    with pytest.raises(NodeDeletionError):
        db.delete_nodes("s1", [root])
    # Deleting the call that spawned the agent takes the agent branch too.
    _msg(db, "ag1", "assistant", root)
    journal = db.delete_nodes("s1", ["c1"])
    assert {"c1", root, "ag1"} <= set(journal["deleted"])


def test_the_same_request_again_deletes_nothing_more(db):
    _chain(db)
    first = db.delete_nodes("s1", ["u2"], idempotency_key="k")
    _msg(db, "u4", parent="a3")
    again = SessionStore(db.root_path).delete_nodes("s1", ["u2"], idempotency_key="k")
    assert again == {**first, "replayed": True} and again["op_id"] == "k"
    db.restore_deleted_nodes("s1", "k")
    assert db.delete_nodes("s1", ["u2"], idempotency_key="k")["deleted"] == [] and "u2" in _ids(db)


def test_undo_works_for_a_day(db, monkeypatch):
    _chain(db)
    op_id = db.delete_nodes("s1", ["u2"])["op_id"]
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + UNDO_FOR + 60)
    with pytest.raises(NodeDeletionError):
        db.restore_deleted_nodes("s1", op_id)
    monkeypatch.setattr(time, "time", lambda: now() + UNDO_FOR - 60)
    db.restore_deleted_nodes("s1", op_id)
    assert _ids(db) == ["u1", "a1", "u2", "a2", "u3", "a3"]


def _a_day_later(db, monkeypatch):
    """What the bulk process does with it."""
    now = upkeep._now
    monkeypatch.setattr(upkeep, "_now", lambda: now() + upkeep.DELETED_FOR + 1000)
    db.close()
    while upkeep.keep(str(db.conversations_path), 60)["more"]:
        pass
    monkeypatch.setattr(upkeep, "_now", now)
    return SessionStore(db.root_path)


def _holding(folder: Path, words: str) -> list[str]:
    return [str(path) for path in folder.rglob("*") if path.is_file() and words.encode() in path.read_bytes()]


def _with_words(db):
    """A chain whose second question holds words that a title, a name and a summary were made from."""
    _chain(db)
    db.append_message("s1", {"id": "z", "role": "user", "content": "about zircon only", "predecessor": "a3"})
    _msg(db, "az", "assistant", "z")
    db.set_head("s1", "az")
    db.update_session("s1", title="Zircon talk zircon", made_from=["u1", "z"], _auto_titled=True)
    db.set_branch_name("s1", "az", "naming zircon", auto_named=True, made_from=["z", "az"])
    db.append_message("s1", {"id": "other", "role": "user", "content": "beside", "predecessor": "a3"})
    db.set_branch_name("s1", "other", "typed", name_locked=True)


def test_after_a_day_the_text_and_what_was_made_from_it_is_in_no_file(db, tmp_path, monkeypatch):
    _with_words(db)
    _summary(db, "sums up zircon", 7)
    assert "zircon" in repr(db.get_session("s1")) and db.get_branch_meta("s1", "az")["name"] == "naming zircon"
    op_id = db.delete_nodes("s1", ["z"])["op_id"]
    later = _a_day_later(db, monkeypatch)
    assert _holding(tmp_path, "ircon") == []
    assert [m["id"] for m in later.get_branch("s1")] == ["u1", "a1", "u2", "a2", "u3", "a3", "az"]    # past the gap
    assert later.get_branch_meta("s1", "az").get("name") is None
    assert later.get_branch_meta("s1", "other")["name"] == "typed"
    assert not (later.get_session("s1").get("title") or "")
    with pytest.raises(NodeDeletionError):
        later.restore_deleted_nodes("s1", op_id)


def test_a_message_that_was_written_again_is_not_purged(db, monkeypatch):
    _chain(db)
    db.delete_nodes("s1", ["u2", "a2"])
    _msg(db, "u2", parent="a1")
    later = _a_day_later(db, monkeypatch)
    assert _ids(later) == ["u1", "a1", "u2", "u3", "a3"]
    assert later.get_node("s1", "u2").output == "u2" and not later.message_exists("s1", "c2")


def test_what_was_said_during_a_deleted_reply_stays(db, monkeypatch):
    """The reply names that message, which has its own place on the branch: here it is the last one left."""
    _chain(db)
    _msg(db, "said", parent="a3")
    db.append_message("s1", {"id": "a4", "role": "assistant", "content": "one", "predecessor": "said", "extra": json.dumps({
        "blocks": [{"type": "text", "text": "one"}, {"type": "steering", "message_id": "said", "text": "said"}]})})
    db.set_head("s1", "a4")
    db.delete_nodes("s1", ["a4"])
    shown = _ids(db)
    assert shown[-1] == "said"
    assert [part["text"] for line in lines(db._open("s1")[0].record) if (node := line.get("node", {})).get("id") == "said"
            for part in node["parts"]] == ["said"]
    assert _ids(_a_day_later(db, monkeypatch)) == shown


def test_a_title_somebody_typed_survives_the_message_it_is_about(db, monkeypatch):
    _with_words(db)
    db.update_session("s1", title="My zircon", _user_titled=True)
    db.delete_nodes("s1", ["u1", "z"])
    assert _a_day_later(db, monkeypatch).get_session("s1")["title"] == "My zircon"


def test_what_a_deleted_branch_said_is_purged_too(db, tmp_path, monkeypatch):
    _with_words(db)
    db.set_head("s1", "other")
    assert db.delete_branch_tail("s1", "z") == 2
    later = _a_day_later(db, monkeypatch)
    assert later.get_branch("s1", "az") == [] and _holding(tmp_path, "zircon only") == []


def test_a_name_is_not_kept_when_its_message_was_deleted_meanwhile(db):
    _with_words(db)
    db.delete_nodes("s1", ["z"])
    db.update_session("s1", title="About zircon again", made_from=["z"], _auto_titled=True)
    db.set_branch_name("s1", "az", "zircon again", auto_named=True, made_from=["z"])
    assert "again" not in repr(db.get_session("s1")) + repr(db.get_branch_meta("s1", "az"))


def _summary(db, text: str, covered: int) -> str:
    return default_persister.insert_summary_node(
        "s1", summary_text=text, cut_idx=covered, history=db.get_branch("s1"), db=db)


def _in_effect(db, head=None):
    return [m["id"] for m in db.history_in_effect("s1", head)] if head else [m["id"] for m in db.history_in_effect("s1")]


def test_a_summary_stays_in_effect_when_the_last_message_it_covers_is_deleted(db):
    _chain(db)
    first = _summary(db, "sum of the first turn", 2)
    second = _summary(db, "sum of two turns", 4)
    _msg(db, "u4", parent="a3")
    db.set_head("s1", "u4")
    assert _in_effect(db)[0] == second and _in_effect(db)[1:] == ["u3", "a3", "u4"]
    db.delete_nodes("s1", ["a2"])
    assert _in_effect(db)[0] == second and _in_effect(db)[1:] == ["u3", "a3", "u4"]
    # a rewind into what it covers leaves the summary before it
    assert db.compare_and_set_head("s1", "u4", "u2", withdraw=True)
    assert _in_effect(db) == [first, "u2"]


def test_a_summary_of_a_message_purged_meanwhile_is_not_written(db, monkeypatch):
    _chain(db)
    history = db.get_branch("s1")
    db.delete_nodes("s1", ["a1"])
    later = _a_day_later(db, monkeypatch)
    assert default_persister.insert_summary_node("s1", summary_text="sum", cut_idx=4, history=history, db=later) is None
    assert _in_effect(later) == ["u1", "u2", "a2", "u3", "a3"]
    with pytest.raises(Purged):
        _msg(later, "a1", "assistant", "u1")


def test_other_conversations_that_hold_a_deleted_message_are_named(db):
    from openprogram.runtime.context.session_dag.branch_session import branch_session
    _chain(db)
    copy = branch_session("s1", "a2", store=db)
    of_copy = branch_session(copy, db.get_branch(copy)[1]["id"], store=db)
    assert db.delete_nodes("s1", ["u1", "a2", "u3"])["copies"] == {copy: ["u1", "a2", "c2"], of_copy: ["u1"]}
    first = db.get_branch(of_copy)[0]["id"]
    assert db.delete_nodes(of_copy, [first])["copies"] == {copy: [first], "s1": [first]}     # there it is not purged yet


def test_the_branch_whose_last_message_is_deleted_keeps_its_settings(db):
    """The next message went on another branch's record, with that branch's model."""
    for user, reply, model in (("u1", "a1", "one"), ("u2", "a2", "two")):
        _msg(db, user, parent="ROOT")
        _msg(db, reply, "assistant", user)
        db.set_head("s1", reply)
        db.update_session("s1", provider_override="p", model_override=model)
    before = db.get_session("s1")
    journal = db.delete_nodes("s1", ["a2"])
    db.restore_deleted_nodes("s1", journal["op_id"])
    assert db.get_session("s1")["branch_refs"] == before["branch_refs"]
    db.delete_nodes("s1", ["a2"])
    _msg(db, "u3", parent="u2")
    db.set_head("s1", "u3")
    after = db.get_session("s1")
    assert (after["model_override"], after["active_branch_id"]) == ("two", before["active_branch_id"])
    assert sorted(ref["head_id"] for ref in after["branch_refs"].values()) == ["a1", "u3"]
