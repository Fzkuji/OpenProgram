"""The record of a conversation: one SQLite file that is its only truth.

::

    record = open_record(session_id, create=True)

    with record.write() as w:                       # one fact, one transaction
        asked = w.node("u1", "user", predecessor=w.head("main"))
        w.part(asked, "text", "What does this do?")
        w.advance("main", asked)

    with record.write() as w:                       # a call and its place in the reply
        call = w.node("c1", "code", name="bash", caller=reply, status="running", brief="ls")
        w.body(call, INPUT, {"command": "ls"})
        w.part(reply, "call", ref=call)

    record.screen("main")                           # the last messages, for a view
    list(record.request("main"))                    # what the model reads next
    record.changes(stamp)                           # what a stamp has not seen

**What is where.** A *node* is a message, a reply, a call or a summary. Its
content is its *parts*, in order; what went into a call and came out of it are
its *bodies*. Everything else that has a name, such as the title or a branch,
is an *item* with a space and a key. Reads name a node by its public ``id``,
writes by its number ``n``.

**For the author of an extension**

* Name a space, a part type or an attribute ``x.<extension>``. There are no
  tables of your own, and nothing else has to be declared: readers keep what
  they do not know.
* Give a part of your own a ``text`` that says it in words. It is shown where
  the extension is not installed.
* Put a value that was made from a message with ``node=``: a purge of the
  message then takes it along. A part does so by itself.
* Write everything that belongs to one fact in one ``with record.write()``.
* To follow a conversation, keep one stamp and ask ``changes(stamp)``. It gives
  the present state, so doing it twice is harmless.

The design page is ``docs/reference/design/runtime/session/conversation-record.html``.
"""
from __future__ import annotations

from .database import Busy, Damaged, Deleted, NeedsNewer, NotSaved, Purged, StoreError, Watcher, close_all, put_in_place
from .export import export, import_record
from .files import Kept, Packed
from .fork import copy, fork
from .nodes import Changes, File, Item, Message, NewPart, Node, Operation, Part, Row
from .packing import brief_of
from .record import Record, conversations_root, folder_name, is_deleted, open_record, visit, watch
from .removal import COPIED, clean, copies_of, delete, finish_deletions, purge, remove, restore, sweep_files
from .salvage import Salvaged, repair, salvage
from .schema import INPUT, OUTPUT, PRINTED, SEEN_INPUT, SEEN_OUTPUT
from .write import ANY, Write

__all__ = [
    "ANY", "Busy", "Changes", "Damaged", "Deleted", "File", "INPUT", "Item", "Kept", "Message", "NeedsNewer", "NewPart",
    "Node", "NotSaved", "OUTPUT", "Operation", "PRINTED", "Packed", "Part", "Purged", "Record", "Row", "SEEN_INPUT", "SEEN_OUTPUT",
    "COPIED", "Salvaged", "StoreError", "Watcher", "Write", "brief_of", "clean", "close_all", "conversations_root", "copies_of", "copy",
    "delete", "export", "finish_deletions", "folder_name", "fork", "import_record", "is_deleted", "open_record", "purge",
    "put_in_place", "remove", "repair", "restore", "salvage", "sweep_files", "visit", "watch",
]
