"""Conversations of the old form become records. This package alone reads the old form, and never writes to it.

::

    convert_some(state_dir, seconds=20)                 # what waits, newest first; several processes may do it at once
    convert_here(root, id)                              # one that somebody opens without a Worker
    remove(root, id)                                    # one the owner deletes before it was converted
    waiting(state_dir)                                  # what is not converted yet, and what was refused and why

  old_log.py       the folder of logs, folded into nodes and rows
  old_view.py      what they mean: branches, what was withdrawn, summaries
  old_files.py     the files beside them, by message
  beside.py        what goes along as it is: the working folder, and what files were before a turn
  places.py        where old conversations are, what was deleted and what follows another agent
  settle.py        what was still at work becomes interrupted
  writing.py       a conversation as a record
  comparison.py    whether the record says the same, to people and to models
  conversion.py    who converts which one, and what happens after a kill

A conversation whose record would say something else is refused: it stays in its
old form and is listed with the reason. The package can be deleted once nobody
updates from a version that wrote the old form.

docs/reference/design/runtime/session/conversation-record.html
"""
from __future__ import annotations

from .conversion import Converted, Refused, Step, convert, convert_here, convert_some, remove, waiting

__all__ = ["Converted", "Refused", "Step", "convert", "convert_here", "convert_some", "remove", "waiting"]
