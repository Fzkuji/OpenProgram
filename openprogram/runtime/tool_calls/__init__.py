"""What every tool call goes through on the host's side, whoever makes it.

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
"""
