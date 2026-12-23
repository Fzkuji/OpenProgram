"""The tables of ``record.sqlite``.

Every fact is stored once. What happened is written once: triggers refuse to
change a body, a finished part, or the identity and edges of a node. State
changes in place: a status, ``hidden``, ``attrs``, a head, an item.

Every transaction has one stamp, larger than every earlier one, and each node
and item it touches carries it in ``changed``. What changed since a stamp is
an index lookup and needs no table of events.
"""
from __future__ import annotations

from typing import Final

#: The four characters ``OPRC``: what the head of the file says it is.
APPLICATION: Final = 0x4F505243

# Sides of ``body``: what went into a node and what came out of it. The seen
# sides are what the model sent and read, and are stored only where they differ.
INPUT: Final = 0
OUTPUT: Final = 1
SEEN_INPUT: Final = 2
SEEN_OUTPUT: Final = 3
SIDES: Final = 16

#: The ``idx`` in ``stream`` of what a running call prints. No part has it.
PRINTED: Final = -1

#: The space of files that have their name in ``files/`` and wait for the node that will name them.
HELD: Final = "held"

ROLES: Final = frozenset({"user", "llm", "code"})
#: A node in one of these is not over: its ``ended`` is empty.
OPEN: Final = frozenset({"pending", "running", "suspended"})
ENDED: Final = frozenset({"done", "failed", "stopped", "interrupted", "purged"})

#: Rows of the space ``format`` this program understands. Another one makes it
#: read only, or refuse, as the row says.
FEATURES: Final[frozenset[str]] = frozenset()

NODE_COLUMNS: Final = (
    "n", "id", "role", "kind", "name", "predecessor", "caller", "depth",
    "created", "ended", "status", "hidden", "changed", "brief", "attrs")
PART_COLUMNS: Final = ("node", "idx", "type", "form", "ref", "text", "attrs")
BODY_COLUMNS: Final = ("id", "form", "size", "data")
STREAM_COLUMNS: Final = ("node", "idx", "frame", "text")
FILE_COLUMNS: Final = ("stored", "node", "name", "type", "size")
ITEM_COLUMNS: Final = ("space", "key", "value", "changed", "node")

COLUMNS: Final = {"node": NODE_COLUMNS, "part": PART_COLUMNS, "body": BODY_COLUMNS,
                  "stream": STREAM_COLUMNS, "file": FILE_COLUMNS, "item": ITEM_COLUMNS}

#: A later version appends a step, for example ``ALTER TABLE node ADD COLUMN``.
#: Statements name their columns, so a program one step behind goes on working.
STEPS: Final = ("""
-- A message, a reply, a call or a summary. `n` is given inside the write and is
-- the order in time for all processes. `kind` is empty or 'summary'.
CREATE TABLE node(
  n INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, role TEXT NOT NULL, kind TEXT, name TEXT,
  predecessor INTEGER, caller INTEGER, depth INTEGER NOT NULL, created INTEGER NOT NULL, ended INTEGER,
  status TEXT NOT NULL, hidden INTEGER, changed INTEGER NOT NULL, brief TEXT, attrs TEXT);
CREATE INDEX node_next ON node(predecessor) WHERE predecessor IS NOT NULL;
CREATE INDEX node_calls ON node(caller) WHERE caller IS NOT NULL;
CREATE INDEX node_open ON node(n) WHERE ended IS NULL;
CREATE INDEX node_summary ON node(n) WHERE kind = 'summary';
CREATE INDEX node_context ON node(name, n) WHERE name >= 'context/' AND name < 'context0';
CREATE INDEX node_changed ON node(changed);
CREATE INDEX node_hidden ON node(n) WHERE hidden IS NOT NULL;
CREATE TRIGGER node_once BEFORE UPDATE OF n, id, role, kind, predecessor, caller, depth, created ON node
  BEGIN SELECT RAISE(ABORT, 'identity and edges of a node are written once'); END;

-- The ordered content of a node. `form` is 'text', 'text-file' (`text` names a
-- file in files/), 'open' (still written; its text is in stream), or empty when
-- the part has no text of its own. `ref` is the node a call or steer part stands for.
CREATE TABLE part(
  node INTEGER, idx INTEGER, type TEXT NOT NULL, form TEXT, ref INTEGER, text, attrs TEXT,
  PRIMARY KEY(node, idx)) WITHOUT ROWID;
CREATE INDEX part_view ON part(node) WHERE type = 'view';
CREATE TRIGGER part_once BEFORE UPDATE ON part WHEN OLD.form IS NOT 'open'
  BEGIN SELECT RAISE(ABORT, 'a finished part is written once'); END;

-- What went into and came out of a node: id = n * 16 + side. `form` is 'text',
-- 'json', 'text-file' or 'json-file' (`data` names a file in files/); `size`
-- counts characters.
CREATE TABLE body(id INTEGER PRIMARY KEY, form TEXT NOT NULL, size INTEGER NOT NULL, data);
CREATE TRIGGER body_once BEFORE UPDATE ON body
  BEGIN SELECT RAISE(ABORT, 'a body is written once'); END;

-- The pieces of an open part, or (idx -1) what a running call prints, until it ends.
CREATE TABLE stream(
  node INTEGER, idx INTEGER, frame INTEGER, text NOT NULL,
  PRIMARY KEY(node, idx, frame)) WITHOUT ROWID;

-- Which node names which file. `stored` is its name in files/: SHA-256 and extension.
CREATE TABLE file(
  stored TEXT, node INTEGER, name TEXT, type TEXT, size INTEGER,
  PRIMARY KEY(stored, node)) WITHOUT ROWID;
CREATE INDEX file_node ON file(node);

-- Every small named value. An empty value means removed, so that who asks for
-- changes sees it. `node` is the node the value was made from: a purge of that
-- node takes the value along.
CREATE TABLE item(
  space TEXT, key TEXT, value, changed INTEGER NOT NULL, node INTEGER,
  PRIMARY KEY(space, key)) WITHOUT ROWID;
CREATE INDEX item_changed ON item(changed);
CREATE INDEX item_node ON item(node) WHERE node IS NOT NULL
""",)
