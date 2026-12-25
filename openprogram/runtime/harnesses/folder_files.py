"""The files of a folder that an outside agent reads by itself, before it is started or continued there.

Every engine asks here with the folder it is about to work in. That is not always
the conversation's: a saved session is resumed in the folder it was made in. A
turn comes this way whoever began it, a person, a schedule, a board task or a
chat channel. What the person agreed to is in ``state.store.project.folder_trust``,
for a folder on another machine through ``host.machines.folder_trust``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from openprogram.host.machines import Machine
    from openprogram.state.store.project.folder_trust import Review


def _failed(provider: str, message: str, zh: str) -> Exception:
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError

    return LLMError(message=message, zh=zh, provider=provider, reason=ErrorReason.INVALID_REQUEST)


def review(provider: str, folder: str, machine: Optional["Machine"] = None) -> "Review":
    """What the agent of ``provider`` would read in ``folder``. The turn fails when the machine does not answer:
    nobody knows what is there."""
    if machine is None:
        from openprogram.state.store.project import folder_trust

        return folder_trust.review(folder, provider)
    from openprogram.host.machines import folder_trust as there

    try:
        return there.review(machine, folder, provider, older=there.FRESH_SECONDS)
    except (OSError, RuntimeError) as exc:
        raise _failed(provider, f"The files of {folder} on {machine.name} could not be looked through: {exc}",
                      f"无法检查 {machine.name} 上 {folder} 中的文件：{exc}") from exc


def require(provider: str, label: str, folder: Optional[str], machine: Optional["Machine"] = None, *,
            resumed: bool = False) -> Optional["Review"]:
    """:func:`review`; the turn does not begin while files wait that the agent cannot leave out. ``resumed``: the
    folder is that of a saved session and not the conversation's, so ``/trust`` there does not show it."""
    if not folder:
        return None
    from openprogram.state.store.project import folder_trust

    found = review(provider, str(folder), machine)
    if why := folder_trust.refusal(found, label, *(
            (str(folder), machine.id if machine is not None else "") if resumed else ())):
        raise _failed(provider, **why)
    return found


__all__ = ["require", "review"]
