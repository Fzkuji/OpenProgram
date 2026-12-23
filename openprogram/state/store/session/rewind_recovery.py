"""Take back what a killed process left half way of a rewind.

A rewind moves the head, withdraws the messages and notes its end in one write
of the record, after the files are restored. One that has not ended has changed
nothing but files, so the next process that opens the conversation for writing
puts those back, and nobody sees a rewind that is half done. Planning and
applying one is the runtime's (``openprogram.runtime.conversation.rewinds``).
"""
from __future__ import annotations


def recover_session_rewinds(session_id: str, *, store=None) -> list[dict]:
    """Take back every unfinished operation on files of this conversation; what became of them."""
    from openprogram.state.store.session.session_store import default_store
    from openprogram.state.store.snapshot.checkpoint import CheckpointStore

    store = store or default_store()
    if not session_id or session_id in {".", ".."}:
        return []
    journal = CheckpointStore(store._session_dir(session_id))
    if not journal.operations.left():
        return []
    # Under the write lock of the conversation, which a rewind holds from its beginning to its end:
    # one found here is never one another thread or process still works on.
    with store._conversation_write_lock(session_id), store._rewind_recovery_scope(session_id):
        return [] if store._open(session_id) is None else journal.recover_operations()


__all__ = ["recover_session_rewinds"]
