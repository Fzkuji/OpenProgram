"""Conversations of the old form become records. This package alone reads the old form, and never writes to it.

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
"""
from __future__ import annotations

from .conversion import Converted, Refused, Step, any_left, convert, convert_some, waiting
from .projects import convert_projects

__all__ = ["Converted", "Refused", "Step", "any_left", "convert", "convert_projects", "convert_some", "waiting"]
