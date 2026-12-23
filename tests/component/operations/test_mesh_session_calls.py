"""What a conversation's copy for another computer keeps of a reply's calls."""
from __future__ import annotations

import json

from openprogram.operations.mesh.session_sync import _DAG_CRDT_NS, export_session_to_mesh, hydrate_mesh_session_into_store
from openprogram.state.mesh_state import MeshStateStore
from openprogram.state.store.session.session_store import SessionStore


def test_the_calls_of_a_copied_reply_reach_the_other_computer(tmp_path):
    ours, theirs = SessionStore(tmp_path / "ours"), SessionStore(tmp_path / "theirs")
    mesh = MeshStateStore(tmp_path / "mesh.db")
    calls = [{"name": "read", "arguments": {"path": "a.py"}}]
    ours.create_session("s1", "default", title="Copied")
    ours.append_message("s1", {"id": "u1", "role": "user", "content": "read it"})
    ours.append_message("s1", {"id": "a1", "role": "assistant", "content": "done", "predecessor": "u1", "tool_calls": calls})
    export_session_to_mesh("s1", mesh_store=mesh, session_store=ours)
    sent = {entry.key: json.loads(entry.value) for entry in mesh.list_crdt(_DAG_CRDT_NS)}
    assert sent["s1:a1"]["tool_calls"] == calls
    assert "tool_calls" not in sent.get("s1:u1", {})
    hydrate_mesh_session_into_store("s1", mesh_store=mesh, session_store=theirs)
    assert [row.get("tool_calls") for row in theirs.get_messages("s1")] == [None, calls]
