# `openprogram/runtime/tool_calls/`

> What every tool call goes through on the host's side, whoever makes it.

## Overview

The agent loop decides which calls of a message run, when, and side by side
with what. ``ptc_execute`` runs Python that makes calls of its own. Both hand
each call to :class:`~openprogram.runtime.tool_calls.call.GuardedToolCall`,
which asks the ``tool.before`` hooks, holds the call to the active skill and
the sub-agent envelope, and runs the tool; what came back goes through
:func:`~openprogram.runtime.tool_calls.screening.screen` before anyone reads
it. Neither runs a tool itself, so rewriting either one cannot leave a check
out.

``call`` is one call, step by step; ``limits`` is what narrows a turn's calls
beyond their permission; ``screening`` is what a result goes through before
anything reads it; ``running`` lists the calls in progress; ``identity`` says
which provider call the running code belongs to; ``threads`` runs a tool's
blocking work in a thread that hears when nobody waits for it any more.

Design: docs/reference/design/runtime/core-boundary.html

## Files in this directory

- **`call.py`** — One tool call, held to everything the host asks of it before and after the tool runs
- **`identity.py`** — Which tool call the running code belongs to, and whose record is the call's
- **`limits.py`** — What narrows the calls of a turn beyond their permission
- **`record.py`** — What the record of a call keeps of its result, for every later request to send again
- **`resources.py`** — Tool execution uses the same file reservations as approval checks
- **`running.py`** — The tool calls in progress, here and on the other workers
- **`screening.py`** — What a tool result goes through before the model, or the code that asked, reads it
- **`threads.py`** — A tool's blocking work, in a thread that hears when nobody waits for it any more
- **`unreported.py`** — The files that a tool changes without saying which

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
