# `openprogram/operations/convert_records/`

> Conversations of the old form become records. This package alone reads the old form, and never writes to it.

## Overview

::

    convert_some(state_dir, first=[id], seconds=20)     # what waits, newest first; for the bulk process
    waiting(state_dir)                                  # for a list: what is not converted yet, and what was refused

  old_log.py       the folder of logs, folded into nodes and rows
  old_view.py      what they mean: branches, what was withdrawn, summaries
  old_files.py     the files beside them, by message
  places.py        where old conversations are, what was deleted and what follows another agent
  settle.py        what was still at work becomes interrupted
  writing.py       a conversation as a record
  comparison.py    whether the record says the same, to people and to models
  projects.py      the list of projects becomes a file for each
  conversion.py    one after the other, and what happens after a kill

A conversation whose record would say something else is refused: it stays in its
old form and is listed with the reason. The package can be deleted once nobody
updates from a version that wrote the old form.

docs/reference/design/runtime/session/conversation-record.html

## Files in this directory

- **`comparison.py`** — Whether a new record says what the old conversation said
- **`conversion.py`** — Bring the conversations of a state directory into the new form, one at a time, and leave the old ones complete
- **`old_files.py`** — The files beside an old conversation, and which message each belongs to
- **`old_log.py`** — The old form of a conversation: a folder of append-only logs, read and never written
- **`old_view.py`** — What the old form of a conversation meant: its branches, what was withdrawn, and which messages a summary replaces
- **`places.py`** — Where the old conversations are, and what stood beside them: the deleted ones, and what was brought in from other agents
- **`projects.py`** — The one list of projects becomes a ``project.json`` for each
- **`settle.py`** — What was still at work when the last writer of the old form stopped
- **`writing.py`** — Write a folded conversation into a new record

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
