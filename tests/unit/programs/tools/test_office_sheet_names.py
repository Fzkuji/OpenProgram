"""The names of sheets in a translated workbook: they change with every reference, or stay with the reason."""
from __future__ import annotations

import re

import pytest

from .test_office_translate import _parts, scripts  # noqa: F401 - the fixture with the skill's writers

NEW = {"Data": "Daten", "Q1 Plan": "Plan für Q1", "Notes": "Notes"}


@pytest.fixture
def referring(scripts):  # noqa: F811
    renamed = {name.casefold(): new for name, new in NEW.items()}
    return lambda formula: scripts["sheet_names"].referring(formula, renamed)


@pytest.mark.parametrize("formula, new", [
    ("Data!A1+data!$B$2:C3", "Daten!A1+Daten!$B$2:C3"),
    ("SUM('Q1 Plan'!A:A,Notes!1:1)", "SUM('Plan für Q1'!A:A,Notes!1:1)"),
    ("SUM(Data:Notes!B2)", "SUM(Daten:Notes!B2)"),
    ("SUM('Q1 Plan:Data'!B2)", "SUM('Plan für Q1:Daten'!B2)"),
    ("SUM(Data!A1:Data!B2)", "SUM(Daten!A1:Daten!B2)"),
    ("Data!Rate*Data!#REF!", "Daten!Rate*Daten!#REF!"),
    ("INDEX(Data!$A$1:$B$9,MATCH(\"Data!A1\",Data!A:A,0),2)", "INDEX(Daten!$A$1:$B$9,MATCH(\"Data!A1\",Daten!A:A,0),2)"),
    ("HYPERLINK(\"#Data!A1\",\"Data\")", "HYPERLINK(\"#Daten!A1\",\"Data\")"),
    ("HYPERLINK(\"#'Q1 Plan'!A1\",\"go\")", "HYPERLINK(\"#'Plan für Q1'!A1\",\"go\")"),
    # The sheet of another file, a column, a name and an error that read like the sheet.
    ("[1]Data!A1+'[2]Data'!A1+'C:\\x\\[a.xlsx]Data'!A1", None),
    ("Data[Data]+Data[[#Totals],[Data]]+MyData!A1+Data", None),
    ("#REF!+IF(A1=\"it's Data!\",1,2)", None),
])
def test_a_formula_refers_to_the_new_name(referring, formula, new):
    assert referring(formula) == (formula if new is None else new)


@pytest.mark.parametrize("said, taken, name", [
    ("Umsatz 2026/27: Q1 [neu]?", (), "Umsatz 2026-27 Q1 (neu)"),
    ("'Plan'", (), "Plan"),
    ("Entwicklung der Umsatzerlöse nach Regionen", (), "Entwicklung der Umsatzerlöse"),
    ("Donaudampfschifffahrtsgesellschaftskapitän", (), "Donaudampfschifffahrtsgesellsch"),
    ("Plan", ("plan", "plan 2"), "Plan 3"),
    ("各地区销售收入的发展情况以及与上一年度相比的变化与原因的详细说明", ("各地区销售收入的发展情况以及与上一年度相比的变化与原因的详细说",), "各地区销售收入的发展情况以及与上一年度相比的变化与原因的详 2"),
    ("???", (), "Old"),
    ("History", ("old",), "Old 2"),
])
def test_a_translation_becomes_a_name_excel_takes(scripts, said, taken, name):  # noqa: F811
    made = scripts["sheet_names"].name_from(said, "Old", set(taken))
    assert made == name and len(made) <= 31


def _workbook(scripts, path, formulas=(), change=None):  # noqa: F811
    """A workbook with the sheets ``Data`` and ``Q1 Plan``, whose formulas stand from ``D2`` down in ``Q1 Plan``."""
    book = scripts["excel"].Workbook("Sales")
    book.sheet("Data", [["Region", "Sales"], ["North", 5], ["South", 7]])
    book.sheet("Q1 Plan", [["Month", "Sum", "x", "Extra"], ["May", "=SUM(Data!B2:B3)", 1, "text"], ["June", "='Q1 Plan'!B2*2", 2, "text"]])
    book.save(path.with_name("plain.xlsx"))
    parts = _parts(path.with_name("plain.xlsx"))
    sheets = dict(zip(("Data", "Q1 Plan"), scripts["cells"].Book(parts).sheets.values()))
    second = parts[sheets["Q1 Plan"]].decode()
    for at, formula in enumerate(formulas, 2):
        second = re.sub(rf'<c r="D{at}"([^>]*?)(?: t="\w+")?>.*?</c>', lambda match: f'<c r="D{at}"{match[1]}><f>{formula}</f></c>', second)  # noqa: B023
    parts[sheets["Q1 Plan"]] = second.encode()
    if change is not None:
        change(parts, sheets)
    scripts["places"].saved(path.with_name("plain.xlsx"), path, parts)
    return path


def _put(scripts, tmp_path, **words):  # noqa: F811
    texts = scripts["translate"].take(tmp_path / "in.xlsx")
    given = {"Data": "Daten", "Q1 Plan": "Plan für Q1", **words}
    answer = scripts["translate"].put(tmp_path / "in.xlsx", tmp_path / "out.xlsx", {text: given.get(text, text) for text in texts}, "de")
    parts = _parts(tmp_path / "out.xlsx")
    return texts, answer["remarks"], parts, "\n".join(data.decode() for name, data in parts.items() if name.endswith((".xml", ".rels", ".vml")))


_KIND = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _with_references(parts, sheets):
    """What refers to a sheet beside the formulas of cells, as Excel writes it."""
    first = parts[sheets["Data"]].decode()
    tail = ('<conditionalFormatting sqref="A1"><cfRule type="expression" priority="1"><formula>\'Q1 Plan\'!$A$1=1</formula></cfRule></conditionalFormatting>'
            '<dataValidations count="1"><dataValidation type="list" sqref="C1"><formula1>\'Q1 Plan\'!$A$2:$A$3</formula1></dataValidation></dataValidations>'
            '<hyperlinks><hyperlink ref="A2" location="\'Q1 Plan\'!A1" display="Q1 Plan"/><hyperlink ref="A3" location="Data!A1"/></hyperlinks>')
    first = re.sub(r"<(?:conditionalFormatting|dataValidations|hyperlinks)\b.*?</(?:conditionalFormatting|dataValidations|hyperlinks)>", "", first)
    more = ('<extLst><ext uri="{05C60535-1F16-4fd2-B633-F4F36F0B64E0}" xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main">'
            '<x14:sparklineGroups xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main"><x14:sparklineGroup><x14:sparklines><x14:sparkline>'
            "<xm:f>'Q1 Plan'!B2:B3</xm:f><xm:sqref>D1</xm:sqref></x14:sparkline></x14:sparklines></x14:sparklineGroup></x14:sparklineGroups></ext></extLst>")
    at = next(match.start() for match in re.finditer(r"<(?:printOptions|pageMargins|pageSetup|headerFooter|drawing|tableParts)\b|</worksheet>", first))
    parts[sheets["Data"]] = (first[:at] + tail + first[at:]).replace("</worksheet>", more + "</worksheet>").encode()
    parts["xl/workbook.xml"] = re.sub(r"(<calcPr|</workbook>)", (
        "<definedNames><definedName name=\"Total\">'Q1 Plan'!$B$2</definedName>"
        r'<definedName name="_xlnm.Print_Area" localSheetId="0">Data!$A$1:$B$3</definedName></definedNames>\1'),
        re.sub(r"<definedNames>.*?</definedNames>", "", parts["xl/workbook.xml"].decode()), count=1).encode()
    parts["xl/pivotCache/pivotCacheDefinition1.xml"] = (
        b'<pivotCacheDefinition xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><cacheSource type="worksheet">'
        b'<worksheetSource ref="A1:B3" sheet="Data"/></cacheSource><cacheFields count="0"/></pivotCacheDefinition>')
    parts["xl/drawings/vmlDrawing9.vml"] = b"<xml xmlns:x=\"urn:x\"><x:ClientData><x:FmlaLink>'Q1 Plan'!$C$2</x:FmlaLink></x:ClientData></xml>"
    parts["xl/drawings/_rels/drawing9.xml.rels"] = (
        f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{_KIND}/hyperlink" '
        "Target=\"#'Q1%20Plan'!A1\"/></Relationships>").encode()
    shape = ('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing">'
             '<xdr:twoCellAnchor><xdr:sp macro="" textlink="Data!$A$1"/></xdr:twoCellAnchor></xdr:wsDr>')
    parts["xl/drawings/drawing9.xml"] = shape.encode()
    chart = ('<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"><c:pivotSource><c:name>[in.xlsx]Q1 Plan!Pivot1</c:name></c:pivotSource>'
             "<c:chart><c:ser><c:cat><c:strRef><c:f>'Q1 Plan'!$A$2:$A$3</c:f><c:strCache><c:ptCount val=\"2\"/></c:strCache></c:strRef></c:cat></c:ser></c:chart></c:chartSpace>")
    parts["xl/charts/chart9.xml"] = chart.encode()
    parts["docProps/app.xml"] = (
        b'<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        b"<TitlesOfParts><vt:vector size=\"3\" baseType=\"lpstr\"><vt:lpstr>Data</vt:lpstr><vt:lpstr>Q1 Plan</vt:lpstr><vt:lpstr>Data!Print_Area</vt:lpstr></vt:vector></TitlesOfParts></Properties>")
    kinds = {"/xl/pivotCache/pivotCacheDefinition1.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.pivotCacheDefinition+xml",
             "/xl/drawings/drawing9.xml": "application/vnd.openxmlformats-officedocument.drawing+xml",
             "/xl/charts/chart9.xml": "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
             "/docProps/app.xml": "application/vnd.openxmlformats-officedocument.extended-properties+xml"}
    given = parts["[Content_Types].xml"].decode()
    added = "".join(f'<Override PartName="{part}" ContentType="{kind}"/>' for part, kind in kinds.items() if part not in given)
    parts["[Content_Types].xml"] = given.replace("</Types>", '<Default Extension="vml" ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/>' + added + "</Types>").encode()


def test_everything_in_the_file_that_refers_to_a_sheet_follows(scripts, tmp_path):  # noqa: F811
    _workbook(scripts, tmp_path / "in.xlsx", change=_with_references)
    texts, remarks, parts, whole = _put(scripts, tmp_path)
    assert texts[:2] == ["Data", "Q1 Plan"]
    assert remarks == ["New names of sheets, also in the formulas, charts and links of the file: Data = Daten; Q1 Plan = Plan für Q1."]
    assert not re.search(r"Data'?!|Q1(?: |%20)Plan'?!|sheet=\"Data\"", whole)
    for said in ("<f>SUM(Daten!B2:B3)</f><v>12</v>", "<f>'Plan für Q1'!B2*2</f><v>24</v>", "<formula>'Plan für Q1'!$A$1=1<", "<formula1>'Plan für Q1'!$A$2:$A$3<",
                 "location=\"'Plan für Q1'!A1\" display=\"Q1 Plan\"", 'location="Daten!A1"', "<xm:f>'Plan für Q1'!B2:B3<", ">'Plan für Q1'!$B$2</definedName>",
                 ">Daten!$A$1:$B$3</definedName>", 'sheet="Daten"', "<x:FmlaLink>'Plan für Q1'!$C$2<", "Target=\"#'Plan%20f%C3%BCr%20Q1'!A1\"",
                 'textlink="Daten!$A$1"', "[in.xlsx]Plan für Q1!Pivot1", "<c:f>'Plan für Q1'!$A$2:$A$3<", "<vt:lpstr>Plan für Q1<", "<vt:lpstr>Daten!Print_Area<"):
        assert said in whole, said
    assert list(scripts["cells"].Book(parts).sheets) == ["Daten", "Plan für Q1"]


def test_two_sheets_never_get_the_same_name_and_may_change_places(scripts, tmp_path):  # noqa: F811
    _workbook(scripts, tmp_path / "in.xlsx")
    _texts, _remarks, parts, whole = _put(scripts, tmp_path, **{"Data": "Q1 plan", "Q1 Plan": "Q1 Plan"})
    assert list(scripts["cells"].Book(parts).sheets) == ["Q1 plan", "Q1 Plan 2"] and "<f>SUM('Q1 plan'!B2:B3)</f><v>12</v>" in whole
    _texts, _remarks, parts, whole = _put(scripts, tmp_path, **{"Data": "Q1 Plan", "Q1 Plan": "Data"})
    assert list(scripts["cells"].Book(parts).sheets) == ["Q1 Plan", "Data"] and "<f>SUM('Q1 Plan'!B2:B3)</f><v>12</v>" in whole and "<f>Data!B2*2</f><v>24</v>" in whole


@pytest.mark.parametrize("formula, why", [
    ("INDIRECT(A2&amp;\"!B2\")", "the formula in Q1 Plan!D2 puts a reference together as a text (INDIRECT)"),
    ("INDIRECT(\"Data!B2\")", "the formula in Q1 Plan!D2 puts a reference together as a text (INDIRECT)"),
    ("SHEET(\"Data\")", "the formula in Q1 Plan!D2 takes a sheet by its name (SHEET)"),
    ("MID(CELL(\"filename\",A1),5,9)", "the formula in Q1 Plan!D2 takes the name of a sheet as a text (CELL)"),
    ("HYPERLINK(\"#'\"&amp;A2&amp;\"'!A1\",A2)", "the formula in Q1 Plan!D2 puts a link to a sheet together as a text (HYPERLINK)"),
    ("SUM(INDIRECT(\"B\"&amp;ROW()-1&amp;\":B\"&amp;ROW(A3)))", ""),
    ("CELL(\"row\",Data!A1)+SHEET(Data!A1)", ""),
    ("HYPERLINK(\"https://example.com/#top\",A2)&amp;HYPERLINK(\"#Data!A1\",\"go\")", ""),
])
def test_a_reference_that_is_a_text_keeps_the_names(scripts, tmp_path, formula, why):  # noqa: F811
    _workbook(scripts, tmp_path / "in.xlsx", [formula])
    texts, remarks, parts, _whole = _put(scripts, tmp_path)
    if why:
        assert f"The names of the sheets stay as they are: {why}." in remarks
        assert "Q1 Plan" not in texts and list(scripts["cells"].Book(parts).sheets) == ["Data", "Q1 Plan"]
    else:
        assert list(scripts["cells"].Book(parts).sheets) == ["Daten", "Plan für Q1"]


@pytest.mark.parametrize("change, why", [
    (lambda parts, _sheets: parts.update({"xl/vbaProject.bin": b"x", "[Content_Types].xml": parts["[Content_Types].xml"].replace(
        b"</Types>", b'<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject"/></Types>')}), "the file has macros, which may call a sheet by its name"),
    (lambda parts, _sheets: parts.update({"xl/workbook.xml": re.sub(rb"(<bookViews|<sheets)", rb'<workbookProtection lockStructure="1"/>\1', parts["xl/workbook.xml"], count=1)}),
     "the structure of the workbook is protected"),
    (lambda parts, _sheets: parts.update({"xl/workbook.xml": re.sub(rb"(<calcPr|</workbook>)", (
        rb'<definedNames><definedName name="Now">INDIRECT(Total&amp;"!A1")</definedName></definedNames>\1'), re.sub(
        rb"<definedNames>.*?</definedNames>", b"", parts["xl/workbook.xml"]), count=1)}), "the defined name Now puts a reference together as a text (INDIRECT)"),
])
def test_macros_and_a_protected_workbook_keep_the_names(scripts, tmp_path, change, why):  # noqa: F811
    _workbook(scripts, tmp_path / "in.xlsx", change=change)
    _texts, remarks, parts, _whole = _put(scripts, tmp_path, North="Nord")
    assert remarks == [f"The names of the sheets stay as they are: {why}."]
    assert list(scripts["cells"].Book(parts).sheets) == ["Data", "Q1 Plan"] and scripts["cells"].Book(parts).cell("Data", 2, 1) == "Nord"
