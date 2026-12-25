"""In-depth research: a question, a plan the person can change, the sources read, a report.

A conversation holds its researches (``state``). The conversation's own turns
do the work with the ordinary tools and agents; this package

* tells the agent what to do at each stage (``notes``) and gives it three tools
  (``tools``: ``research_plan``, ``research_sources``, ``research_report``);
* records what the turns search and read (``ledger``), the time and the cost,
  and holds them to the limits (``runtime_hooks``);
* checks the report against the sources read: numbers them, marks statements
  without a source and figures the source does not hold (``report``);
* writes the report as Word, PDF, Markdown or a web page (``export``);
* takes the person's actions from every client (``control``, ``command``).

Design doc: docs/reference/design/runtime/programs/research.html.
"""
from __future__ import annotations

from . import runtime_hooks as _runtime_hooks
from . import tools as _tools  # noqa: F401 - registers the three tools

_runtime_hooks.register()
