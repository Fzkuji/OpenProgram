"""Bibliography resolution."""

import importlib

from .helpers import levels, make

citations = importlib.import_module("auto_research.tasks.revision.steps.checks.citations")


def test_missing_key():
    paper = make(r"\citep{a,c}", draft_bib={"references.bib": b"@article{a, title={Example}}"})
    assert levels(citations.cite_keys(paper)) == [("FAIL", "cite-keys")]
