"""Unresolved draft content."""

import importlib

from .helpers import levels, make

latex = importlib.import_module("auto_research.tasks.revision.steps.checks.latex")


def test_conflict_markers():
    text = "<<<<<<< HEAD\nfirst\n=======\nsecond\n>>>>>>> draft"
    assert levels(latex.conflicts(make(text))) == [("FAIL", "placeholder")]
    assert latex.conflicts(make("Resolved.")) == []
