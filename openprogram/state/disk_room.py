"""Nothing begins that could not be saved.

A turn writes its message, its reply and what its tools return. With almost no
free space left its message is refused before anything is written, so the
sender still has it, and a running turn ends before its next model call, while
its own end can still be written.
"""
from __future__ import annotations

from openprogram.host._platform.disk_space import NO_ROOM_BELOW, STOP_BELOW, DiskFull, has_room, is_disk_full
from openprogram.host._platform.language import tr

CODE = "disk_full"
NOT_SENT = ("The disk is full, so the message was not sent. Free some space, for example in "
            "Settings, Storage, then send it again.")
_STOPPED = ("The disk is full, so the reply stopped here. What it had done until now is saved. Free some space, for "
            "example in Settings, Storage, then ask it to go on.")
_NOT_SAVED = ("The disk is full, so the reply could not go on and its last part may not be saved. Free some space, "
              "for example in Settings, Storage, then ask it to go on.")
NOT_SENT_ZH = "磁盘已满，消息没有发送。请先释放空间（例如在“设置”的“存储”里），然后重新发送。"
_ZH = {
    NOT_SENT: NOT_SENT_ZH,
    _STOPPED: "磁盘已满，回复在这里停止。到目前为止完成的内容已保存。请先释放空间（例如在“设置”的“存储”里），然后让它继续。",
}


def for_person(reason: str) -> str:
    """One of these sentences in the reader's language; any other text as it is."""
    return tr(reason, _ZH.get(reason, reason))


def refused_write(error: BaseException) -> bool:
    """Whether a transaction failed because the disk is full, so that nothing of it was written.

    One that was committed and could not be flushed is not among them: it may well be there.
    """
    from openprogram.state.store.record.database import NotSaved

    return is_disk_full(error) and not isinstance(error, NotSaved)


def has_room_for_a_turn() -> bool:
    """Whether a message may be admitted. While the disk is low, the space to delete with is kept now."""
    from openprogram.state import disk_reserve
    from openprogram.state.paths import get_state_dir

    if not has_room(get_state_dir(), NO_ROOM_BELOW):
        return False
    disk_reserve.keep(only_when_low=True)
    return True


def stop_without_room() -> None:
    """Raise :class:`DiskFull` when a running turn has to end; called before each model call.

    A script's own run writes nothing below the state folder, so it is not asked about.
    """
    from openprogram.state.paths import get_state_dir
    from openprogram.state.standalone import is_standalone_run

    if is_standalone_run():
        return
    if not has_room(get_state_dir(), STOP_BELOW):
        raise DiskFull(_STOPPED)


def in_words(error: BaseException) -> BaseException:
    """``error``, or what to tell the person when it says that the disk is full."""
    if isinstance(error, DiskFull) or not is_disk_full(error):
        return error
    told = DiskFull(f"{_NOT_SAVED} ({error})")
    told.__cause__ = error
    return told


__all__ = ["CODE", "NOT_SENT", "NOT_SENT_ZH", "for_person", "has_room_for_a_turn", "in_words", "refused_write",
           "stop_without_room"]
