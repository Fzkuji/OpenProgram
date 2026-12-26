"""A rewind that restores files holds them in the conversation's record, where
another process sees it: operations there are refused until the holder lets go,
and a holder that died counts as cancelled and holds nothing."""
from __future__ import annotations

from openprogram.state.store.session import operations
from tests.support.claims import give_back, have


def test_a_rewind_held_by_another_process_refuses_operations_here(tmp_path, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path

    from openprogram.interfaces.server import server
    from openprogram.state.store.session.session_store import SessionStore, shared

    root = tmp_path / "projects"
    store = SessionStore(root)
    monkeypatch.setattr(shared, "_default_store", store)
    store.create_session("far-s1", "main")
    selected = store.get_session("far-s1")["active_branch_id"]
    script = (
        "import sys\n"
        "from openprogram.state.store.session import operations\n"
        "from openprogram.state.store.session.session_store import SessionStore, shared\n"
        f"shared._default_store = SessionStore({str(root)!r})\n"
        "operations.record_operation('far-s1', {'op_id': 'op_far', 'kind': 'rewind', "
        f"'branch_id': {selected!r}, 'scope': 'conversation'}})\n"
        "print('held', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    repo = Path(__file__).resolve().parents[4]
    proc = subprocess.Popen([sys.executable, "-c", script], cwd=repo, text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert proc.stdout.readline().strip() == "held"
        refusal, _ = server.reserve_operation("far-s1", "compact", "compact_far")
        assert (refusal["code"], refusal["kind"], refusal["op_id"]) == ("run_active", "rewind", "op_far")
        assert not have("far-s1", "reply_far")
    finally:
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.wait(timeout=30)
    # The holder exited without finishing: it no longer holds.
    assert operations.workspace_hold("far-s1") is None
    assert [op["op_id"] for op in operations.interrupted_operations("far-s1")] == ["op_far"]
    assert server.reserve_operation("far-s1", "compact", "compact_far")[0] is None
    give_back("far-s1", "compact_far")
    assert store._open("far-s1")[0].items("op") == {}


def test_a_program_that_got_the_number_of_an_ended_holder_holds_nothing(tmp_path, monkeypatch):
    import os

    from openprogram.state.store.catalog import catalog
    from openprogram.state.store.session.session_store import SessionStore, shared

    monkeypatch.setattr(shared, "_default_store", SessionStore(tmp_path / "projects"))
    shared._default_store.create_session("s", "main")
    with monkeypatch.context() as before:       # this number, of a process that began at another time
        before.setattr(catalog, "_this", (os.getpid(), f"{os.getpid()} proc:another-boot:1"))
        operations.record_operation("s", {"op_id": "old", "kind": "rewind", "scope": "conversation"})
        assert operations.workspace_hold("s")["op_id"] == "old"
    assert operations.workspace_hold("s") is None
    assert [op["op_id"] for op in operations.interrupted_operations("s")] == ["old"]
