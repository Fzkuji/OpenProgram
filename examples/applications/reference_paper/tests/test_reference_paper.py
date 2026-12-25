"""Synthetic role replies; no provider, credentials or input files."""

import pytest

from openprogram import script_roles

from .. import write_paper_section
from ..checks import inspect_draft
from ..workflow import editor, reviewer, selector, writer

PLAN = dict(role="method", point="PLAN_ONLY", lead=["F00001"], bounds=[], reserve=[], missing="")
OK = dict(issues=[], compared=["F00001"])
KEEP = {"edits": []}
NOTES = "Sort by score and keep 3 items."
DRAFT = "We retain 3 items after sorting by score."
OTHER = "We keep the 3 highest-scoring items."


def _vote(winner: str) -> dict:
    return dict(winner=winner, reason="Clearer criterion.", issues={"A": [], "B": []})


def test_evidence_selection_and_repair() -> None:
    with script_roles({
        selector: [dict(PLAN, reserve=["F00002"])],
        writer: [{"text": "Keep 9 items."}, {"text": DRAFT}],
        reviewer: [dict(OK, compared=["F00001", "F00002"])],
        editor: [KEEP, KEEP],
    }) as calls:
        result = write_paper_section("Methods", NOTES + "\n\nRESERVED", reference="STYLE_ONLY 9",
                                     before="PREVIOUS", after="NEXT")
    assert result == DRAFT
    first, repair = calls[writer]
    assert "RESERVED" not in first.text and "RESERVED" in repair.text
    assert all(marker in first.text for marker in ("STYLE_ONLY", "PREVIOUS", "NEXT"))
    assert "Numbers without evidence" in repair.text
    assert "STYLE_ONLY" not in calls[reviewer][0].text
    assert all(not call.history_text for requests in calls.values() for call in requests)


@pytest.mark.parametrize("reverse,expected", [("A", OTHER), ("B", DRAFT), ("tie", DRAFT)])
def test_independent_challenger_must_win_both_orders(reverse: str, expected: str) -> None:
    with script_roles({
        selector: [PLAN], writer: [{"text": DRAFT}, {"text": OTHER}], editor: [KEEP, KEEP],
        reviewer: [OK, OK, _vote("B"), _vote(reverse)],
    }) as calls:
        assert write_paper_section("Methods", NOTES, compete=True) == expected
    challenger = calls[writer][1]
    assert not challenger.history_text and "PLAN_ONLY" not in challenger.text and DRAFT not in challenger.text
    first, second = calls[reviewer][-2:]
    assert first.text.index(DRAFT) < first.text.index(OTHER)
    assert second.text.index(OTHER) < second.text.index(DRAFT)


def test_edit_rounds_keep_last_accepted_version() -> None:
    edit = dict(at=1, count=1, text=OTHER, reason="State the criterion.", facts=["F00001"])
    with script_roles({
        selector: [PLAN], writer: [{"text": DRAFT}],
        editor: [{"edits": [edit]}, {"edits": [dict(edit, text="We keep the highest-scoring items.")]}],
        reviewer: [OK, OK, _vote("B"), _vote("A")],
    }) as calls:
        assert write_paper_section("Methods", NOTES) == OTHER
    assert OTHER in calls[editor][1].text


def test_edit_cannot_borrow_a_number_from_an_uncited_note() -> None:
    edit = dict(at=1, count=1, text=OTHER, reason="Clarify sorting.", facts=["F00002"])
    with script_roles({
        selector: [dict(PLAN, bounds=["F00002"])], writer: [{"text": DRAFT}],
        editor: [{"edits": [edit]}, KEEP], reviewer: [dict(OK, compared=["F00001", "F00002"])],
    }):
        assert write_paper_section("Methods", NOTES + "\n\nPrefer higher scores.") == DRAFT


def test_publication_reconstructs_without_notes_and_requires_complete_review() -> None:
    reading = dict(claim="Selection", support=["3 items"], ambiguities=[])
    with script_roles({
        selector: [dict(PLAN, bounds=["F00002"])], writer: [{"text": DRAFT}],
        reviewer: [reading, OK],
    }) as calls, pytest.raises(ValueError, match="every note"):
        write_paper_section("Methods", NOTES + "\n\nNOTE_ONLY", publication=True)
    blind, check = calls[reviewer]
    assert DRAFT in blind.text and "NOTE_ONLY" not in blind.text and not blind.history_text
    assert "NOTE_ONLY" in check.text and "Selection" in check.text and not check.history_text


def test_publication_repairs_and_returns_without_voting() -> None:
    reading = dict(claim="Selection", support=[], ambiguities=[])
    with script_roles({
        selector: [PLAN], writer: [{"text": DRAFT}, {"text": OTHER}],
        reviewer: [reading, dict(OK, issues=["Specify score direction."]), reading, OK],
    }) as calls:
        assert write_paper_section("Methods", NOTES, publication=True) == OTHER
    assert "Specify score direction." in calls[writer][1].text
    assert not calls[editor]


def test_unsupported_draft_stops_after_two_repairs() -> None:
    with script_roles({selector: [PLAN], writer: [{"text": "Keep 9 items."}] * 3}), \
            pytest.raises(ValueError, match="after two repairs"):
        write_paper_section("Methods", NOTES)


def test_local_checks() -> None:
    notes = {"F00001": "arm,time (ms)\na,80\nb,60", "F00002": "Budget: 65 ms."}
    text = "Time fell 25% from 80 ms to 60 ms, 5 ms below the 65 ms budget."
    issues, proofs = inspect_draft(text, notes, "", "Markdown", "analysis")
    assert not issues and len(proofs) == 2
    assert inspect_draft(text.replace("25%", "26%"), notes, "", "Markdown", "analysis")[0]
    assert inspect_draft(text, notes, text, "Markdown", "analysis")[0]
    assert inspect_draft("# Method", notes, "", "LaTeX", "method")[0]


def test_invalid_requests_stop_before_model_calls() -> None:
    with script_roles({}):
        with pytest.raises(ValueError, match="notes"):
            write_paper_section("Methods", "")
        with pytest.raises(ValueError, match="not both"):
            write_paper_section("Methods", NOTES, compete=True, publication=True)
