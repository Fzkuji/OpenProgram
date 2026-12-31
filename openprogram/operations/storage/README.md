# `openprogram/operations/storage/`

> What this profile keeps on the disk: how much of each kind, and removing what may go.

## Overview

``categories`` says what belongs together, what it is for and what is lost
with it. ``measure`` walks the state directory, in a process of its own.
``report`` keeps the last result, lists the conversations by size and says how
much space the disk has left. ``clearing`` removes one category, and ``limits``
is what goes by itself once a day. ``uninstall`` takes the data of a profile
away with the program.

## Files in this directory

- **`categories.py`** — The kinds of data in a state directory, in the order they are listed
- **`clearing.py`** — Removing one category: only what its question names, and nothing that is in use
- **`limits.py`** — What is kept within a limit without being asked: logs, preview pictures, code indexes and copies made before an update
- **`measure.py`** — The Utility host's job ``storage.measure``: what each category takes, and each conversation
- **`recordings.py`** — The recorded tasks on the disk, with the conversations that show them, and deleting one
- **`report.py`** — The last measurement, the conversations by size and the space the disk has left
- **`uninstall.py`** — ``openprogram uninstall``: the program goes, the data only when the person says so
- **`update_copies.py`** — The data as it was before an update that rewrites it, and before ``openprogram versions restore-data``

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
