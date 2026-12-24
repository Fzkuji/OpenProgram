"""Reading and changing one place of a Word, PowerPoint or Excel file with the ``office-files`` skill, and the viewer's names of places."""
from __future__ import annotations

import importlib
import sys
import zipfile

import pytest

from openprogram.extensions.skills import loader

SCRIPTS = loader.BUILTIN_DIR / "office-files" / "scripts"
NAMES = ("ooxml", "formulas", "recalculate", "markup", "paragraphs", "cells", "places", "word", "excel", "powerpoint", "check")

#: Paragraphs as Word writes them: runs cut anywhere, a link, a tracked change, a field, a note, a bookmark and a text box twice.
BODY = """
<w:p w14:paraId="0A" w:rsidR="00"><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:bookmarkStart w:id="7" w:name="_Toc1"/><w:r><w:t>Sum</w:t></w:r><w:r w:rsidRPr="01"><w:t>mary</w:t></w:r><w:bookmarkEnd w:id="7"/></w:p>
<w:p><w:r><w:t xml:space="preserve">Sales grew by </w:t></w:r><w:r><w:rPr><w:b/><w:color w:val="C00000"/></w:rPr><w:t>12 %</w:t></w:r><w:r><w:t xml:space="preserve"> in </w:t></w:r><w:hyperlink w:anchor="_Toc1"><w:r><w:rPr><w:u w:val="single"/></w:rPr><w:t>the north</w:t></w:r></w:hyperlink><w:r><w:t>.</w:t></w:r></w:p>
<w:p><w:r><w:t xml:space="preserve">Old </w:t></w:r><w:del w:id="8" w:author="A"><w:r><w:delText>and gone </w:delText></w:r></w:del><w:ins w:id="9" w:author="A"><w:r><w:t>new</w:t></w:r></w:ins><w:r><w:t xml:space="preserve">, page </w:t></w:r><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> PAGE </w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>3</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>
<w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="100"/><w:gridCol w:w="100"/></w:tblGrid><w:tr><w:tc><w:p><w:r><w:t>North</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>1,200</w:t></w:r></w:p><w:p><w:r><w:t>second</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
<w:p><w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wps:txbx><w:txbxContent><w:p><w:r><w:t>In the box</w:t></w:r></w:p></w:txbxContent></wps:txbx></w:drawing></mc:Choice><mc:Fallback><w:pict><v:textbox><w:txbxContent><w:p><w:r><w:t>In the box</w:t></w:r></w:p></w:txbxContent></v:textbox></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>
<w:p><w:r><w:t>Last</w:t></w:r></w:p>
"""
SPACES = ('xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
          'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" xmlns:v="urn:schemas-microsoft-com:vml" mc:Ignorable="w14" ')


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    yield {name: importlib.import_module(name) for name in NAMES}
    for name in NAMES:
        sys.modules.pop(name, None)


@pytest.fixture
def report(scripts, tmp_path):
    doc = scripts["word"].Document("Report")
    doc.running(header="Internal")
    doc.text("GONE")
    doc.save(tmp_path / "plain.docx")
    xml = scripts["ooxml"].part(tmp_path / "plain.docx", "word/document.xml")
    start, end = xml.index("<w:body>") + 8, xml.index("<w:sectPr>")
    new = xml[:start].replace("<w:document ", f"<w:document {SPACES}", 1) + BODY.replace("\n", "") + xml[end:]
    scripts["places"].saved(tmp_path / "plain.docx", tmp_path / "in.docx", {**_parts(tmp_path / "plain.docx"), "word/document.xml": new.encode()})
    assert scripts["check"].problems(tmp_path / "in.docx") == []
    return tmp_path / "in.docx"


def _parts(path):
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _xml(path, part="word/document.xml"):
    return _parts(path)[part].decode()


def test_a_place_of_a_word_document_reads_as_the_viewer_shows_it(scripts, report):
    places = scripts["places"]
    assert places.read(report, "p1") == [("p1", "Summary")]
    assert places.read(report, "p2-p3") == [("p2", "Sales grew by 12 % in the north."), ("p3", "Old new, page \ufffc")]
    assert places.read(report, "header1:p1")[0][1] == "Internal"
    assert places.read(report, "p8") == [("p8", "In the box")]
    for wrong in ("p99", "Sheet1!A1", "slide1", "footer9:p1"):
        with pytest.raises(ValueError):
            places.read(report, wrong)


def _shown(payload) -> dict[str, str]:
    """Every place the viewer names, with what it shows there."""
    found = {}
    blocks = list(payload.get("blocks", []))
    for slide in payload.get("slides", []):
        blocks += [*slide["blocks"], {"place": slide["title_place"], "text": slide["title"]}, {"place": slide["notes_place"], "text": slide["notes"]}]
    for block in blocks:
        cells = zip(sum(block["places"], []), sum(block["rows"], [])) if "places" in block else [(block.get("place", ""), block.get("text", ""))]
        found |= {place: text for place, text in cells if place}
    return found


def test_the_viewer_and_the_skill_name_the_same_places(scripts, report, tmp_path):
    from openprogram.interfaces.server.routes.files.office_fallback import extract_office_preview

    places = scripts["places"]
    payload = extract_office_preview(report)
    assert payload["changeable"] and payload["notes"][payload["note_places"].index("header1:p1")] == "[page header] Internal"
    shown = _shown(payload)
    assert shown["p2"].startswith("Sales grew by 12 %") and shown["p5-p6"] == "1,200 / second" and shown["p7-p9"] == "[text box: In the box]"
    for place, text in shown.items():
        for _place, said in places.read(report, place):
            assert said.replace("\ufffc", "").split("  ")[0].strip()[:12] in text or not said.strip("\ufffc")
    deck = scripts["powerpoint"].Deck("Deck")
    deck.cover("Title", "Team")
    deck.table("Table", [["Region", "Sales"], ["North", "1"]])
    deck.bullets("Growth", ["One", "Two"], notes="Say this")
    deck.save(tmp_path / "in.pptx")
    shown = _shown(extract_office_preview(tmp_path / "in.pptx"))
    assert {"Title", "Team", "North", "Growth", "Two", "Say this"} <= set(shown.values())
    for place, text in shown.items():
        assert "\n".join(said for _place, said in places.read(tmp_path / "in.pptx", place)) == text, place


def test_words_are_found_with_their_place(scripts, report, book):
    places = scripts["places"]
    assert places.find(report, "THE NORTH") == [("p2", "Sales grew by 12 % in the north.")]
    assert places.find(book, "south") == [("'Sales 2026'!A3", "South")] and len(places.find(report, "")) > 8


def test_a_change_leaves_every_other_byte_and_the_formats_of_the_words_that_stay(scripts, report, tmp_path):
    places, out = scripts["places"], tmp_path / "out.docx"
    told = places.change(report, out, {"p2": "Sales grew by 15 % in the north and the west."}, expected={"p2": "Sales grew by 12 % in the north."})
    assert told == ["p2: 'Sales grew by 12 % in the north.' -> 'Sales grew by 15 % in the north and the west.'"]
    old, new = _parts(report), _parts(out)
    assert [name for name in old if old[name] != new[name]] == ["word/document.xml"]
    before, after = _xml(report), _xml(out)
    cut = before.index("Sales grew") - 100
    assert after[:cut] == before[:cut] and after[after.index("Old "):] == before[before.index("Old "):]
    assert '<w:b/><w:color w:val="C00000"/></w:rPr><w:t>15 %</w:t>' in after
    assert '<w:hyperlink w:anchor="_Toc1"><w:r><w:rPr><w:u w:val="single"/></w:rPr><w:t>the north</w:t></w:r></w:hyperlink><w:r><w:t xml:space="preserve"> and the west.</w:t>' in after


def test_a_file_that_changed_in_the_meantime_is_not_changed(scripts, report, tmp_path):
    with pytest.raises(ValueError, match="read it again"):
        scripts["places"].change(report, tmp_path / "out.docx", {"p2": "x"}, expected={"p2": "Another text"})
    assert not (tmp_path / "out.docx").exists()


def test_fields_tracked_changes_and_bookmarks_stay(scripts, report, tmp_path):
    scripts["places"].change(report, tmp_path / "out.docx", {"p1": "Overview", "p3": "Old newer, page"})
    xml = _xml(tmp_path / "out.docx")
    assert '<w:bookmarkStart w:id="7" w:name="_Toc1"/><w:r><w:t>Overview</w:t></w:r><w:bookmarkEnd w:id="7"/>' in xml
    assert " PAGE " in xml and "and gone " in xml and '<w:ins w:id="9" w:author="A"><w:r><w:t>newer</w:t></w:r></w:ins>' in xml


def test_a_text_box_changes_in_both_of_its_copies(scripts, report, tmp_path):
    scripts["places"].change(report, tmp_path / "out.docx", {"p8": "On the side"})
    assert _xml(tmp_path / "out.docx").count("On the side") == 2


def test_paragraphs_are_added_and_deleted(scripts, report, tmp_path):
    places = scripts["places"]
    places.change(report, tmp_path / "a.docx", {"p10": ["Last", "And one more", "The end"], "p2": None, "p5-p6": None})
    xml = _xml(tmp_path / "a.docx")
    assert "Sales grew" not in xml and "1,200" not in xml and "second" not in xml
    assert xml.index("And one more") < xml.index("The end") < xml.index("<w:sectPr>")
    assert scripts["check"].problems(tmp_path / "a.docx") == []  # the cell keeps a paragraph
    places.change(report, tmp_path / "b.docx", {"p1": ["One", "Two"]})
    xml = _xml(tmp_path / "b.docx")
    assert xml.count('<w:pStyle w:val="Heading1"/>') == 2 and xml.count("paraId") == 1 and xml.count('w:name="_Toc1"') == 1


def test_a_paragraph_that_holds_one_end_of_a_field_is_not_deleted(scripts, tmp_path):
    doc = scripts["word"].Document("Report")
    doc.contents()
    doc.heading("One")
    doc.heading("Two")
    doc.save(tmp_path / "in.docx")
    with pytest.raises(ValueError, match="table of contents"):
        scripts["places"].change(tmp_path / "in.docx", tmp_path / "out.docx", {"p2": None})


def test_a_look_is_given_to_the_words_named(scripts, report, tmp_path):
    places = scripts["places"]
    places.format(report, tmp_path / "out.docx", {"p2": {"bold": True, "color": "00aa00", "size": 14, "only": "grew by"}, "p1": {"align": "center"}})
    xml = _xml(tmp_path / "out.docx")
    assert '<w:rPr><w:b/><w:bCs/><w:color w:val="00AA00"/><w:sz w:val="28"/><w:szCs w:val="28"/></w:rPr><w:t>grew by</w:t>' in xml
    assert '<w:pStyle w:val="Heading1"/><w:jc w:val="center"/>' in xml
    with pytest.raises(ValueError, match="does not say"):
        places.format(report, tmp_path / "b.docx", {"p2": {"bold": True, "only": "elsewhere"}})


def test_other_xml_takes_the_place_of_a_paragraph_and_a_fault_leaves_no_file(scripts, report, tmp_path):
    places = scripts["places"]
    held = places.xml(report, "p10")
    places.change(report, tmp_path / "out.docx", {"p10": places.Xml(held.replace("Last", "First").replace("<w:p>", '<w:p><w:pPr><w:jc w:val="right"/></w:pPr>'))})
    assert places.read(tmp_path / "out.docx", "p10") == [("p10", "First")]
    with pytest.raises(ValueError, match="no style Missing"):
        places.change(report, tmp_path / "bad.docx", {"p10": places.Xml('<w:p><w:pPr><w:pStyle w:val="Missing"/></w:pPr></w:p>')})
    assert not (tmp_path / "bad.docx").exists()


def test_a_slide_changes_at_one_paragraph(scripts, tmp_path):
    deck = scripts["powerpoint"].Deck("Deck")
    deck.cover("Title", "Team")
    deck.bullets("Growth", ["Two **new** shops", "Second"], notes="Say this")
    deck.table("Table", [["Region", "Sales"], ["North", "1"]])
    deck.save(tmp_path / "in.pptx")
    places = scripts["places"]
    said = places.read(tmp_path / "in.pptx", "slide2")
    at = {text: place for place, text in said}
    places.change(tmp_path / "in.pptx", tmp_path / "out.pptx", {at["Second"]: ["Second", "Third"], "notes2:p1": "Say that"})
    assert [text for _place, text in places.read(tmp_path / "out.pptx", "slide2") if text][:4] == ["Growth", said[1][1], "Second", "Third"]
    assert "Say that" in [text for _place, text in places.read(tmp_path / "out.pptx", "notes2")]
    old, new = _parts(tmp_path / "in.pptx"), _parts(tmp_path / "out.pptx")
    assert {name for name in old if old[name] != new[name]} == {"ppt/slides/slide2.xml", "ppt/notesSlides/notesSlide2.xml"} & set(old) or len(
        {name for name in old if old[name] != new[name]}) == 2
    places.format(tmp_path / "in.pptx", tmp_path / "look.pptx", {at["Growth"]: {"italic": True, "color": "112233", "font": "Arial", "size": 30, "align": "right"}})
    assert scripts["check"].problems(tmp_path / "look.pptx") == []


@pytest.fixture
def book(scripts, tmp_path):
    book = scripts["excel"].Workbook("Sales")
    sheet = book.sheet("Sales 2026", [["Region", "Sales", "Share"], ["North", 1200, "=B2/B$4"], ["South", 900, "=B3/B$4"], ["Total", "=SUM(B2:B3)", "=SUM(C2:C3)"]],
                       total=True, formats={"C": "0.0%"})
    sheet.chart("column", "Sales", "A2:A3", {"Sales": "B2:B3"}, at="F2")
    book.save(tmp_path / "in.xlsx")
    return tmp_path / "in.xlsx"


def test_cells_change_and_the_formulas_and_charts_follow(scripts, book, tmp_path):
    places = scripts["places"]
    assert places.read(book, "'Sales 2026'!B3:C4") == [("'Sales 2026'!B3", "900"), ("'Sales 2026'!C3", "=B3/B$4"), ("'Sales 2026'!B4", "=SUM(B2:B3)"), ("'Sales 2026'!C4", "=SUM(C2:C3)")]
    told = places.change(book, tmp_path / "out.xlsx", {"'Sales 2026'!B3": 1800, "Sales 2026!A2": "Far north"}, expected={"'Sales 2026'!B3": "900"})
    assert told[-1].startswith("4 of 4 formulas")
    from openprogram.programs.tools.files import _office
    with _office.opened(str(tmp_path / "out.xlsx"), "out.xlsx") as reader:
        rows = dict(reader.rows(reader.sheets[0].key))
        chart = reader.extras(reader.sheets[0].key).charts[0][2]
    assert rows[4][2].value == "3000" and rows[2][1].value == "Far north" and "Far north=1200" in chart and "South=1800" in chart
    with pytest.raises(ValueError, match="3 rows of 1"):
        places.change(book, tmp_path / "b.xlsx", {"'Sales 2026'!B2:B4": [1, 2]})


def test_cells_get_another_look_and_keep_their_number_format(scripts, book, tmp_path):
    scripts["places"].format(book, tmp_path / "out.xlsx", {"'Sales 2026'!C2:D3": {"bold": True, "fill": "FFFF00", "color": "FF0000"}, "'Sales 2026'!B2": {"number": "0.000"}})
    cells = scripts["cells"].Book(_parts(tmp_path / "out.xlsx"))
    styles = scripts["markup"].Part(cells.parts["xl/styles.xml"]).root
    xml = cells.parts[cells.sheets["Sales 2026"]].decode()
    import re
    own = styles.child("cellXfs").children()[int(re.search(r'<c r="C2" s="(\d+)"|<c r="C2"[^>]* s="(\d+)"', xml)[1])]
    code = {node.get("numFmtId"): node.get("formatCode") for node in styles.walk() if node.local == "numFmt"}
    assert code[own.get("numFmtId")] == "0.0%"
    assert styles.child("fonts").children()[int(own.get("fontId"))].child("b") is not None
    assert "0.000" in code.values() and 'r="D3"' in xml


def test_the_look_of_a_place_differs_only_where_the_format_was_changed(scripts, report, book, tmp_path):
    places = scripts["places"]
    before = places.looks(report)
    places.format(report, tmp_path / "bold.docx", {"p2": {"bold": True}})
    after = places.looks(tmp_path / "bold.docx")
    assert before.keys() == after.keys() and [place for place in before if before[place] != after[place]] == ["p2"]
    cells = places.looks(book)
    places.format(book, tmp_path / "red.xlsx", {"'Sales 2026'!B2": {"color": "C00000"}})
    now = places.looks(tmp_path / "red.xlsx")
    assert [place for place in now if now[place] != cells.get(place)] == ["Sales 2026!2:2"]
