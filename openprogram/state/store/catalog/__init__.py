"""The list of all conversations and the search over them, both made from the records.

::

    catalog, search = open_catalog(), open_search()
    catalog.attach()                                # once in each process that writes conversations

    catalog.update(record)                          # after a write a list shows
    search.update(record)                           # after a turn, in the process for such work
    catalog.conversations(limit=100)                # newest activity first
    catalog.changes(stamp)                          # what a stamp has not seen
    search.find("disk full").hits                   # messages; `find_conversations` gives one for each conversation

    catalog.left_open()                             # at the start: whose writer died
    purge(record, ids); delete(record)              # instead of those of the record

``catalog.sqlite`` and ``search.sqlite`` lie beside the folder of the
conversations. Nothing is only there, except which sources were looked at and
left out; losing that costs reading them again. So both files can be deleted:
``catalog.compare()`` fills the first, and ``search.update`` for each of
``search.due(catalog.stamps())`` the second.

The design page is ``docs/reference/design/runtime/session/conversation-catalog.html``.
"""
from __future__ import annotations

from .catalog import Catalog, Changed, Compared, Conversation, Source, open_catalog
from .removal import clean, delete, follow, purge
from .search import Found, Hit, Search, open_search

__all__ = [
    "Catalog", "Changed", "Compared", "Conversation", "Found", "Hit", "Search", "Source", "clean", "delete", "follow",
    "open_catalog", "open_search", "purge",
]
