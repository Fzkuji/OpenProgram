"""Take and give back branches the way a test names them: by their owner."""
from __future__ import annotations

from openprogram.runtime.execution import branch_holder


def have(session_id: str, owner: str, branch_id: str | None = None, **work) -> bool:
    """Take a branch (the selected one by default) without waiting; whether it was given out."""
    try:
        branch_holder.take(session_id, branch_id, owner=owner, **{"at_once": True, **work})
    except branch_holder.BranchTaken:
        return False
    return True


def owners(session_id: str | None = None) -> list[str]:
    """Whose claims are held."""
    return [claim.owner for claim in branch_holder.claims(session_id)]


def give_back(session_id: str | None = None, owner: str | None = None) -> None:
    """Release the claims of ``owner``, or all of them."""
    for claim in branch_holder.claims(session_id):
        if owner is None or claim.owner == owner:
            claim.release()


def placed(session_id: str, owner: str, execution_id: str | None = None, branch_id: str | None = None, **work):
    """A claim as a turn has it; ``execution_id`` needs no stored execution
    (the claim then counts as that of a turn that has just ended)."""
    claim = branch_holder.take(session_id, branch_id, owner=owner, **work)
    claim.execution_id = execution_id
    return claim


def stand_in(monkeypatch, free=lambda _session_id: True) -> list[tuple]:
    """Replace ``branch_holder.take`` for a test whose stores are stand-ins:
    a branch is given out while ``free(session_id)``. Returns what is asked
    of it and of its claims, in order."""
    calls: list[tuple] = []

    class StandIn(branch_holder.Claim):
        given = True

        def bind(self, execution_id: str) -> None:
            self.execution_id = execution_id
            calls.append(("bind", self.owner, execution_id))

        def tell(self) -> None:
            pass

        def release(self) -> None:
            calls.append(("release", self.owner, self.execution_id))

    def take(session_id, branch_id=None, *, wait=0.0, at_once=False, repeat_wait=0.0, give_up=None, **work):
        calls.append(("take", session_id, at_once))
        if not free(session_id):
            raise branch_holder.BranchTaken(session_id)
        return StandIn(session_id, branch_id or "", **work)

    monkeypatch.setattr(branch_holder, "take", take)
    return calls
