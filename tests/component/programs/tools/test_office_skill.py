"""The scripts of the built-in ``office-files`` skill: results of formulas, the check of a file, PDF pages and conversion."""
from __future__ import annotations

import datetime
import importlib
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile

import pytest

from openprogram.extensions.skills import loader

SCRIPTS = loader.BUILTIN_DIR / "office-files" / "scripts"
NAMES = ("ooxml", "formulas", "recalculate", "word", "excel", "powerpoint", "convert", "check")


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    yield {name: importlib.import_module(name) for name in NAMES}
    for name in NAMES:
        sys.modules.pop(name, None)


# ---- results of formulas ----------------------------------------------------

DATA = [["Region", "Sales", "Day"], ["North", 1200, datetime.date(2026, 1, 31)], ["South", 900, datetime.date(2026, 2, 1)],
        ["West", None, None], ["north east", 0.5, None]]


@pytest.mark.parametrize("formula, wanted", [
    ("=SUM(Data!B2:B5)", 2100.5), ("=SUM(Data!B:B)", 2100.5), ("=-2^2", 4), ("=1+2*3%", 1.06), ('="a"&1.5&"b"', "a1.5b"),
    ("=1/0", "#DIV/0!"), ("=IFERROR(1/0,5)", 5), ('=IF(1>2,1/0,"ok")', "ok"), ('=COUNTIF(Data!A2:A5,"north*")', 2),
    ('=SUMIFS(Data!B2:B5,Data!B2:B5,">=900",Data!A2:A5,"<>South")', 1200), ('=VLOOKUP("South",Data!A2:B5,2,FALSE)', 900),
    ('=INDEX(Data!B2:B5,MATCH("South",Data!A2:A5,0))', 900), ('=XLOOKUP("Nowhere",Data!A2:A5,Data!B2:B5,"none")', "none"),
    ("=ROUND(2.675,2)", 2.68), ("=ROUND(-1.5,0)", -2), ("=MOD(-1,3)", 2), ("=Data!C3-Data!C2", 1), ("=YEAR(Data!C2)", 2026),
    ("=EDATE(Data!C2,1)-Data!C2", 28), ('=TEXT(1234.5,"#,##0.00")', "1,234.50"), ('=TEXT(Data!C2,"yyyy-mm-dd")', "2026-01-31"),
    ("=WEEKDAY(DATE(2026,12,23))", 4), ("=NETWORKDAYS(DATE(2026,12,21),DATE(2026,12,27))", 5), ("=Data!B4", 0),
    ('="x"="X"', True), ("=SUBTOTAL(9,Data!B2:B5)", 2100.5), ("=ROUND(PMT(0.05/12,60,-10000),2)", 188.71),
    ("=UNKNOWN(1)", None), ("=Data!B2:B5+1", "#VALUE!"), ("=Name*2", None),
])
def test_a_formula_has_the_result_excel_shows_or_none(scripts, formula, wanted):
    result = scripts["formulas"].calculate({"Data": DATA, "Here": [[formula]]}).get(("Here", 1, 1))
    assert result == wanted if not isinstance(wanted, float) else abs(result - wanted) < 1e-9
    assert isinstance(result, bool) == isinstance(wanted, bool)


#: Codes as an exported table holds them, among numbers and other texts. ``s`` marks a text in a cell.
CODES = [["Code", "Name", "Day", "Month"], ["s1001", "sa", datetime.date(2026, 1, 1), "s1\u6708"],
         ["s007", "sb", datetime.date(2026, 2, 1), "s10\u6708"], [1001, "sc", None, "sQ1"], ["s1,200", "sd", True, "sa*b"],
         ["s110101199001011234", "se", None, "saxb"]]


@pytest.mark.parametrize("formula, wanted", [
    # A lookup of a text finds that text, and one of a number that number.
    ('=VLOOKUP("1001",C!A2:B6,2,FALSE)', "a"), ('=MATCH("007",C!A2:A6,0)', 2), ('=XLOOKUP("1001",C!A2:A6,C!B2:B6)', "a"),
    ("=MATCH(1001,C!A2:A6,0)", 3), ("=MATCH(7,C!A2:A6,0)", "#N/A"),
    ('=MATCH("a?b",C!D2:D6,0)', 4), ('=XLOOKUP("a?b",C!D2:D6,C!B2:B6,"none")', "none"),
    # A condition counts a text that is a number as that number, of which fifteen digits are kept.
    ('=COUNTIF(C!A2:A4,"1001")', 2), ("=COUNTIF(C!A2:A4,C!A2)", 2), ("=COUNTIF(C!A2:A4,7)", 1), ('=COUNTIF(C!A2:A4,"<>7")', 2),
    ('=SUMIF(C!A2:A4,"1001",C!A2:A4)', 1001), ('=COUNTIF(C!A2:A6,">5")', 1), ('=COUNTIF(C!A6,"110101199001011999")', 1),
    ('=COUNTIF(C!C2:C5,">=2026-01-15")', 1), ('=COUNTIF(C!C2:C3,"2026-01-01")', 1), ('=COUNTIF(C!C2:C6,"TRUE")', 1),
    ('=COUNTIF(C!D2:D6,"1\u6708")', 1), ('=COUNTIF(C!D2:D6,"Q1")', 1),
    # What a text with separators or a date in the order of a country is depends on the language: no result.
    ("=COUNTIF(C!A2:A5,1001)", None), ('=COUNTIF(C!C2:C3,">=1/15/2026")', None), ('=VALUE("1,200")', None), ('="3/4/2026"+1', None),
    ('="$5"*2', None), ('="2026-01-01"+1', 46024), ('="5%"+1', 1.05), ('="Q1"+1', "#VALUE!"), ('=""+1', "#VALUE!"), ('="inf"+1', "#VALUE!"),
])
def test_a_text_that_looks_like_a_number_is_what_excel_takes_it_for(scripts, formula, wanted):
    said = scripts["formulas"].Said
    codes = [[said(value[1:]) if isinstance(value, str) and value[0] == "s" else value for value in row] for row in CODES]
    assert scripts["formulas"].calculate({"C": codes, "Here": [[formula]]}).get(("Here", 1, 1)) == wanted


@pytest.mark.parametrize("rule, count, total", [('"<>"', 3, 3), ('"="', 1, 0), ('""', 2, 0)])
def test_a_formula_that_gives_an_empty_text_fills_its_cell(scripts, rule, count, total):
    cells = [["a", '=IF(TRUE,"","x")'], [None, 3]]
    results = scripts["formulas"].calculate({"S": cells, "Here": [[f"=COUNTIF(S!A1:B2,{rule})", f"=SUMIF(S!A1:B2,{rule})"]]})
    assert (results["Here", 1, 1], results["Here", 1, 2]) == (count, total)


def test_a_column_where_one_value_belongs_means_the_cell_beside_the_formula(scripts):
    results = scripts["formulas"].calculate({"Data": DATA, "Here": [[None], ["=Data!B1:B5+1"], ["=Data!A2:B2&1", "=Data!A2:B2&1"]]})
    assert results == {("Here", 2, 1): 1201, ("Here", 3, 1): "North1", ("Here", 3, 2): "12001"}


def test_a_workbook_that_would_take_minutes_keeps_the_rest_without_results(scripts, monkeypatch):
    monkeypatch.setattr(scripts["formulas"], "MOST_CELLS", 250)
    results = scripts["formulas"].calculate({"S": [["=SUM(C1:C100)"], ["=SUM(C1:C100)"], ["=SUM(C1:C100)"], ["=1+1"]]})
    assert results == {("S", 1, 1): 0, ("S", 2, 1): 0, ("S", 4, 1): 2}


def test_formulas_that_use_one_another_are_calculated_in_any_order_and_a_circle_is_left_out(scripts):
    calculate = scripts["formulas"].calculate
    down = [["=SUM(A2:A3001)"], *([f"=A{n + 1}+1"] for n in range(2, 3001)), [1]]
    results = calculate({"S": down, "C": [["=B1", "=A1", "=A1+1", "=D1", "=2*3"]]})
    assert results["S", 1, 1] == 4501500 and results["C", 1, 5] == 6
    assert not {("C", 1, column) for column in (1, 2, 3, 4)} & set(results)


@pytest.mark.parametrize("formula, reason", [
    ("=SUM(A1", "not closed"), ("=A1)", "too many"), ("=SUM(A1;B1)", "commas"), ("=1+", "incomplete"),
    ("=Nope!A1", "no sheet 'Nope'"), ("=UNIQUE(A1:A9)", "several cells"),
])
def test_a_formula_that_would_make_excel_repair_the_file_is_refused(scripts, tmp_path, formula, reason):
    book = scripts["excel"].Workbook()
    book.sheet("Data", [["a"], [formula]])
    with pytest.raises(ValueError, match=reason):
        book.save(tmp_path / "a.xlsx")


def test_a_workbook_holds_the_results_and_marks_newer_functions(scripts, tmp_path):
    book = scripts["excel"].Workbook()
    sheet = book.sheet("Data", [["Name", "N", "X"], ["a", 2, "=B2/0"], ["b", "=B2*2", '=IF(B3>3,"yes","no")'], ["c", "=XLOOKUP(1,B2:B3,B2:B3,7)", "=B2=2"]])
    sheet.chart("column", "", "A2:A4", {"N": "B2:B4"})
    book.save(tmp_path / "a.xlsx")
    xml = scripts["ooxml"].part(tmp_path / "a.xlsx", "xl/worksheets/sheet1.xml")
    assert 't="e"><f>B2/0</f><v>#DIV/0!</v>' in xml and "<f>B2*2</f><v>4</v>" in xml and 't="str"><f>IF(B3&gt;3' in xml
    assert "<f>_xlfn.XLOOKUP(1,B2:B3,B2:B3,7)</f><v>7</v>" in xml and 't="b"><f>B2=2</f><v>1</v>' in xml
    assert "<c:v>4</c:v>" in scripts["ooxml"].part(tmp_path / "a.xlsx", "xl/charts/chart1_1.xml"), "the chart shows calculated cells"


def test_a_change_in_a_workbook_calculates_its_results_again(scripts, tmp_path):
    book = scripts["excel"].Workbook()
    sheet = book.sheet("Data", [["N"], [2], ["=A2*2"]])
    sheet.chart("column", "", "A2:A3", {"N": "A2:A3"})
    book.save(tmp_path / "a.xlsx")
    replace, part = scripts["ooxml"].replace, scripts["ooxml"].part
    replace(tmp_path / "a.xlsx", tmp_path / "b.xlsx", {"xl/worksheets/sheet1.xml": [("<v>2</v>", "<v>5</v>")]})
    xml = part(tmp_path / "b.xlsx", "xl/worksheets/sheet1.xml")
    assert "<v>5</v>" in xml and "<f>A2*2</f><v>10</v></c>" in xml and 'fullCalcOnLoad="1"' in part(tmp_path / "b.xlsx", "xl/workbook.xml")
    assert scripts["check"].problems(tmp_path / "b.xlsx") == []
    assert '<c:pt idx="1"><c:v>10</c:v>' in part(tmp_path / "b.xlsx", "xl/charts/chart1_1.xml")
    calculated = scripts["ooxml"].calculated_on_opening
    assert calculated('<workbook><sheets/></workbook>') == '<workbook><sheets/></workbook>'
    assert calculated('<workbook><sheets></sheets><definedNames></definedNames></workbook>') == \
        '<workbook><sheets></sheets><definedNames></definedNames><calcPr fullCalcOnLoad="1"/></workbook>'
    assert calculated('<x:workbook><x:sheets></x:sheets><x:calcPr calcId="1" fullCalcOnLoad="0"/></x:workbook>').endswith(
        '<x:calcPr calcId="1" fullCalcOnLoad="1"/></x:workbook>')


def test_the_formulas_of_a_workbook_another_program_wrote_get_their_results(scripts, tmp_path):
    """Shared formulas, names, columns of a table and texts that look like formulas, and what is not calculated here."""
    main, office = "http://schemas.openxmlformats.org/spreadsheetml/2006/main", "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    def rows(*cells: tuple[str, str, str]) -> str:
        return "".join(f'<row r="{re.sub("[A-Z]", "", at)}"><c r="{at}" s="3"{given}>{held}</c></row>' for at, given, held in cells)

    parts = {
        "_rels/.rels": f'<Relationships><Relationship Id="a" Type="{office}/officeDocument" Target="/xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook xmlns="{main}" xmlns:r="{office}"><sheets><sheet name="A &amp; B" sheetId="1" r:id="s"/><sheet name="T" sheetId="2" r:id="t"/></sheets>'
                           "<definedNames><definedName name=\"Rate\">'A &amp;amp; B'!$A$1/10</definedName><definedName name=\"Near\">T!A1</definedName></definedNames></workbook>".replace("&amp;amp;", "&amp;"),
        "xl/_rels/workbook.xml.rels": f'<Relationships><Relationship Id="s" Type="{office}/worksheet" Target="worksheets/sheet1.xml"/>'
                                      f'<Relationship Id="t" Type="{office}/worksheet" Target="worksheets/sheet2.xml"/>'
                                      f'<Relationship Id="x" Type="{office}/sharedStrings" Target="sharedStrings.xml"/></Relationships>',
        "xl/sharedStrings.xml": f'<sst xmlns="{main}"><si><t>=1+1</t></si></sst>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{main}"><sheetData>' + rows(
            ("A1", "", "<v>5</v>"), ("A2", "", '<f t="shared" ref="A2:A3" si="0">A1*2+$A$1</f><v>0</v>'), ("A3", "", '<f t="shared" si="0"/>'),
            ("A4", ' t="s"', "<v>0</v>"), ("A5", ' t="str"', '<f>A4&amp;" &lt; "&amp;Rate</f><v>old</v>'), ("A6", "", "<f>Near*2</f><v>9</v>"),
            ("A7", "", '<f t="array" ref="A7">SUM(A1:A3*2)</f><v>9</v>'), ("A8", "", "<f>SUM(Sales[Net])+A6</f>"), ("A9", "", "<f>SUM(Sales[Net])</f>"),
            ("A10", "", "<f>Sales[[#Totals],[Net]]=A9</f>"), ("A11", ' t="b"', "<v>1</v>")) + "</sheetData></worksheet>",
        "xl/worksheets/sheet2.xml": f'<worksheet xmlns="{main}"><sheetData><row r="1"><c r="B1"/><c r="C1"/></row>'
                                    '<row r="2"><c r="B2"><v>3</v></c><c r="C2"><f>Sales[[#This Row],[Gross]]*2</f></c></row>'
                                    '<row r="3"><c r="B3"><v>4</v></c><c r="C3"><f>[Gross]*2</f></c></row>'
                                    '<row r="4"><c r="C4"><f>SUBTOTAL(109,[Net])</f></c></row></sheetData></worksheet>',
        "xl/worksheets/_rels/sheet2.xml.rels": f'<Relationships><Relationship Id="t" Type="{office}/table" Target="../tables/table1.xml"/></Relationships>',
        "xl/tables/table1.xml": f'<table xmlns="{main}" id="1" name="t" displayName="Sales" ref="B1:C4" totalsRowCount="1"><tableColumns count="2">'
                                '<tableColumn id="1" name="Gross"/><tableColumn id="2" name="Net"/></tableColumns></table>'}
    with zipfile.ZipFile(tmp_path / "a.xlsx", "w") as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    assert scripts["recalculate"].workbook(tmp_path / "a.xlsx", tmp_path / "b.xlsx") == (8, 11)
    part = scripts["ooxml"].part
    first, second = (part(tmp_path / "b.xlsx", f"xl/worksheets/sheet{number}.xml") for number in (1, 2))
    held = {ref: value for ref, value in re.findall(r'<c r="([A-Z]+\d+)"[^>]*>(?:<f[^>]*/>|<f[^>]*>[^<]*</f>)(?:<v>([^<]*)</v>)?</c>', first + second)}
    assert held == {"A2": "15", "A3": "35", "A5": "=1+1 &lt; 0.5", "A6": "", "A7": "", "A8": "", "A9": "14", "A10": "1",
                    "C2": "6", "C3": "8", "C4": "14"}
    assert '<c r="A5" s="3" t="str"><f>' in first and '<c r="A10" s="3" t="b"><f>' in first and '<c r="A4" s="3" t="s"><v>0</v>' in first
    assert part(tmp_path / "b.xlsx", "xl/sharedStrings.xml") == parts["xl/sharedStrings.xml"]


# ---- the rules of the file format -------------------------------------------


def everything(scripts, folder: Path) -> list[Path]:
    """One file of each kind that uses each feature of the writers."""
    from PIL import Image

    picture = folder / "p.png"
    Image.new("RGB", (40, 20), "#0072B2").save(picture)
    doc = scripts["word"].Document("T")
    doc.running("Top", "Foot")
    doc.title("T", "s")
    doc.contents()
    for level in (1, 2, 3, 4):
        doc.heading("H **b**", level)
    doc.text("a `c` **b *x*** [l](https://example.com)", align="both")
    doc.quote("q")
    doc.code("x\n\ty")
    doc.bullets(["a", ("b", 1), ("c", 2)])
    doc.numbers(["a", ("b", 1)])
    doc.table([["A", "B"], ["1", "2"]], caption="c")
    doc.image(picture, caption="F")
    doc.image(picture)
    doc.page_break()
    doc.save(folder / "a.docx")
    book = scripts["excel"].Workbook("T")
    sheet = book.sheet("Da'ta", [["N", "D", "V"], ["a", datetime.date(2026, 3, 1), 1.5], ["b", datetime.datetime(2026, 3, 1, 12), True],
                                 ["T", None, "=SUM(C2:C3)"]], total=True, formats={"C": "0.00"})
    deck = scripts["powerpoint"].Deck("T", footer="f")
    deck.cover("c", "s\nt", notes="n")
    deck.section("s")
    deck.bullets("b", ["x", ("y", 1), ("z", 2)], image=picture, notes="n\nm")
    for count in (2, 3, 4):
        deck.columns("c", [("h", ["x"])] * count)
    deck.figures("f", [("1", "a"), ("2", "b")])
    deck.table("t", [["a", "b"], ["1", None]])
    for kind in ("column", "bar", "line", "area", "pie"):
        sheet.chart(kind, "t & u", "A2:A4", {"V": "C2:C4"})
        deck.chart("c", kind, ["x", "y"], {"s": [1, 2]} if kind == "pie" else {"s": [1, 2], "u": [2, None]}, takeaway="t")
    deck.picture("p", picture, caption="c")
    book.sheet("E", [["x" * 70]], header=False)
    book.sheet("F", [])
    book.save(folder / "a.xlsx")
    deck.save(folder / "a.pptx")
    return [folder / name for name in ("a.docx", "a.xlsx", "a.pptx")]


def test_every_file_the_writers_make_keeps_the_rules(scripts, tmp_path):
    for path in everything(scripts, tmp_path):
        assert scripts["check"].problems(path) == [], path.name
        assert subprocess.run([sys.executable, "-B", str(SCRIPTS / "check.py"), str(path)], capture_output=True, text=True,
                              timeout=60).stdout.strip() == "no problem found"


@pytest.mark.parametrize("name, part, old, new, problem", [
    ("a.docx", "word/document.xml", '<w:pStyle w:val="Quote"/>', '<w:jc w:val="left"/><w:pStyle w:val="Quote"/>', "pStyle belongs before jc"),
    ("a.docx", "word/document.xml", '<w:pStyle w:val="Quote"/>', '<w:pStyle w:val="Nope"/>', "no style Nope"),
    ("a.docx", "word/document.xml", "</w:p></w:tc>", "</w:p><w:tbl><w:tblGrid/></w:tbl></w:tc>", "does not end with a paragraph"),
    ("a.docx", "word/document.xml", '<w:numId w:val="2"/>', '<w:numId w:val="99"/>', "no list 99"),
    ("a.docx", "word/document.xml", "<w:body>", "<w:body><w:p>", "not well-formed"),
    ("a.xlsx", "xl/worksheets/sheet1.xml", "<pageMargins", '<mergeCells count="1"><mergeCell ref="A1:B2"/></mergeCells><pageMargins', ""),
    ("a.xlsx", "xl/worksheets/sheet1.xml", "<sheetData>", '<mergeCells/><sheetData>', "sheetData belongs before mergeCells"),
    ("a.xlsx", "xl/worksheets/sheet1.xml", 'r="A2" s="0"', 'r="A2" s="77"', "has the style 77"),
    ("a.xlsx", "xl/worksheets/sheet1.xml", "<v>1.5</v>", "<v>1,5</v>", "not a number"),
    ("a.xlsx", "xl/workbook.xml", 'name="E"', 'name="F"', "sheet name f is used 2 times"),
    ("a.pptx", "ppt/presentation.xml", 'id="256"', 'id="1"', "at least 256"),
    ("a.pptx", "ppt/slides/slide1.xml", '<p:cNvPr id="3"', '<p:cNvPr id="2"', "the shape number 2"),
    ("a.pptx", "ppt/slides/_rels/slide1.xml.rels", "slideLayout1.xml", "slideLayout99.xml", "which is missing"),
])
def test_a_broken_rule_is_named(scripts, tmp_path, name, part, old, new, problem):
    path = next(path for path in everything(scripts, tmp_path) if path.name == name)
    broken = tmp_path / f"broken{path.suffix}"
    with zipfile.ZipFile(path) as held, zipfile.ZipFile(broken, "w") as out:
        for info in held.namelist():
            data = held.read(info).decode("utf-8", "surrogateescape")
            if info == part:
                assert old in data
                data = data.replace(old, new, 1)
            out.writestr(info, data.encode("utf-8", "surrogateescape"))
    found = scripts["check"].problems(broken)
    assert any(problem in text for text in found) if problem else found == []


# ---- conversion and pictures of pages ---------------------------------------


def test_the_result_says_when_no_program_can_convert(scripts, tmp_path, monkeypatch, capsys):
    convert = scripts["convert"]
    monkeypatch.setattr(convert, "microsoft_office", lambda: [])
    monkeypatch.setattr(convert, "libreoffice", lambda: "")
    (tmp_path / "a.doc").write_bytes(b"\xd0\xcf\x11\xe0 old")
    assert convert.main(["modern", str(tmp_path / "a.doc"), str(tmp_path / "a.docx")]) == convert.NOTHING_FOUND == 3
    assert "LibreOffice (libreoffice.org)" in capsys.readouterr().err
    from openprogram.programs.tools.files import _office
    assert _office._NOTHING_FOUND == convert.NOTHING_FOUND
    assert convert.main(["modern", str(tmp_path / "a.doc"), str(tmp_path / "a.xlsx")]) == 1
    (tmp_path / "locked.docx").write_bytes(b"\xd0\xcf\x11\xe0" + "EncryptedPackage".encode("utf-16-le"))
    assert convert.main(["pdf", str(tmp_path / "locked.docx"), str(tmp_path / "a.pdf")]) == 1
    assert "protected by a password" in capsys.readouterr().err
    (tmp_path / "locked.ppt").write_bytes(b"\xd0\xcf\x11\xe0" + b"\0\0\xf6\x0f\x20\0\0\0\x14\0\0\0\xdf\xc4\xd1\xf3")
    assert convert.main(["pdf", str(tmp_path / "locked.ppt"), str(tmp_path / "a.pdf")]) == 1
    assert "protected by a password" in capsys.readouterr().err


def test_every_kind_of_file_read_opens_has_a_program_that_converts_it(scripts):
    from openprogram.programs.tools.files import _office

    kinds = {suffix: scripts["convert"]._kind(Path(f"a{suffix}")) for suffix in _office.DOCUMENTS | _office.WORKBOOKS | _office.PRESENTATIONS}
    assert all(kinds.values()), kinds
    assert (kinds[".dotx"], kinds[".xltm"], kinds[".ppsx"]) == ("Word", "Excel", "PowerPoint")


def test_the_pages_of_a_locked_pdf_are_not_drawn_as_a_question_for_the_password(scripts, tmp_path, monkeypatch):
    from pypdf import PdfWriter

    convert, drew = scripts["convert"], []

    def draw(_pdf, folder, _dpi, _limit):
        drew.append(folder)
        (folder / "page-1.png").write_bytes(b"png")

    monkeypatch.setattr(convert, "_drawers", lambda: [("browser", draw)])
    for name, password in (("locked", "secret"), ("open", "")):  # the second only forbids changes
        writer = PdfWriter()
        writer.add_blank_page(72, 72)
        writer.encrypt(password, owner_password="owner", algorithm="RC4-128")
        writer.write(tmp_path / f"{name}.pdf")
    with pytest.raises(RuntimeError, match="protected by a password"):
        convert.pages(tmp_path / "locked.pdf", tmp_path / "out")
    assert not drew and len(convert.pages(tmp_path / "open.pdf", tmp_path / "out")) == 1
    monkeypatch.setitem(sys.modules, "pypdf", None)  # as on another machine
    with pytest.raises(RuntimeError, match="may be protected"):
        convert.pages(tmp_path / "locked.pdf", tmp_path / "out")


def test_a_program_that_takes_too_long_ends_with_those_it_started(scripts, monkeypatch):
    convert = scripts["convert"]
    monkeypatch.setattr(convert, "TIMEOUT_S", 3)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(20)
        child = f"import socket; socket.create_connection(('127.0.0.1', {server.getsockname()[1]})).recv(1)"
        with pytest.raises(subprocess.TimeoutExpired):
            convert._run([sys.executable, "-c", f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(60)"])
        connection, _address = server.accept()
        with connection:
            connection.settimeout(20)
            try:
                assert connection.recv(1) == b"", "the connection of a program that has ended is closed"
            except ConnectionResetError:
                pass


#: Stands for COM: Windows, and not the script, starts the program. ``Open`` does what the test says.
_NEW_OBJECT = """
function New-Object {
  if ($env:STAND_IN_STARTS) {
    [IO.File]::WriteAllText($env:STAND_IN_STARTS, '')
    while (-not (Test-Path "$env:STAND_IN_STARTS.done")) { Start-Sleep -Milliseconds 50 }
  }
  $files = [pscustomobject]@{ Count = 0 }
  $files | Add-Member ScriptMethod Open { OPEN }
  $app = [pscustomobject]@{ Presentations = $files }
  $app | Add-Member ScriptProperty DisplayAlerts { 2 } { Add-Content $env:STAND_IN_LOG "alerts $($args[0])" }
  $app | Add-Member ScriptProperty AutomationSecurity { 1 } { Add-Content $env:STAND_IN_LOG "macros $($args[0])" }
  $app | Add-Member ScriptMethod Quit { Add-Content $env:STAND_IN_LOG 'quit' }
  $app
}
"""


@pytest.fixture
def powerpoint(scripts, tmp_path, monkeypatch):
    """``run(open)`` converts with a stand-in for PowerPoint whose process has its own name, and gives that process."""
    convert, program = scripts["convert"], tmp_path / f"op{tmp_path.stat().st_ino % 10**8}.exe"
    shutil.copyfile(Path(os.environ["SystemRoot"], "System32", "ping.exe"), program)
    starts, processes, over = tmp_path / "starts", [], threading.Event()

    def start() -> None:
        processes.append(subprocess.Popen([program, "-n", "120", "127.0.0.1"], stdout=subprocess.DEVNULL,
                                          creationflags=subprocess.CREATE_NO_WINDOW))

    def serve() -> None:
        while not over.wait(0.05):
            if starts.exists():
                start()
                return (tmp_path / "starts.done").touch()

    def run(opens: str, *, open_already: bool = False) -> subprocess.Popen:
        if open_already:
            start()
        else:
            monkeypatch.setenv("STAND_IN_STARTS", str(starts))
            threading.Thread(target=serve, daemon=True).start()
        monkeypatch.setattr(convert, "_SAY_WHY", convert._SAY_WHY + _NEW_OBJECT.replace("OPEN", opens))
        (tmp_path / "old.ppt").write_bytes(b"x")
        try:
            convert.modern(tmp_path / "old.ppt", tmp_path / "new.pptx")
        except RuntimeError as exc:
            run.said = str(exc)
        return processes[0]

    monkeypatch.setenv("STAND_IN_LOG", str(tmp_path / "log"))
    monkeypatch.setattr(convert.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(convert, "microsoft_office", lambda: ["PowerPoint"])
    monkeypatch.setattr(convert, "libreoffice", lambda: "")
    monkeypatch.setitem(convert._PROCESSES, "PowerPoint", program.stem)
    yield run
    over.set()
    for process in processes:
        process.kill()
        process.wait()


@pytest.mark.skipif(sys.platform != "win32", reason="Microsoft Office is automated on Windows")
def test_an_office_program_that_hangs_ends_with_its_conversion(scripts, powerpoint, tmp_path, monkeypatch):
    monkeypatch.setattr(scripts["convert"], "TIMEOUT_S", 8)
    process = powerpoint("Start-Sleep 60")
    assert process.wait(timeout=5) is not None
    assert list((tmp_path / "openprogram-office").iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Microsoft Office is automated on Windows")
def test_an_office_program_that_goes_on_after_quit_is_ended(scripts, powerpoint, tmp_path, monkeypatch):
    monkeypatch.setattr(scripts["convert"], "QUIT_S", 0.5)
    process = powerpoint(
        "$file = [pscustomobject]@{}; $file | Add-Member ScriptMethod SaveAs { Set-Content $args[0] 'new' }; "
        "$file | Add-Member ScriptMethod Close { }; $file")
    assert (tmp_path / "new.pptx").read_text().strip() == "new" and "quit" in (tmp_path / "log").read_text()
    assert process.wait(timeout=5) is not None
    assert list((tmp_path / "openprogram-office").iterdir()) == []


def test_office_programs_can_be_switched_off(scripts, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_OFFICE_PROGRAMS", "off")
    assert scripts["convert"].microsoft_office() == []


@pytest.mark.skipif(sys.platform != "win32", reason="Microsoft Office is automated on Windows")
def test_a_powerpoint_the_user_has_open_stays_open_with_its_settings(powerpoint, tmp_path):
    process = powerpoint(
        "$file = [pscustomobject]@{}; $file | Add-Member ScriptMethod SaveAs { throw 'no disk' }; "
        "$file | Add-Member ScriptMethod Close { Add-Content $env:STAND_IN_LOG 'closed' }; $file", open_already=True)
    assert process.poll() is None and "no disk" in powerpoint.said
    assert (tmp_path / "log").read_text().split("\n") == ["alerts 1", "macros 3", "closed", "alerts 2", "macros 1", ""], "and not quit"


@pytest.mark.skipif(sys.platform != "win32", reason="Microsoft Office is automated on Windows")
def test_what_a_conversion_ended_from_outside_left_is_ended_by_the_next(scripts, powerpoint, tmp_path):
    convert = scripts["convert"]
    records = tmp_path / "openprogram-office"
    records.mkdir()
    process = subprocess.Popen(["ping", "-n", "120", "127.0.0.1"], stdout=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        since = subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {process.pid}).StartTime.ToFileTimeUtc()"],
                               capture_output=True, text=True, check=True).stdout.strip()
        (records / "a.txt").write_text(f"{process.pid} {int(since) + 1}")
        (records / "a.held").touch()
        convert.end_leftovers()
        assert process.poll() is None, "another process has the number now"
        (records / "b.txt").write_text(f"{process.pid} {since}")
        with open(records / "b.held", "w"):
            convert.end_leftovers()
            assert process.poll() is None, "its conversion goes on"
        assert convert.main(["leftovers"]) == 0
        assert process.wait(timeout=5) is not None and list(records.iterdir()) == []
    finally:
        process.kill()
        process.wait()


def test_an_old_file_becomes_a_new_one_with_libreoffice_after_office_failed(scripts, tmp_path, monkeypatch):
    convert, ran = scripts["convert"], []

    def run(command, env=None):
        ran.append((command, env))
        if "--convert-to" not in command:
            raise RuntimeError("no licence")
        folder = Path(command[command.index("--outdir") + 1])
        (folder / f"old.{command[command.index('--convert-to') + 1]}").write_bytes(b"new")

    monkeypatch.setattr(convert, "_run", run)
    monkeypatch.setattr(convert.shutil, "which", lambda name: name)
    monkeypatch.setattr(convert, "microsoft_office", lambda: ["Excel"])
    monkeypatch.setattr(convert, "libreoffice", lambda: "soffice")
    (tmp_path / "old.xls").write_bytes(b"x")
    assert Path(convert.modern(tmp_path / "old.xls", tmp_path / "new.xlsx")).read_bytes() == b"new"
    assert ran[0][1]["OFFICE_MODERN"] == "1" and "SaveAs($env:OFFICE_TARGET, 51)" in ran[0][0][-1]
    assert Path(convert.to_pdf(tmp_path / "old.xls", tmp_path / "new.pdf")).read_bytes() == b"new"
    assert ran[2][1]["OFFICE_MODERN"] == ""


def test_the_pages_are_drawn_by_the_first_program_that_can(scripts, tmp_path, monkeypatch):
    convert = scripts["convert"]
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.4")

    def broken(*_given):
        raise RuntimeError("cannot")

    def good(_pdf, folder, _dpi, _limit):
        for number in (10, 9):
            (folder / f"page-{number}.png").write_bytes(str(number).encode())

    monkeypatch.setattr(convert, "_drawers", lambda: [("one", broken), ("two", good)])
    pages = convert.pages(tmp_path / "a.pdf", tmp_path / "out")
    assert [Path(page).name for page in pages] == ["page-001.png", "page-002.png"] and Path(pages[0]).read_bytes() == b"9"
    monkeypatch.setattr(convert, "_drawers", lambda: [("one", broken)])
    with pytest.raises(RuntimeError, match="one: cannot"):
        convert.pages(tmp_path / "a.pdf", tmp_path / "out")
    monkeypatch.setattr(convert, "_drawers", lambda: [])
    with pytest.raises(convert.NothingFound, match="Poppler.*MuPDF.*Ghostscript"):
        convert.pages(tmp_path / "a.pdf", tmp_path / "out")


@pytest.mark.parametrize("system, names", [
    ("linux", ["pdftoppm", "mutool", "Ghostscript", "browser"]), ("darwin", ["pdftoppm", "PDFKit", "mutool", "Ghostscript", "browser"])])
def test_what_draws_the_pages_on_macos_and_linux(scripts, monkeypatch, system, names):
    convert, ran = scripts["convert"], []
    monkeypatch.setattr(convert.sys, "platform", system)
    monkeypatch.setattr(convert.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(convert, "_run", lambda command, env=None: ran.append(command))
    drawers = convert._drawers()
    assert [name for name, _draw in drawers] == names
    for name, draw in drawers:
        if name != "browser":
            draw(Path("a.pdf"), Path("out"), 90, 40)
            assert "a.pdf" in ran[-1] and any("out" in argument for argument in ran[-1]), name


def test_a_browser_draws_the_pages_from_a_server_only_it_can_use(scripts, tmp_path, monkeypatch):
    from pypdf import PdfWriter

    convert, seen = scripts["convert"], []
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(600, 400)
    writer.write(tmp_path / "a.pdf")

    def run(command, env=None):
        address = command[-1]
        page = urllib.request.urlopen(address, timeout=10).read().decode()
        base, _, _ = address.rpartition("/")
        source = re.search(r'embed src="([^"#]+)#page=(\d+)', page)
        root = address[:address.index("/", 8)]
        assert urllib.request.urlopen(root + source[1], timeout=10).read() == (tmp_path / "a.pdf").read_bytes()
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"{root}/another/file.pdf", timeout=10)
        seen.append((source[2], next(argument for argument in command if argument.startswith("--window-size"))))
        Path(next(argument for argument in command if argument.startswith("--screenshot=")).partition("=")[2]).write_bytes(b"png")

    monkeypatch.setattr(convert, "_run", run)
    (tmp_path / "out").mkdir()
    convert._browser_pages("chrome", tmp_path / "a.pdf", tmp_path / "out", 72, 40)
    assert seen == [("1", "--window-size=600,400"), ("2", "--window-size=600,400")]
    assert sorted(path.name for path in (tmp_path / "out").iterdir()) == ["page-001.png", "page-002.png"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows draws PDF pages itself")
def test_windows_draws_the_pages_and_the_process_ends(scripts, tmp_path):
    from PIL import Image
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(600, 400)
    writer.write(tmp_path / "a.pdf")
    dict(scripts["convert"]._drawers())["Windows.Data.Pdf"](tmp_path / "a.pdf", tmp_path, 90, 40)
    with Image.open(tmp_path / "page-001.png") as page:
        assert abs(page.width / page.height - 1.5) < 0.02


def test_the_viewer_is_told_the_look_of_each_place(scripts, tmp_path):
    from openprogram.interfaces.server.routes.files.office_fallback import extract_office_preview

    doc = scripts["word"].Document("X")
    doc.text("Sales grew")
    doc.save(tmp_path / "plain.docx")
    bold = scripts["word"].Document("X")
    bold.text("**Sales grew**")
    bold.save(tmp_path / "bold.docx")
    before, after = (extract_office_preview((tmp_path / name).read_bytes(), name, looks=True) for name in ("plain.docx", "bold.docx"))
    assert before["blocks"] == after["blocks"] and before["looks"]["p1"] != after["looks"]["p1"]
    assert "looks" not in extract_office_preview(tmp_path / "plain.docx")
