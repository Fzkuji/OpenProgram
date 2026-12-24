"""The texts of a file taken out for a translation and put back, and the Word file made of a PDF, with the ``office-files`` skill."""
from __future__ import annotations

import datetime
import importlib
import re
import sys
import zipfile

import pytest

from openprogram.extensions.skills import loader

from .test_office_places import BODY, SPACES

SCRIPTS = loader.BUILTIN_DIR / "office-files" / "scripts"
NAMES = ("ooxml", "formulas", "recalculate", "markup", "paragraphs", "cells", "places", "sheet_names", "translate", "word", "excel", "powerpoint", "check",
         "pdf_text", "pdf_places", "pdf_to_word")


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    yield {name: importlib.import_module(name) for name in NAMES}
    for name in NAMES:
        sys.modules.pop(name, None)


def _parts(path):
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _other(text: str) -> str:
    """A translation: the words between the marks, each with a mark of its own."""
    return "".join(piece if re.fullmatch(r"</?\d+/?>", piece) else re.sub(r"[^\W\d_]+", lambda word: word[0][0].upper() + "ß", piece)
                   for piece in re.split(r"(</?\d+/?>)", text))


def _all(scripts, source, target, language="de"):
    texts = scripts["translate"].take(source)
    answer = scripts["translate"].put(source, target, {text: _other(text) for text in texts}, language)
    assert scripts["check"].problems(target) == []
    return texts, answer


@pytest.fixture
def report(scripts, tmp_path):
    doc = scripts["word"].Document("Annual report")
    doc.running(header="Internal paper", footer="Our company")
    doc.text("GONE")
    doc.save(tmp_path / "plain.docx")
    parts = _parts(tmp_path / "plain.docx")
    xml = parts["word/document.xml"].decode()
    start, end = xml.index("<w:body>") + 8, xml.index("<w:sectPr>")
    parts["word/document.xml"] = (xml[:start].replace("<w:document ", f"<w:document {SPACES}", 1) + BODY.replace("\n", "") + xml[end:]).encode()
    scripts["places"].saved(tmp_path / "plain.docx", tmp_path / "in.docx", parts)
    return tmp_path / "in.docx"


def test_a_document_is_translated_with_its_formats_links_fields_and_headers(scripts, report, tmp_path):
    texts, answer = _all(scripts, report, tmp_path / "out.docx")
    assert "Sales grew by <1>12 %</1> in <2>the north</2>." in texts and "Old new, page <1/>" in texts
    assert "Internal paper" in texts and "Our company\t<1/>" in texts and texts.count("In the box") == 1 and "1,200" not in texts
    assert answer["put"] == len(texts) and answer["left"] == {} and answer["remarks"] == []
    xml = _parts(tmp_path / "out.docx")["word/document.xml"].decode()
    assert '<w:b/><w:color w:val="C00000"/></w:rPr><w:t>12 %</w:t>' in xml and "INß TH".replace("TH", "") not in xml
    assert '<w:hyperlink w:anchor="_Toc1"><w:r><w:rPr><w:u w:val="single"/></w:rPr><w:t>Tß Nß</w:t></w:r></w:hyperlink>' in xml
    assert " PAGE " in xml and '<w:pStyle w:val="Heading1"/>' in xml and xml.count("Iß Tß Bß") == 2 and "1,200" in xml
    assert 'w:lang w:val="de"' in _parts(tmp_path / "out.docx")["word/styles.xml"].decode()
    assert "Annual" not in _parts(tmp_path / "out.docx")["docProps/core.xml"].decode()


def test_words_that_move_take_their_format_along(scripts, report, tmp_path):
    translate = scripts["translate"]
    answer = translate.put(report, tmp_path / "out.docx", {"Sales grew by <1>12 %</1> in <2>the north</2>.": "Im <2>Norden</2> stieg der Umsatz um <1>12 %</1>.",
                                                           "Last": "<1>Ende</1>"}, "de")
    xml = _parts(tmp_path / "out.docx")["word/document.xml"].decode()
    assert xml.index(">Norden<") < xml.index(">12 %<") and '<w:color w:val="C00000"/></w:rPr><w:t>12 %</w:t>' in xml
    assert "<w:t>Last</w:t>" in xml and "exactly once" in answer["left"]["Last"]  # a translation with other marks is not taken


def test_a_text_from_right_to_left_turns_its_paragraphs(scripts, report, tmp_path):
    scripts["translate"].put(report, tmp_path / "out.docx", {"Last": "الأخير"}, "ar")
    assert '<w:p><w:pPr><w:bidi/></w:pPr><w:r><w:rPr><w:rtl/></w:rPr><w:t>الأخير</w:t></w:r></w:p>' in _parts(tmp_path / "out.docx")["word/document.xml"].decode()
    assert scripts["check"].problems(tmp_path / "out.docx") == []


def test_a_presentation_keeps_its_slides_and_its_charts_follow(scripts, tmp_path):
    deck = scripts["powerpoint"].Deck("Sales review", footer="Our company")
    deck.cover("Sales grew", "The team")
    deck.bullets("Growth", ["Two **new** shops", ("Opened in July", 1)], notes="Say this")
    deck.table("The south", [["Region", "Sales"], ["North", "1,200"]])
    deck.chart("By month", "column", ["January", "February"], {"Turnover": [3, 4]}, takeaway="More")
    deck.save(tmp_path / "in.pptx")
    texts, answer = _all(scripts, tmp_path / "in.pptx", tmp_path / "out.pptx")
    assert {"Growth", "Say this", "Region", "January", "Turnover"} <= set(texts) and answer["left"] == {}
    from openprogram.programs.tools.files import _office
    with _office.opened(str(tmp_path / "out.pptx"), "out.pptx") as reader:
        said = "\n".join("\n".join(_office.block_lines(reader.slide(number).blocks)) + reader.slide(number).notes for number in range(1, reader.count + 1))
    assert "1,200" in said and "Jß=3" in said and "Sß Tß" in said and "Growth" not in said
    book = next(name for name in _parts(tmp_path / "out.pptx") if name.endswith(".xlsx"))
    (tmp_path / "held.xlsx").write_bytes(_parts(tmp_path / "out.pptx")[book])
    cells = scripts["cells"].Book(_parts(tmp_path / "held.xlsx"))
    assert "Jß" in cells.said(next(iter(cells.sheets)), 1, 1, 5, 5).values()  # the numbers behind the chart open with the same words


def test_a_slide_whose_text_grows_is_named(scripts, tmp_path):
    deck = scripts["powerpoint"].Deck("Deck")
    long = "A sentence of many words that fills the line of this slide well"
    deck.bullets("Title", [long, long + " again"])
    deck.save(tmp_path / "in.pptx")
    texts = scripts["translate"].take(tmp_path / "in.pptx")
    answer = scripts["translate"].put(tmp_path / "in.pptx", tmp_path / "out.pptx", {text: text + " " + text for text in texts}, "de")
    assert "slide 1 is more than a quarter longer" in answer["remarks"][0]


def test_a_workbook_keeps_its_numbers_when_its_words_change(scripts, tmp_path):
    book = scripts["excel"].Workbook("Sales")
    book.sheet("Sales", [["Region", "Day", "Sales", "Note", "Sum"], ["North", datetime.date(2026, 1, 1), 1200, "Good", '=SUMIFS(C2:C4,A2:A4,"North")'],
                         ["South", datetime.date(2026, 1, 2), 900, "SKU-123", '=IF(D2="Good",1,0)'], ["North", None, 5, "https://example.com/a", '=VLOOKUP("south",A2:C4,3,FALSE)']])
    book.save(tmp_path / "in.xlsx")
    texts, answer = _all(scripts, tmp_path / "in.xlsx", tmp_path / "out.xlsx")
    assert "North" in texts and "SKU-123" not in texts and not [text for text in texts if "example" in text]
    assert answer["remarks"] == ["New names of sheets, also in the formulas, charts and links of the file: Sales = Sß."]
    from openprogram.programs.tools.files import _office
    with _office.opened(str(tmp_path / "out.xlsx"), "out.xlsx") as reader:
        rows = dict(reader.rows(reader.sheets[0].key))
    assert [rows[row][5].value for row in (2, 3, 4)] == ["1205", "1", "900"] and '"Nß"' in rows[2][5].formula and rows[2][3].value == "1200"


def test_a_formula_that_compares_with_a_part_of_a_word_is_named(scripts, tmp_path):
    book = scripts["excel"].Workbook("Sales")
    book.sheet("Sales", [["Region", "Sales", "Sum"], ["North", 1200, '=SUMIFS(B2:B3,A2:A3,"Nor*")'], ["South", 900, "=1+1"]])
    book.save(tmp_path / "in.xlsx")
    texts = scripts["translate"].take(tmp_path / "in.xlsx")
    answer = scripts["translate"].put(tmp_path / "in.xlsx", tmp_path / "out.xlsx", {text: "x" + text for text in texts}, "de")
    assert "1 formula has another result than before (xSales!C2)" in answer["remarks"][-1]


def test_the_columns_of_a_table_choices_and_filters_follow_the_words(scripts, tmp_path):
    book = scripts["excel"].Workbook("Sales")
    book.sheet("Sales", [["Amount", "Total"], [1, 2], [3, 4]])
    book.save(tmp_path / "plain.xlsx")
    parts = _parts(tmp_path / "plain.xlsx")
    sheet = next(name for name in parts if name.startswith("xl/worksheets/sheet"))
    xml = re.sub(r"<autoFilter[^>]*/>", "", parts[sheet].decode())
    names = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    choices = '<dataValidations count="1"><dataValidation type="list" sqref="D1"><formula1>"Yes,No"</formula1></dataValidation></dataValidations>'
    xml = xml.replace("</sheetData>", "</sheetData>" + choices, 1).replace("</worksheet>", f'<tableParts count="1"><tablePart {names} r:id="rId9"/></tableParts></worksheet>')
    parts[sheet] = xml.encode()
    folder, _, name = sheet.rpartition("/")
    rels = f"{folder}/_rels/{name}.rels"
    link = '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/table" Target="/xl/tables/table1.xml"/>'
    parts[rels] = (parts[rels].decode().replace("</Relationships>", link + "</Relationships>") if rels in parts else
                   f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{link}</Relationships>').encode()
    parts["xl/tables/table1.xml"] = (b'<table xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" id="1" name="T" displayName="T" ref="A1:B3">'
                                     b'<autoFilter ref="A1:B3"/><tableColumns count="2"><tableColumn id="1" name="Amount"/><tableColumn id="2" name="Total"/></tableColumns></table>')
    kind = "application/vnd.openxmlformats-officedocument.spreadsheetml.table+xml"
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"</Types>", f'<Override PartName="/xl/tables/table1.xml" ContentType="{kind}"/></Types>'.encode())
    scripts["places"].saved(tmp_path / "plain.xlsx", tmp_path / "in.xlsx", parts)
    translated = {"Amount": "Betrag", "Total": "Betrag", "Yes": "Ja", "No": "Nein"}
    scripts["translate"].put(tmp_path / "in.xlsx", tmp_path / "out.xlsx", translated, "de")
    out = _parts(tmp_path / "out.xlsx")
    assert 'name="Betrag"' in out["xl/tables/table1.xml"].decode() and 'name="Betrag 2"' in out["xl/tables/table1.xml"].decode()
    assert scripts["cells"].Book(out).cell("Sales", 1, 2) == "Betrag 2" and "Ja,Nein" in out[sheet].decode()


def test_the_headers_of_printed_pages_and_threaded_comments_are_translated(scripts, tmp_path):
    book = scripts["excel"].Workbook("Sales")
    book.sheet("Sales", [["Amount"], [1]])
    book.save(tmp_path / "plain.xlsx")
    parts = _parts(tmp_path / "plain.xlsx")
    sheet = next(name for name in parts if name.startswith("xl/worksheets/sheet"))
    xml = re.sub(r"(?s)<headerFooter.*?</headerFooter>|<headerFooter[^>]*/>", "", parts[sheet].decode())
    given = '<headerFooter><oddHeader>&amp;L&amp;"Arial,Bold"&amp;14Our R&amp;&amp;D budget&amp;C&amp;D&amp;RPage &amp;P of &amp;N</oddHeader></headerFooter>'
    tail = xml.index("<drawing") if "<drawing" in xml else xml.index("</worksheet>")
    parts[sheet] = (xml[:tail] + given + xml[tail:]).encode()
    thread = '<threadedComment ref="A1" id="{%d}"><text>%s</text>%s</threadedComment>'
    parts["xl/threadedComments/threadedComment1.xml"] = ('<ThreadedComments xmlns="http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments">'
        + thread % (1, "Is this right?", "") + thread % (2, "@Ann please look", '<mentions><mention startIndex="0" length="4"/></mentions>') + "</ThreadedComments>").encode()
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"</Types>", b'<Override PartName="/xl/threadedComments/threadedComment1.xml" ContentType="application/vnd.ms-excel.threadedcomments+xml"/></Types>')
    scripts["places"].saved(tmp_path / "plain.xlsx", tmp_path / "in.xlsx", parts)
    translated = {"Our R&D budget": "2026 F&E-Budget", "Page": "Seite", "of": "von", "Is this right?": "Stimmt das?", "Amount": "Betrag"}
    assert set(translated) <= set(scripts["translate"].take(tmp_path / "in.xlsx"))
    scripts["translate"].put(tmp_path / "in.xlsx", tmp_path / "out.xlsx", translated, "de")
    out = _parts(tmp_path / "out.xlsx")
    assert ('&amp;L&amp;"Arial,Bold"&amp;14 2026 F&amp;&amp;E-Budget&amp;C&amp;D&amp;RSeite &amp;P von &amp;N' in out[sheet].decode().replace("&quot;", '"'))
    comments = out["xl/threadedComments/threadedComment1.xml"].decode()
    assert "Stimmt das?" in comments and "@Ann please look" in comments


def test_a_file_that_is_huge_when_unpacked_is_refused(scripts, tmp_path, monkeypatch):
    book = scripts["excel"].Workbook("B")
    book.sheet("Data", [["Region"], ["North"]])
    book.save(tmp_path / "in.xlsx")
    monkeypatch.setattr(scripts["ooxml"], "MAX_UNPACKED", 1000)
    for work in (lambda: scripts["translate"].take(tmp_path / "in.xlsx"), lambda: scripts["places"].read(tmp_path / "in.xlsx", "Data!A1")):
        with pytest.raises(ValueError, match="too large when it is unpacked"):
            work()


# ---- PDF ---------------------------------------------------------------------------------------------------


def _pdf(path, content: str, font: str = "Helvetica", pages: int = 1):
    """A PDF of these operators, as a program writes it that has only the fonts every reader knows."""
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, StreamObject

    writer = PdfWriter()
    for number in range(pages):
        page = writer.add_blank_page(595, 842)
        fonts = DictionaryObject()
        for key, name in (("/F1", font), ("/F2", font + "-Bold")):
            fonts[NameObject(key)] = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                                       NameObject("/BaseFont"): NameObject("/" + name), NameObject("/Encoding"): NameObject("/WinAnsiEncoding")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        stream = StreamObject()
        stream.set_data(content.replace("{page}", str(number + 1)).encode("cp1252"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(str(path))
    return path


LINES = ["Sales in the northern region grew by twelve percent in the", "third quarter, driven by two new shops that opened in July.",
         "The south stayed where it was, and nobody knows why it did."]
TEXT = "BT /F2 18 Tf 72 760 Td (Report) Tj /F1 11 Tf 0 -40 Td " + " 0 -14 Td ".join(f"({line}) Tj" for line in LINES) + " 0 -40 Td 1 0 0 rg [(An)-20(other)] TJ ( paragraph.) Tj ET 0 0 1 RG 72 500 m 500 500 l S"


def test_words_of_a_pdf_change_and_the_rest_of_the_paragraph_goes_on(scripts, tmp_path):
    places = scripts["pdf_places"]
    _pdf(tmp_path / "in.pdf", TEXT, pages=2)
    assert places.read(tmp_path / "in.pdf", 1) == ["Report", " ".join(LINES), "Another paragraph."]
    places.replace(tmp_path / "in.pdf", tmp_path / "out.pdf", 1, "twelve percent", "more than fifteen percent")
    said = places.read(tmp_path / "out.pdf", 1)
    assert said == ["Report", " ".join(LINES).replace("twelve percent", "more than fifteen percent"), "Another paragraph."]
    assert places.read(tmp_path / "out.pdf", 2)[1] == " ".join(LINES)
    seen = scripts["pdf_text"].read_page(__import__("pypdf").PdfReader(str(tmp_path / "out.pdf")).pages[0], None)
    assert max(char.right for char in seen.chars) < 72 + 320  # nothing runs out of the paragraph
    red = [char for char in seen.chars if char.paint and char.paint[-1][1] == b"rg"]
    assert "".join(char.text for char in red).startswith("Another")


def test_the_place_of_a_word_that_occurs_twice_is_asked_for(scripts, tmp_path):
    places = scripts["pdf_places"]
    _pdf(tmp_path / "in.pdf", TEXT)
    with pytest.raises(ValueError, match="4 times"):
        places.replace(tmp_path / "in.pdf", tmp_path / "out.pdf", 1, "the", "that")
    seen = scripts["pdf_text"].read_page(__import__("pypdf").PdfReader(str(tmp_path / "in.pdf")).pages[0], None)
    last = [char for char in seen.chars if char.text == "t" and char.y > 705][-1]
    assert last.x > 250
    with pytest.raises(ValueError, match="does not say"):
        places.replace(tmp_path / "in.pdf", tmp_path / "out.pdf", 1, "nowhere", "x")
    places.replace(tmp_path / "in.pdf", tmp_path / "out.pdf", 1, "the", "each", near=(last.x, last.y))
    assert "in the northern" in places.read(tmp_path / "out.pdf", 1)[1] and "percent in each third" in places.read(tmp_path / "out.pdf", 1)[1]


def test_a_text_that_does_not_fit_is_refused_and_leaves_no_file(scripts, tmp_path):
    _pdf(tmp_path / "in.pdf", TEXT)
    with pytest.raises(ValueError, match="room for about"):
        scripts["pdf_places"].replace(tmp_path / "in.pdf", tmp_path / "out.pdf", 1, "nobody knows why it did", "word " * 400)
    assert not (tmp_path / "out.pdf").exists()


def test_a_scanned_page_is_named_as_a_picture(scripts, tmp_path):
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(str(tmp_path / "in.pdf"))
    with pytest.raises(ValueError, match="no text"):
        scripts["pdf_to_word"].convert(tmp_path / "in.pdf", tmp_path / "out.docx")


def test_a_pdf_becomes_a_word_file_with_headings_paragraphs_and_tables(scripts, tmp_path):
    rows = " ".join(f"1 0 0 1 {x} {y} Tm ({text}) Tj" for y, cells in ((600, ("Region", "Sales", "Share")), (584, ("North", "1,200", "57 %")), (568, ("South", "900", "43 %")))
                    for x, text in zip((72, 200, 300), cells))
    content = TEXT.replace(" ET 0 0 1 RG", f" 0 g {rows} 1 0 0 1 280 30 Tm (Page {{page}} of 3) Tj ET 0 0 1 RG").replace("0 -40 Td 1 0 0 rg", "0 -30 Td 1 0 0 rg")
    _pdf(tmp_path / "in.pdf", content, pages=3)
    assert scripts["pdf_to_word"].convert(tmp_path / "in.pdf", tmp_path / "out.docx") == []
    assert scripts["check"].problems(tmp_path / "out.docx") == []
    from openprogram.programs.tools.files import _office
    with _office.opened(str(tmp_path / "out.docx"), "out.docx") as document:
        blocks = document.blocks
    assert blocks[0].heading == 1 and blocks[0].text == "Report" and blocks[1].text == " ".join(LINES)
    assert [block.rows for block in blocks if block.rows][0] == [["Region", "Sales", "Share"], ["North", "1,200", "57 %"], ["South", "900", "43 %"]]
    assert not [block for block in blocks if "Page 1 of" in block.text]


def test_a_signature_is_named_and_a_restriction_is_kept(scripts, report, tmp_path):
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, ByteStringObject, DictionaryObject, NameObject, TextStringObject

    _pdf(tmp_path / "in.pdf", TEXT)
    replace = scripts["pdf_places"].replace
    assert "signed" not in replace(tmp_path / "in.pdf", tmp_path / "out.pdf", 1, "two new shops", "three shops")
    writer = PdfWriter(clone_from=str(tmp_path / "in.pdf"))
    writer.encrypt("", "owner", permissions_flag=0)
    writer.write(str(tmp_path / "locked.pdf"))
    with pytest.raises(ValueError, match="does not allow changes"):
        replace(tmp_path / "locked.pdf", tmp_path / "locked2.pdf", 1, "two new shops", "three shops")
    assert not (tmp_path / "locked2.pdf").exists()
    writer = PdfWriter(clone_from=str(tmp_path / "in.pdf"))
    value = DictionaryObject({NameObject("/Type"): NameObject("/Sig"), NameObject("/Contents"): ByteStringObject(b"x")})
    field = DictionaryObject({NameObject("/FT"): NameObject("/Sig"), NameObject("/T"): TextStringObject("S"), NameObject("/V"): writer._add_object(value)})
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): ArrayObject([writer._add_object(field)])})
    writer.write(str(tmp_path / "signed.pdf"))
    assert "digitally signed" in replace(tmp_path / "signed.pdf", tmp_path / "signed2.pdf", 1, "two new shops", "three shops")
    parts = _parts(report)
    parts["_xmlsignatures/sig1.xml"] = b"<Signature/>"
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"</Types>", b'<Override PartName="/_xmlsignatures/sig1.xml" ContentType="application/vnd.openxmlformats-package.digital-signature-xmlsignature+xml"/></Types>')
    scripts["places"].saved(report, tmp_path / "signed.docx", parts)
    assert "digitally signed" in scripts["places"].change(tmp_path / "signed.docx", tmp_path / "changed.docx", {"p1": "New"})[-1]
    assert "digitally signed" in scripts["translate"].put(tmp_path / "signed.docx", tmp_path / "translated.docx", {}, "de")["remarks"][-1]
