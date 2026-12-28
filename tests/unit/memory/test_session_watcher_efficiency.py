"""Focused tests for session_watcher CPU/IO efficiency and deferred GC freeze."""
from __future__ import annotations

import ast
from pathlib import Path

from openprogram.state.memory import session_watcher


def test_expire_stops_skips_config_digest_when_empty(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(session_watcher, "_config_digest", lambda: called.append(1) or "abc")
    state = session_watcher._empty_state()
    assert session_watcher._expire_stops(state) is False
    assert called == []


def test_scan_locked_batches_facts_for_across_idle_sessions(tmp_path: Path, monkeypatch) -> None:
    from openprogram.state.memory import local_backend, project_layer, waiting_turns
    from openprogram.state.memory import store as mem_store

    state_file = tmp_path / "ingest-state.json"
    monkeypatch.setattr(session_watcher, "_state_path", lambda: state_file)
    monkeypatch.setattr(session_watcher, "_target_root", lambda _sid: tmp_path / "mem")
    monkeypatch.setattr(session_watcher, "get_backend", lambda: object(), raising=False)
    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: local_backend.LocalMemoryBackend())
    monkeypatch.setattr(mem_store, "workspace_id", lambda: "ws-main")
    monkeypatch.setattr(mem_store, "root", lambda: tmp_path / "mem")
    monkeypatch.setattr(project_layer, "written_elsewhere", lambda: set())
    monkeypatch.setattr(project_layer, "write_root", lambda _sid: tmp_path / "mem")

    waiting_calls: list[str] = []
    orig_wc = waiting_turns.waiting_counts
    monkeypatch.setattr(
        waiting_turns,
        "waiting_counts",
        lambda convs, ws: waiting_calls.extend(convs.keys()) or orig_wc(convs, ws),
    )

    facts_calls: list[list[str]] = []

    class FakeDB:
        def list_sessions(self, *, limit, offset=0, **_kw):
            if offset:
                return []
            return [
                {"id": "s1", "updated_at": 100.0},
                {"id": "s2", "updated_at": 101.0},
                {"id": "s3", "updated_at": 102.0},
            ]

        def facts_for(self, session_ids, wait=0):
            facts_calls.append(list(session_ids))
            return {
                sid: {"memory": [["ws-main", False, {}, 2]]}
                for sid in session_ids
            }

    n_done = session_watcher._scan_locked(FakeDB(), idle_minutes=1, inter_session_pause=0.0)
    assert n_done == 0
    # Exactly ONE batched facts_for call for all 3 candidates instead of 3 separate calls.
    assert facts_calls == [["s1", "s2", "s3"]]
    # Because all groups already carry marker "ws-main", waiting_counts is skipped entirely.
    assert waiting_calls == []


def test_server_freezes_after_deferred_warm() -> None:
    server_path = Path("openprogram/interfaces/server/server.py")
    tree = ast.parse(server_path.read_text(encoding="utf-8"))
    found = False
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_deferred_warm":
            calls = [
                n for n in ast.walk(node)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "set_aside"
            ]
            found = bool(calls)
            break
    assert found, "_deferred_warm should call full_collections.set_aside() once warm-up settles"


def test_nothing_waits_does_not_leak_written_elsewhere_across_sessions(tmp_path: Path, monkeypatch) -> None:
    """Two sessions sharing store.root() and policy_key must never share written_elsewhere()."""
    from contextlib import contextmanager
    from openprogram.state.memory import local_backend, project_layer, waiting_turns
    from openprogram.state.memory import store as mem_store

    current_sid = {"id": ""}

    @contextmanager
    def fake_write_target(sid: str):
        prev = current_sid["id"]
        current_sid["id"] = sid
        try:
            yield
        finally:
            current_sid["id"] = prev

    workspace_id_calls = 0

    def fake_workspace_id() -> str:
        nonlocal workspace_id_calls
        workspace_id_calls += 1
        return "ws-personal"

    # Session A previously wrote in proj-X; Session B has NO left workspace.
    elsewhere_by_session = {"sA": {"ws-proj-x"}, "sB": set()}
    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: local_backend.LocalMemoryBackend())
    monkeypatch.setattr(mem_store, "root", lambda: tmp_path / "personal")
    monkeypatch.setattr(mem_store, "workspace_id", fake_workspace_id)
    monkeypatch.setattr(project_layer, "write_target", fake_write_target)
    monkeypatch.setattr(
        project_layer,
        "written_elsewhere",
        lambda: set(elsewhere_by_session[current_sid["id"]]),
    )
    monkeypatch.setattr(waiting_turns, "waiting_counts", lambda convs, _ws: {
        sid: sum(count for _m, _imp, _pol, count in groups) for sid, groups in convs.items()
    })

    class FakeDB:
        def facts_for(self, session_ids, wait=0):
            return {sid: {"memory": [["ws-proj-x", False, {}, 1]]} for sid in session_ids}

    ws_cache: dict[Path, str] = {}
    # Session A: ws-proj-x is in its written_elsewhere(), so nothing waits.
    assert session_watcher._nothing_waits(
        FakeDB(), "sA",
        pre_facts={"memory": [["ws-proj-x", False, {}, 1]]},
        has_pre_facts=True,
        workspace_id_cache=ws_cache,
        backend_is_local=True,
    ) is True
    # Session B: same root & policy, empty written_elsewhere() -> turn MUST still wait!
    assert session_watcher._nothing_waits(
        FakeDB(), "sB",
        pre_facts={"memory": [["ws-proj-x", False, {}, 1]]},
        has_pre_facts=True,
        workspace_id_cache=ws_cache,
        backend_is_local=True,
    ) is False
    # workspace_id() itself was still cached per store.root().
    assert workspace_id_calls == 1
