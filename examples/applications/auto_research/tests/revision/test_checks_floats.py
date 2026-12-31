"""Tests for project and author requirements."""

import importlib

from .helpers import FIG, doc, levels, make

floats = importlib.import_module("auto_research.tasks.revision.steps.checks.floats")


def test_bottom_and_default_placement_fail_but_appendix_is_free():
    flat = doc(FIG % ("b", "Ok.", "a"), r"\begin{table}" "\n\\caption{T.}\\label{tab:x}\n\\end{table}")
    assert levels(floats.placement(make(flat))) == [("FAIL", "placement")] * 2
    assert floats.placement(make(doc(FIG % ("!t", "Ok.", "a"), FIG % ("t", "Ok.", "b")))) == []
    assert floats.placement(make(doc(FIG % ("t", "A.", "a"), "\\appendix", FIG % ("H", "B.", "b")))) == []


def test_removed_original_figure_fails_unless_approved():
    base = doc(FIG % ("t", "A.", "a"), FIG % ("t", "B.", "b"))
    draft = doc(FIG % ("t", "A.", "a"))
    assert levels(floats.removed(make(draft, base))) == [("FAIL", "removed")]
    assert floats.removed(make(draft, base, approved_removals=["fig:b"])) == []


def test_tables_and_caption_position():
    table = doc("\\begin{table}[t]\n\\small\n\\begin{tabular}{l|r}\n\\hline\na & b\n\\end{tabular}\n"
                "\\caption{T.}\\label{tab:x}\n\\end{table}")
    found = levels(floats.tables(make(table)) + floats.caption_position(make(table)))
    assert ("WARN", "table-font") in found
    assert ("FAIL", "caption-position") in found
