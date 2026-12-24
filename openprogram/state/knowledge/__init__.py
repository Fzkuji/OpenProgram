"""Knowledge collections: documents a person adds once and any conversation can search.

A collection is a folder below ``<state dir>/knowledge``. Its sources are
files, folders and web pages outside of it, and notes kept inside.

  collections.py  the collections, their sources, who uses them, removal and restoration
  index.py        ``knowledge-index.sqlite``: the passages of every document and their words
  search.py       ranking of passages for a query
  scope.py        which collections a conversation, a project and an Agent use
  update_lock.py  one update of a collection at a time

Reading the documents needs the readers of the file tools and is above this
layer (``programs/tools/knowledge/collections``); the process it runs in is
``operations/knowledge_updates``.
Design: docs/reference/design/context/knowledge-collections.html
"""
