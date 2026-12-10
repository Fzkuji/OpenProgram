"""Unit tests for Wave 6B: Persistent ProjectWorkBoard & TeamCoordinator."""
from __future__ import annotations

import time

import pytest

from openprogram.runtime.conversation.peer_agents.team_coordinator import (
    TeamCoordinator,
    TeamMember,
)
from openprogram.state.store.project.work_board import ProjectWorkBoard


def test_work_board_dependencies_cycles_atomic_claims_and_leases(tmp_path):
    db_path = tmp_path / "work_board.sqlite"
    with ProjectWorkBoard(db_path) as board:
        a = board.create_item("Design schema", priority=5, required_skills=("arch",))
        b = board.create_item("Implement API", priority=10, required_skills=("python",))
        c = board.create_item("Deploy service", priority=1, required_skills=("ops",))

        board.add_dependency(b.item_id, a.item_id)
        board.add_dependency(c.item_id, b.item_id)

        with pytest.raises(ValueError, match="cycle"):
            board.add_dependency(a.item_id, c.item_id)

        # Only A is ready initially (B depends on A; C depends on B).
        assert [i.item_id for i in board.list_ready_items()] == [a.item_id]

        # Atomic claim succeeds once and fails for competing claimant.
        claimed = board.claim(a.item_id, "agent-1", lease_seconds=5.0)
        assert claimed is not None and claimed.owner_id == "agent-1"
        assert board.claim(a.item_id, "agent-2", lease_seconds=5.0) is None

        # Heartbeat extends lease; expired lease reclaims back to open.
        assert board.heartbeat(a.item_id, "agent-1", lease_seconds=5.0) is True
        reclaimed = board.reclaim_expired_leases(now=time.time() + 100.0)
        assert reclaimed == [a.item_id]
        assert board.get_item(a.item_id).status == "open"

        # Finish A -> B becomes ready!
        assert board.claim(a.item_id, "agent-1") is not None
        board.transition(a.item_id, "in_progress", owner_id="agent-1")
        board.transition(a.item_id, "done", owner_id="agent-1", output={"schema": "v1"})
        assert [i.item_id for i in board.list_ready_items()] == [b.item_id]
        assert any(ev.kind == "lease_reclaimed" for ev in board.events_for(a.item_id))


def test_team_coordinator_skill_assignment_handoff_and_messages(tmp_path):
    db_path = tmp_path / "team_board.sqlite"
    with ProjectWorkBoard(db_path) as board:
        t_py = board.create_item("Build parser", priority=8, required_skills=("python",))
        t_sec = board.create_item("Audit auth", priority=10, required_skills=("security",))

        coord = TeamCoordinator("launch-team", board)
        coord.register_member(TeamMember("coder", role="backend", skills=("python",), max_concurrent=1))
        coord.register_member(TeamMember("auditor", role="security", skills=("security", "python"), max_concurrent=2))

        # Coder only claims python-matched item; cannot over-subscribe max_concurrent=1.
        assigned_coder = coord.assign_next_ready("coder")
        assert assigned_coder is not None and assigned_coder.item_id == t_py.item_id
        assert coord.assign_next_ready("coder") is None

        # Auditor gets highest priority security item.
        assigned_aud = coord.assign_next_ready("auditor")
        assert assigned_aud is not None and assigned_aud.item_id == t_sec.item_id

        # Handoff moves ownership and delivers handoff message.
        handed = coord.handoff(t_py.item_id, "coder", "auditor", note="ready for security check")
        assert handed.owner_id == "auditor"
        coord.post_message("coder", "broadcast status")

        aud_msgs = coord.read_messages(recipient_id="auditor")
        assert [m.kind for m in aud_msgs] == ["handoff", "note"]
        status = coord.team_status()
        assert status["board"]["total"] == 2
        assert t_py.item_id in status["members"]["auditor"]["active_items"]


def test_work_board_handoff_spoofing_dependency_and_heartbeat_safety(tmp_path):
    db_path = tmp_path / "hardened_board.sqlite"
    with ProjectWorkBoard(db_path) as board:
        dep = board.create_item("Prereq task", priority=10)
        child = board.create_item("Downstream task", priority=9, required_skills=("py",))
        board.add_dependency(child.item_id, dep.item_id)

        # Dependency bypass when leaving open must fail.
        with pytest.raises(ValueError, match="unsatisfied dependencies"):
            board.transition(child.item_id, "claimed", owner_id="alice")
        with pytest.raises(ValueError, match="unsatisfied dependencies"):
            board.transition(child.item_id, "done", owner_id="alice")

        # Claiming/moving to claimed without owner must fail.
        with pytest.raises(ValueError, match="owner_id"):
            board.transition(dep.item_id, "claimed", owner_id="")

        # Complete dep so child becomes ready.
        board.claim(dep.item_id, "alice", lease_seconds=5.0)
        board.transition(dep.item_id, "in_progress", owner_id="alice")
        # Owner spoofing checks.
        with pytest.raises(ValueError, match="owned by"):
            board.transition(dep.item_id, "done", owner_id="mallory")
        with pytest.raises(ValueError, match="expected"):
            board.transition(dep.item_id, "done", expected_owner_id="mallory")

        board.transition(dep.item_id, "done", owner_id="alice")

        # Reopening clears owner_id even if caller supplies owner_id for the audit event.
        reopened = board.transition(dep.item_id, "open", owner_id="alice", note="reopen")
        assert reopened.owner_id is None
        board.claim(dep.item_id, "alice")
        board.transition(dep.item_id, "done", owner_id="alice")

        # Heartbeat protects item against reclaim_expired_leases at earlier cutoffs.
        t0 = time.time()
        board.claim(child.item_id, "alice", lease_seconds=10.0)
        board.transition(child.item_id, "in_progress", owner_id="alice")
        assert board.heartbeat(child.item_id, "alice", lease_seconds=120.0) is True
        assert board.reclaim_expired_leases(now=t0 + 20.0) == []
        assert board.get_item(child.item_id).status == "in_progress"

        # Handoff from in_progress via TeamCoordinator enforces skills & concurrency.
        coord = TeamCoordinator("team-sec", board)
        coord.register_member(TeamMember("alice", role="dev", skills=("py",), max_concurrent=2))
        coord.register_member(TeamMember("noskill", role="ops", skills=("go",), max_concurrent=2))
        coord.register_member(TeamMember("busy", role="dev", skills=("py",), max_concurrent=1))

        with pytest.raises(ValueError, match="lacks required skills"):
            coord.handoff(child.item_id, "alice", "noskill")
        filler = board.create_item("Filler", priority=1, required_skills=("py",))
        coord.assign_next_ready("busy")
        with pytest.raises(ValueError, match="max_concurrent"):
            coord.handoff(child.item_id, "alice", "busy")

        coord.register_member(TeamMember("bob", role="dev", skills=("py",), max_concurrent=2))
        with pytest.raises(ValueError, match="owned by"):
            coord.handoff(child.item_id, "bob", "alice")
        handed = coord.handoff(child.item_id, "alice", "bob", note="from in_progress")
        assert handed.status == "claimed"
        assert handed.owner_id == "bob"

        # >50 higher-priority unmatched items do not hide a matching lower-priority ready item.
        for idx in range(55):
            board.create_item(f"Rust task {idx}", priority=100, required_skills=("rust",))
        py_low = board.create_item("Low prio python", priority=1, required_skills=("py",))
        assigned = coord.assign_next_ready("alice")
        assert assigned is not None and assigned.item_id == py_low.item_id
        assert filler.item_id != py_low.item_id
