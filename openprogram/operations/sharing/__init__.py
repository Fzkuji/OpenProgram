"""Conversations and pages shared by a link that this computer serves.

The owner shares a conversation, or a page an agent made, for a time and to
the local network or the own tailnet. ``snapshots.py`` makes the copy a link
serves: what was chosen, with known secrets removed, in
``<state>/shares/<id>/``. ``records.py`` keeps the links in
``<state>/shares/shares.json``, readable by the user alone. ``pages.py`` finds
the files a page consists of, ``conversation_files.py`` those a conversation
may take along, and ``reach.py`` the addresses of this computer.

A visitor gets the copy and nothing else: the conversation and the project are
not read when a link is opened. The visitor's side is
``openprogram/interfaces/server/share_app.py``, the owner's calls are
``openprogram/interfaces/server/routes/files/shares.py``.
"""
