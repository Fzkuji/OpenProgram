"""Agent team coordinator layered over :class:`ProjectWorkBoard`."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import threading
import time
from typing import Any, Sequence

from openprogram.state.store.project.work_board import ProjectWorkBoard, WorkItem


@dataclass(frozen=True)
class TeamMember:
    member_id: str
    role: str
    skills: tuple[str, ...] = ()
    max_concurrent: int = 1


@dataclass(frozen=True)
class TeamMessage:
    seq: int
    sender_id: str
    recipient_id: str | None
    body: str
    kind: str = "note"
    created_at: float = field(default_factory=time.time)


class TeamCoordinator:
    """Coordinates a persistent team of specialist agents sharing a project work board."""

    def __init__(
        self,
        team_id: str,
        board: ProjectWorkBoard,
        *,
        max_messages: int = 500,
    ) -> None:
        self.team_id = team_id
        self.board = board
        self._lock = threading.RLock()
        self._members: dict[str, TeamMember] = {}
        self._messages: deque[TeamMessage] = deque(maxlen=max(1, int(max_messages)))
        self._next_seq = 1
        self._hydrate_from_board(max_messages=max(1, int(max_messages)))

    def _hydrate_from_board(self, *, max_messages: int) -> None:
        self._members.clear()
        for row in self.board.list_team_members(self.team_id):
            m = TeamMember(
                member_id=row["member_id"],
                role=row["role"],
                skills=tuple(row["skills"]),
                max_concurrent=row["max_concurrent"],
            )
            self._members[m.member_id] = m
        msgs = self.board.list_recent_team_messages(self.team_id, limit=max_messages)
        for m in msgs:
            tm = TeamMessage(
                seq=m["seq"],
                sender_id=m["sender_id"],
                recipient_id=m["recipient_id"],
                body=m["body"],
                kind=m["kind"],
                created_at=m["created_at"],
            )
            self._messages.append(tm)
            if tm.seq >= self._next_seq:
                self._next_seq = tm.seq + 1

    def register_member(self, member: TeamMember) -> None:
        normalized = TeamMember(
            member_id=member.member_id,
            role=member.role,
            skills=tuple(sorted(set(member.skills))),
            max_concurrent=max(1, int(member.max_concurrent)),
        )
        with self._lock:
            self._members[normalized.member_id] = normalized
            self.board.upsert_team_member(
                self.team_id,
                member_id=normalized.member_id,
                role=normalized.role,
                skills=normalized.skills,
                max_concurrent=normalized.max_concurrent,
            )

    def remove_member(self, member_id: str) -> bool:
        with self._lock:
            removed_mem = self._members.pop(member_id, None) is not None
            removed_db = self.board.delete_team_member(self.team_id, member_id)
            return removed_mem or removed_db

    def list_members(self) -> list[TeamMember]:
        with self._lock:
            return list(self._members.values())

    def _active_count(self, member_id: str) -> int:
        active = self.board.list_items(status="claimed") + self.board.list_items(status="in_progress")
        return sum(1 for item in active if item.owner_id == member_id)

    def assign_next_ready(
        self,
        member_id: str,
        *,
        lease_seconds: float = 300.0,
    ) -> WorkItem | None:
        """Reclaim expired leases and atomically claim the highest-priority matched ready item."""
        with self._lock:
            member = self._members.get(member_id)
            if member is None:
                raise KeyError(f"unknown team member: {member_id}")
            self.board.reclaim_expired_leases()
            if self._active_count(member_id) >= member.max_concurrent:
                return None
            candidates = self.board.list_ready_items(skills=member.skills, limit=100)
            for item in candidates:
                if item.required_skills and not set(item.required_skills).issubset(set(member.skills)):
                    continue
                claimed = self.board.claim(item.item_id, member_id, lease_seconds=lease_seconds)
                if claimed is not None:
                    return claimed
            return None

    def handoff(
        self,
        item_id: str,
        from_member_id: str,
        to_member_id: str,
        *,
        note: str = "",
        lease_seconds: float = 300.0,
    ) -> WorkItem:
        """Transfer an active work item to another team member with a handoff note."""
        with self._lock:
            if from_member_id not in self._members:
                raise KeyError(f"unknown sender team member: {from_member_id}")
            to_member = self._members.get(to_member_id)
            if to_member is None:
                raise KeyError(f"unknown recipient team member: {to_member_id}")
            item = self.board.get_item(item_id)
            if item is None:
                raise KeyError(f"unknown work item: {item_id}")
            if item.required_skills and not set(item.required_skills).issubset(set(to_member.skills)):
                raise ValueError(
                    f"recipient {to_member_id!r} lacks required skills {item.required_skills!r}"
                )
            if self._active_count(to_member_id) >= to_member.max_concurrent:
                raise ValueError(f"recipient {to_member_id!r} is at max_concurrent={to_member.max_concurrent}")
            updated = self.board.handoff(
                item_id,
                from_member_id,
                to_member_id,
                lease_seconds=lease_seconds,
                note=f"handoff:{from_member_id}->{to_member_id} {note}".strip(),
            )
            self.post_message(
                from_member_id,
                f"[{item_id}] {note}".strip(),
                recipient_id=to_member_id,
                kind="handoff",
            )
            return updated

    def post_message(
        self,
        sender_id: str,
        body: str,
        *,
        recipient_id: str | None = None,
        kind: str = "note",
    ) -> TeamMessage:
        with self._lock:
            stored = self.board.append_team_message(
                self.team_id,
                sender_id=sender_id,
                recipient_id=recipient_id,
                body=body,
                kind=kind,
            )
            msg = TeamMessage(
                seq=stored["seq"],
                sender_id=stored["sender_id"],
                recipient_id=stored["recipient_id"],
                body=stored["body"],
                kind=stored["kind"],
                created_at=stored["created_at"],
            )
            if msg.seq >= self._next_seq:
                self._next_seq = msg.seq + 1
            self._messages.append(msg)
            return msg

    def read_messages(
        self,
        *,
        recipient_id: str | None = None,
        after_seq: int = 0,
    ) -> list[TeamMessage]:
        with self._lock:
            rows = self.board.list_team_messages(
                self.team_id,
                recipient_id=recipient_id,
                after_seq=after_seq,
                limit=max(1, int(self._messages.maxlen or 500)),
            )
            return [
                TeamMessage(
                    seq=r["seq"],
                    sender_id=r["sender_id"],
                    recipient_id=r["recipient_id"],
                    body=r["body"],
                    kind=r["kind"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def team_status(self) -> dict[str, Any]:
        with self._lock:
            for row in self.board.list_team_members(self.team_id):
                m = TeamMember(
                    member_id=row["member_id"],
                    role=row["role"],
                    skills=tuple(row["skills"]),
                    max_concurrent=row["max_concurrent"],
                )
                self._members[m.member_id] = m
            summary = self.board.summary()
            active = self.board.list_items(status="claimed") + self.board.list_items(status="in_progress")
            per_member = {
                mid: [item.item_id for item in active if item.owner_id == mid]
                for mid in self._members
            }
            return {
                "team_id": self.team_id,
                "board": {
                    "total": summary.total,
                    "ready": summary.ready,
                    "by_status": summary.by_status,
                },
                "members": {
                    mid: {
                        "role": m.role,
                        "skills": list(m.skills),
                        "active_items": per_member.get(mid, []),
                    }
                    for mid, m in self._members.items()
                },
                "message_count": self.board.count_team_messages(self.team_id),
            }

    def merge_completed_worktrees(
        self,
        source_repo: Path | str,
        worktree_or_branch_ids: Sequence[str],
        *,
        base_ref: str = "HEAD",
        integration_branch: str = "merge-train/integration",
        run_gates: bool = True,
        gate_runner: Any = None,
        sender_id: str = "coordinator",
    ) -> dict[str, Any]:
        """Run ``WorktreeMergeOrchestrator`` over completed branches/worktrees and post a board summary."""
        from .merge_orchestrator import WorktreeMergeOrchestrator

        result = WorktreeMergeOrchestrator().run_merge_train(
            source_repo,
            worktree_or_branch_ids,
            base_ref=base_ref,
            integration_branch=integration_branch,
            board=self.board,
            run_gates=run_gates,
            gate_runner=gate_runner,
        )
        merged = result.get("merged_branches") or []
        failed = result.get("failed_branches") or []
        created_items = result.get("created_work_items") or []
        summary = (
            f"Merge train onto {result.get('integration_branch', integration_branch)}: "
            f"{len(merged)} merged, {len(failed)} failed"
            + (f"; conflict work items: {', '.join(created_items)}" if created_items else "")
        )
        self.post_message(sender_id, summary, kind="merge_train")
        return result


_COORDS_LOCK = threading.Lock()
_PROJECT_COORDS: dict[tuple[str, str, str], TeamCoordinator] = {}


def team_coordinator_for_project(
    project_id: str | None = None,
    *,
    team_id: str | None = None,
    state_dir: Path | str | None = None,
) -> TeamCoordinator:
    """Return a cached :class:`TeamCoordinator` backed by ``work_board_for_project``."""
    from pathlib import Path
    from openprogram.state.paths import get_state_dir
    from openprogram.state.store.project.work_board import (
        validate_project_id,
        work_board_for_project,
    )

    pid = validate_project_id(project_id)
    tid = (team_id or pid).strip() or pid
    resolved_state = Path(state_dir if state_dir is not None else get_state_dir()).resolve()
    key = (str(resolved_state), pid, tid)
    board = work_board_for_project(pid, state_dir=resolved_state)
    with _COORDS_LOCK:
        coord = _PROJECT_COORDS.get(key)
        if coord is not None and coord.board is board:
            return coord
        coord = TeamCoordinator(tid, board)
        _PROJECT_COORDS[key] = coord
        return coord


def reset_team_coordinators() -> None:
    """Clear cached project coordinators (intended for isolated tests)."""
    with _COORDS_LOCK:
        _PROJECT_COORDS.clear()


__all__ = [
    "TeamCoordinator",
    "TeamMember",
    "TeamMessage",
    "reset_team_coordinators",
    "team_coordinator_for_project",
]
