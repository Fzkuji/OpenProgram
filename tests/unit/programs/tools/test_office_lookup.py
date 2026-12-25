"""The place in the file that is selected in the ONLYOFFICE editor: taken only when it alone fits."""
from __future__ import annotations

import hashlib
import importlib
import sys
import zipfile

import pytest

from openprogram.extensions.skills import loader
from openprogram.interfaces.server.routes.files.office_fallback import OfficeFallbackError, find_office_place

SCRIPTS = loader.BUILTIN_DIR / "office-files" / "scripts"
NAMES = ("ooxml", "formulas", "recalculate", "markup", "paragraphs", "cells", "places", "word", "excel", "powerpoint", "check")
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    yield {name: importlib.import_module(name) for name in NAMES}
    for name in NAMES:
        sys.modules.pop(name, None)


def _p(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def _docx(path, body: str, headers: tuple[str, ...] = ()):
    kinds = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr("_rels/.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="{kinds}/officeDocument" Target="word/document.xml"/></Relationships>')
        archive.writestr("word/document.xml", f"<w:document {W}><w:body>{body}</w:body></w:document>")
        archive.writestr("word/_rels/document.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                         + "".join(f'<Relationship Id="h{n}" Type="{kinds}/header" Target="header{n}.xml"/>' for n in range(1, len(headers) + 1)) + "</Relationships>")
        for number, text in enumerate(headers, 1):
            archive.writestr(f"word/header{number}.xml", f"<w:hdr {W}>{_p(text)}</w:hdr>")
    return path


def _word(path, paragraphs, before=None, after=None, text="", kind="text"):
    around = {} if before is None else {"before": before, "after": after}
    found = find_office_place(path, path.name, {"touched": True, "kind": kind, "text": text, "paragraphs": paragraphs, **around})
    return [place["place"] for place in found["places"]], found["certain"], found


def test_a_paragraph_that_alone_fits_is_certain(tmp_path):
    path = _docx(tmp_path / "a.docx", _p("Summary") + _p("") + _p("Sales  fell") + "<w:tbl><w:tr><w:tc>" + _p("North") + _p("second") + "</w:tc></w:tr></w:tbl>" + _p("End"))
    # Spaces and line breaks may differ; an empty paragraph is counted in the file and told by nobody.
    places, certain, found = _word(path, ["Sales\u00a0fell\r"], ["Summary"], ["North", "second", "End"], text="fell")
    assert (places, certain) == (["p3"], True)
    assert found["places"][0] == {"place": "p3", "words": "Sales  fell", "selection": "fell", "before": "Summary", "after": "North"}
    assert found["revision"] == hashlib.sha256(path.read_bytes()).hexdigest() and found["changeable"]
    places, certain, found = _word(path, ["Sales fell", "North"], ["Summary"], ["second", "End"], text="Sales fell\nNorth")
    assert (places, certain, "selection" in found["places"][0]) == (["p3-p4"], True, False)
    # One paragraph of a cell, not the whole cell.
    assert _word(path, ["second"], ["North"], ["End"])[:2] == (["p5"], True)


def test_places_that_say_the_same_are_told_apart_by_what_stands_around_them_or_offered(tmp_path):
    rows = ["Total", "1", "Total", "2", "Total", "1", "Total", "3"]
    path = _docx(tmp_path / "a.docx", "".join(map(_p, rows)))
    assert _word(path, ["Total"], ["2", "Total", "1"], ["1", "Total", "3"])[:2] == (["p5"], True)
    # All three may be meant as soon as something the editor told does not agree.
    assert _word(path, ["Total"], ["Total", "1"], ["1", "Total"])[1] is False
    places, certain, _ = _word(path, ["1"], ["Total"], ["Total"])
    assert (places, certain) == (["p2", "p6"], False)
    assert _word(path, ["Total"])[:2] == (["p1", "p3", "p5", "p7"], False), "without the surroundings nothing is certain"
    many = _docx(tmp_path / "b.docx", _p("x") * 9)
    places, certain, found = _word(many, ["x"])
    assert (places, certain, found["near"]) == ([], False, "p1")


def test_a_single_fit_with_other_surroundings_is_offered_and_not_taken(tmp_path):
    # The paragraph that is meant reads differently in the file, and another one happens to say the same.
    path = _docx(tmp_path / "a.docx", _p("One") + "<w:p><w:r><w:t>Sum</w:t><w:t> a</w:t></w:r></w:p>" + _p("Two") + _p("Three") + _p("Sum") + _p("Four"))
    assert _word(path, ["Sum"], ["One"], ["Two"])[:2] == (["p5"], False)
    places, certain, found = _word(path, ["Gone"], ["Two"], ["Three"])
    assert (places, certain, found["near"]) == ([], False, "p3")
    assert _word(path, ["Sum"], ["Three", "Two"], ["Four"], kind="drawing")[1] is False, "a picture is not the paragraph it stands in"


def test_two_page_headers_that_say_the_same_are_both_offered(tmp_path):
    path = _docx(tmp_path / "a.docx", _p("Text"), headers=("Internal", "Internal"))
    assert _word(path, ["Internal"])[:2] == (["header1:p1", "header2:p1"], False)


def test_tracked_changes_read_either_way(tmp_path):
    body = _p("Before") + '<w:p><w:r><w:t>Old </w:t></w:r><w:del w:id="1"><w:r><w:delText>gone </w:delText></w:r></w:del><w:ins w:id="2"><w:r><w:t>new</w:t></w:r></w:ins></w:p>'
    path = _docx(tmp_path / "a.docx", body)
    for said in ("Old new", "Old gone new"):
        assert _word(path, [said], ["Before"], [], text=said)[:2] == (["p2"], True)


def test_the_place_is_the_one_the_skill_reads(scripts, tmp_path):
    doc = scripts["word"].Document("Report")
    doc.heading("Sales")
    doc.text("They grew.")
    doc.table([["Region", "Sales"], ["North", "1"]])
    doc.save(tmp_path / "in.docx")
    file = tmp_path / "in.docx"
    places, certain, found = _word(file, ["North"], ["Sales", "Region", "They grew."], ["1"])
    assert certain and scripts["places"].read(file, places[0]) == [(places[0], "North")]


@pytest.fixture
def deck(scripts, tmp_path):
    deck = scripts["powerpoint"].Deck("Deck")
    deck.cover("Title", "Team")
    deck.table("Figures", [["Region", "Sales"], ["North", "1"], ["South", "1"]])
    deck.bullets("Growth", ["One", "Two", "Two and more"], notes="Say this")
    deck.save(tmp_path / "in.pptx")
    return tmp_path / "in.pptx"


def _slides(path, **selection):
    found = find_office_place(path, path.name, {"touched": True, **selection})
    return [(place["place"], place["words"]) for place in found["places"]], found["certain"], found["near"]


def test_a_text_on_a_slide_is_found_on_that_slide_alone(scripts, deck):
    read = scripts["places"].read
    places, certain, _ = _slides(deck, kind="text", slides=[3], text="Tw", paragraph="Two", within=["One", "Two", "Two and more"])
    assert ([words for _place, words in places], certain) == (["Two", "Two and more"], False), "the letters occur twice"
    places, certain, _ = _slides(deck, kind="text", slides=[3], text="", paragraph="Two", within=["One", "Two", "Two and more"])
    assert certain and places == read(deck, places[0][0]) and places[0][1] == "Two"
    places, certain, _ = _slides(deck, kind="shapes", slides=[3], text="One\nTwo\nTwo and more")
    assert certain and [words for _place, words in read(deck, places[0][0])] == ["One", "Two", "Two and more"]
    assert _slides(deck, kind="text", slides=[2], text="1")[1] is False, "two cells say it"
    assert _slides(deck, kind="text", slides=[1], text="Two") == ([], False, "slide1")
    places, certain, _ = _slides(deck, kind="none", slides=[3], text="Say this")
    assert certain and places == [("notes3:p1", "Say this")]
    assert _slides(deck, kind="text", slides=[3], text="Two and", within=["Another shape"])[1] is False


def test_slides_are_named_whole_when_they_are_what_is_selected(deck):
    places, certain, _ = _slides(deck, kind="slides", slides=[2])
    assert certain and places[0][0] == "slide2" and places[0][1].startswith("Figures\nRegion\nSales")
    assert [place for place, _words in _slides(deck, kind="slides", slides=[1, 3])[0]] == ["slide1", "slide3"]
    assert _slides(deck, kind="slides", slides=[1, 3])[1] is False
    for selection in ({"kind": "shapes", "text": ""}, {"kind": "none"}):
        places, certain, _ = _slides(deck, slides=[2], **selection)
        assert places[0][0] == "slide2" and not certain, "a picture has no place of its own"
    assert _slides(deck, kind="text", slides=[9], text="One") == ([], False, "")


@pytest.fixture
def book(scripts, tmp_path):
    book = scripts["excel"].Workbook("Sales")
    book.sheet("Sales 2026", [["Region", "Q1"], ["North", 1200], ["South", 900], ["Total", "=SUM(B2:B3)"]])
    book.sheet("Notes", [["Text"]])
    book.save(tmp_path / "in.xlsx")
    return tmp_path / "in.xlsx"


def _cells(path, **selection):
    found = find_office_place(path, path.name, {"touched": True, "kind": "text", **selection})
    return [(place["sheet"], place["range"], place["words"]) for place in found["places"]], found["certain"]


def test_cells_are_named_by_their_sheet_and_range(scripts, book):
    places, certain = _cells(book, sheet="Sales 2026", areas=["A2"], first="North")
    assert certain and places == [("Sales 2026", "A2", "North")]
    places, certain = _cells(book, sheet="Sales 2026", areas=["$A$2:$B$3"], first="North")
    assert certain and places[0][1:] == ("A2:B3", "A2: North\nB2: 1200\nA3: South\nB3: 900")
    assert _cells(book, sheet="Sales 2026", areas=["B2"], first="1.200,00")[1], "numbers are shown in many ways"
    places, certain = _cells(book, sheet="Sales 2026", areas=["B:B"], first="Q1")
    last = int(places[0][1].rpartition("B")[2])
    assert certain and places[0][1].startswith("B1:B") and last < 50, "a column ends where the sheet does"
    assert scripts["places"].read(book, f"'Sales 2026'!{places[0][1]}")


def test_cells_that_do_not_fit_are_not_taken(book):
    assert _cells(book, sheet="Sales 2026", areas=["A2"], first="West")[1] is False
    assert _cells(book, sheet="Sales 2026", areas=["D9"], first="West")[1] is False
    places, certain = _cells(book, sheet="Sales 2026", areas=["A2", "B3"], first="North")
    assert ([place[1] for place in places], certain) == (["A2", "B3"], False)
    for selection in ({"sheet": "Sales", "areas": ["A2"]}, {"sheet": "Sales 2026", "areas": ["A2", ""]}, {"sheet": "Sales 2026"},
                      {"sheet": "Sales 2026", "areas": ["A2"], "kind": "drawing"}, {"sheet": 3, "areas": "A2"}):
        assert _cells(book, **selection) == ([], False), selection


def test_other_formats_and_damaged_files_give_no_place(tmp_path):
    from pathlib import Path

    odt = Path(__file__).resolve().parents[3] / "e2e" / "web" / "files" / "fixtures" / "office-baseline.odt"
    found = find_office_place(odt, odt.name, {"touched": True, "paragraphs": ["x"]})
    assert (found["changeable"], found["places"]) == (False, [])
    (tmp_path / "a.docx").write_bytes(b"PK\x03\x04 cut off")
    with pytest.raises(OfficeFallbackError):
        find_office_place(tmp_path / "a.docx", "a.docx", {"paragraphs": ["x"]})
    path = _docx(tmp_path / "b.docx", _p("x"))
    assert find_office_place(path, "b.docx", {"text": 5, "paragraphs": [None, 3], "before": "x"})["places"] == []
