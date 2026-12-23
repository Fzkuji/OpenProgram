# `openprogram/operations/utility_host/`

> Two helper processes for work that grows with the data on this computer.

## Overview

Reading other apps' transcripts, measuring session folders and walking project
folders are pure Python over many files. In a Worker thread they take the
interpreter from replies and lists; here they run in child processes at low
priority. ``bulk`` runs finite jobs and is started when one needs it. ``follow``
reads what other apps write, for as long as their conversations are followed.

  jobs.py      the fixed table of jobs: name, function, process, time limit
  service.py   the Worker's side: queue, supervision, the calls routes make
  index_refresh.py  the Worker's side of the search index: which conversations to send
  __main__.py  a child: ``python -m openprogram.operations.utility_host bulk``

A job returns what it read; ``index.refresh`` also writes the search index and the facts,
which can be made again from the logs. It never writes a conversation, a project or the
import ledger: the Worker does, from the answer.
docs/reference/design/runtime/operations/worker-processes.html

## Files in this directory

- **`__main__.py`** — The child process: runs one job at a time for the Worker that started it
- **`index_refresh.py`** — The Worker's side of the search index and the conversation facts
- **`jobs.py`** — The jobs the Utility host runs, and what its two sides must agree on
- **`service.py`** — The Worker's side of the Utility host: the queue, the child and what routes call

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
