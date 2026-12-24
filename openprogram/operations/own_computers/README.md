# `openprogram/operations/own_computers/`

> The person's own paired computers: one setup on all of them, and a conversation that moves between them.

## Overview

Two computers belong together once one is paired with the other in Settings >
Devices (``host.machines.peer``): the first holds a device credential of the
second, with its owner's access. Everything here goes over that credential.
The computer that holds it does the work in both directions, so nothing runs
on the other one but its answers. A computer known only to the mesh has the
limited rights of a mesh node and is no own computer here.

  * ``items``        — what can be shared, read and written one item at a time.
  * ``kept``         — what is remembered: per computer what is shared and what
                       both had last, and the runs that can be undone.
  * ``computer``     — asking the other computer.
  * ``answers``      — what this computer answers to the one that compares.
  * ``sharing``      — comparing the two, carrying it out, undoing it.
  * ``project_files`` — the project of a conversation: its commits and
                       uncommitted files as one file, and their place on the
                       computer they arrive on.
  * ``conversation`` — a conversation as a file, and one made of such a file.
  * ``departures``   — handing one over.
  * ``arrivals``     — receiving one.
  * ``moves``        — moving a conversation, from here or to here.
  * ``words``        — the refusals in Chinese.

``docs/reference/design/integrations/own-computers.html``

## Files in this directory

- **`answers.py`** — What this computer answers when another computer of the person compares, changes or undoes items here
- **`arrivals.py`** — Receiving a conversation: its files in parts, then the conversation and its project in one step
- **`computer.py`** — Asking another computer of the person, over the credential it gave this one when they were paired
- **`conversation.py`** — A conversation as one file, and a conversation made of such a file
- **`departures.py`** — Handing a conversation over: this computer has it, and the other one, or this one for it, carries it there
- **`items.py`** — What two computers can have in common, one item at a time
- **`kept.py`** — What is remembered of the person's own computers
- **`moves.py`** — Moving a conversation to a paired computer, or from there to this one
- **`project_files.py`** — The folder of a conversation as one Git bundle, and its place on the computer it arrives on
- **`sharing.py`** — Making the setup of this computer and of one paired computer the same
- **`words.py`** — The refusals and failures in Chinese, by their code

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
