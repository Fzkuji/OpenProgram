"""Word, Excel and PowerPoint files: what ``read`` shows of them, and what the built-in skill writes."""
from __future__ import annotations

import datetime
import importlib
import io
import os
from pathlib import Path
import sys
import tomllib
import zipfile

import pytest

from openprogram.extensions.skills import loader
from openprogram.programs.tools.files._office import read_office

ROOT = Path(__file__).resolve().parents[4]
SKILL = loader.BUILTIN_DIR / "office-files"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def read_file(path, **kw):
    return importlib.import_module("openprogram.programs.tools.files.read").execute(str(path), **kw)


@pytest.fixture
def scripts(monkeypatch):
    """The skill's writers, imported the way the skill says."""
    names = ("ooxml", "word", "excel", "powerpoint", "convert")
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(SKILL / "scripts"))
    yield {name: importlib.import_module(name) for name in names}
    for name in names:
        sys.modules.pop(name, None)


def package(path: Path, parts: dict[str, str], links: dict[str, dict[str, tuple[str, str]]]) -> Path:
    """An Office file of the parts; ``links`` maps a part to ``{id: (kind, target)}``."""
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
        for source, held in links.items():
            folder, _, name = source.rpartition("/")
            rows = "".join(f'<Relationship Id="{i}" Type="{R}/{kind}" Target="{target}"'
                           + (' TargetMode="External"/>' if kind == "hyperlink" else "/>")
                           for i, (kind, target) in held.items())
            archive.writestr(f"{folder}/_rels/{name}.rels".lstrip("/"), f"<Relationships>{rows}</Relationships>")
    return path


def document(tmp_path: Path, body: str, **more: str) -> Path:
    kinds = {"styles": "styles", "numbering": "numbering", "footnotes": "footnotes", "comments": "comments"}
    links = {"": {"r1": ("officeDocument", "word/document.xml")},
             "word/document.xml": {"link": ("hyperlink", "https://example.com/x"),
                                   **{name: (kinds[name], f"{name}.xml") for name in more}}}
    parts = {"word/document.xml": f'<w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>{body}</w:body></w:document>'}
    parts |= {f"word/{name}.xml": f'<w:{name} xmlns:w="{W}">{text}</w:{name}>' for name, text in more.items()}
    return package(tmp_path / "a.docx", parts, links)


def paragraph(text: str, properties: str = "") -> str:
    return f"<w:p><w:pPr>{properties}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def lines_of(text: str) -> list[str]:
    return [line.split("\t", 1)[1] for line in text.splitlines()[1:] if "\t" in line]


def test_a_translated_heading_style_is_known_by_its_name(tmp_path):
    styles = ('<w:style w:styleId="1"><w:name w:val="heading 1"/></w:style>'
              '<w:style w:styleId="a5"><w:name w:val="Clause"/><w:basedOn w:val="1"/></w:style>')
    path = document(tmp_path, paragraph("概述", '<w:pStyle w:val="1"/>') + paragraph("Own", '<w:pStyle w:val="a5"/>')
                    + paragraph("body") + paragraph("Outline", '<w:outlineLvl w:val="1"/>'), styles=styles)
    assert [line for line in lines_of(read_file(path)) if line] == ["# 概述", "# Own", "body", "## Outline"]


def test_list_numbers_are_counted_as_word_shows_them(tmp_path):
    def level(n, form, text):
        return f'<w:lvl w:ilvl="{n}"><w:start w:val="1"/><w:numFmt w:val="{form}"/><w:lvlText w:val="{text}"/></w:lvl>'

    numbering = (f'<w:abstractNum w:abstractNumId="7">{level(0, "decimal", "%1.")}{level(1, "lowerLetter", "(%2)")}'
                 f'{level(2, "upperRoman", "%1.%3")}</w:abstractNum><w:num w:numId="3"><w:abstractNumId w:val="7"/></w:num>')

    def item(text, n):
        return paragraph(text, f'<w:numPr><w:ilvl w:val="{n}"/><w:numId w:val="3"/></w:numPr>')

    path = document(tmp_path, item("A", 0) + item("B", 1) + item("C", 1) + item("D", 2) + item("E", 0) + item("F", 1),
                    numbering=numbering)
    assert lines_of(read_file(path)) == ["1. A", "  (a) B", "  (b) C", "    1.I D", "2. E", "  (a) F"]


def test_changes_links_tables_notes_and_comments_of_a_document(tmp_path):
    body = ('<w:p><w:r><w:t>See </w:t></w:r><w:hyperlink r:id="link"><w:r><w:t>this</w:t></w:r></w:hyperlink>'
            '<w:del><w:r><w:delText>old</w:delText></w:r></w:del><w:ins><w:r><w:t> new</w:t></w:r></w:ins>'
            '<w:r><w:footnoteReference w:id="2"/></w:r><w:r><w:commentReference w:id="0"/></w:r></w:p>'
            '<w:tbl><w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr><w:p><w:r><w:t>Wide</w:t></w:r></w:p></w:tc></w:tr>'
            '<w:tr><w:tc><w:p><w:r><w:t>a|b</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>c</w:t></w:r></w:p></w:tc></w:tr></w:tbl>')
    path = document(tmp_path, body,
                    footnotes='<w:footnote w:type="separator" w:id="0"><w:p/></w:footnote>'
                              '<w:footnote w:id="2"><w:p><w:r><w:t>A note</w:t></w:r></w:p></w:footnote>',
                    comments='<w:comment w:id="0" w:author="Ann"><w:p><w:r><w:t>Why?</w:t></w:r></w:p></w:comment>')
    text = read_file(path)
    assert "See [this](https://example.com/x) new[^2][comment 0]" in text and "old" not in text
    assert "| Wide |  |" in text and "| a\\|b | c |" in text
    assert "[^2]: A note" in text and "[comment 0] Ann: Why?" in text and "tracked changes" in text


def test_a_long_paragraph_is_continued_and_a_document_is_read_in_pages(tmp_path):
    path = document(tmp_path, paragraph("word " * 1000 + "end") + "".join(paragraph(f"line {n}") for n in range(50)))
    whole = "".join(lines_of(read_file(path)))
    assert whole.count("word ") == 1000 and "truncated" not in whole
    page = read_file(path, offset=10, limit=2)
    assert "(lines 10-11 of" in page and page.splitlines()[1].startswith("    10\t")


def workbook(tmp_path: Path, sheets: dict[str, str], strings: str = "", styles: str = "") -> Path:
    listed = "".join(f'<sheet name="{name}" sheetId="{n}" r:id="s{n}"/>' for n, name in enumerate(sheets, 1))
    links = {"": {"r1": ("officeDocument", "/xl/workbook.xml")},
             "xl/workbook.xml": {**{f"s{n}": ("worksheet", f"worksheets/sheet{n}.xml") for n in range(1, len(sheets) + 1)},
                                 "strings": ("sharedStrings", "sharedStrings.xml"), "styles": ("styles", "styles.xml")}}
    parts = {"xl/workbook.xml": f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets>{listed}</sheets></workbook>',
             "xl/sharedStrings.xml": f'<sst xmlns="{S}">{strings}</sst>', "xl/styles.xml": f'<styleSheet xmlns="{S}">{styles}</styleSheet>'}
    parts |= {f"xl/worksheets/sheet{n}.xml": f'<worksheet xmlns="{S}"><sheetData>{rows}</sheetData></worksheet>'
              for n, rows in enumerate(sheets.values(), 1)}
    return package(tmp_path / "a.xlsx", parts, links)


def test_cells_show_values_formulas_dates_and_shared_texts(tmp_path):
    rows = ('<row r="2"><c r="B2" t="s"><v>0</v></c><c r="D2"><f>SUM(D3:D4)</f><v>0.30000000000000004</v></c></row>'
            '<row r="5"><c r="A5" s="1"><v>46082</v></c><c r="B5" s="1"><v>46082.5</v></c><c r="C5" s="2"><v>1.5</v></c>'
            '<c r="D5" t="b"><v>1</v></c><c r="E5" t="e"><v>#REF!</v></c><c r="F5"><f>A1</f></c></row>')
    styles = ('<numFmts><numFmt numFmtId="164" formatCode="[h]:mm"/></numFmts>'
              '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/></cellXfs>')
    path = workbook(tmp_path, {"One": rows}, "<si><r><t>Total </t></r><r><t>sales</t></r><rPh><t>x</t></rPh></si>", styles)
    assert read_file(path).splitlines()[2:] == [
        '[sheet "One"]', "\tA\tB\tC\tD\tE\tF", "2\t\tTotal sales\t\t0.3 (=SUM(D3:D4))",
        "5\t2026-03-01\t2026-03-01 12:00:00\t1.5\tTRUE\t#REF!\t=A1"]


def test_cells_names_a_sheet_a_range_or_both(tmp_path):
    rows = "".join(f'<row r="{r}"><c r="A{r}"><v>{r}</v></c><c r="B{r}"><v>{r * 10}</v></c></row>' for r in range(1, 9))
    path = workbook(tmp_path, {"One": rows, "Q1": rows.replace("0</v>", "1</v>")})
    assert read_file(path, cells="B2:B3").splitlines()[2:] == ['[sheet "One"]', "\tB", "2\t20", "3\t30"]
    assert read_file(path, cells="'q1'!A2").splitlines()[2:] == ['[sheet "Q1"]', "\tA", "2\t2"]
    assert '[sheet "Q1"]' in read_file(path, cells="Q1"), "a sheet's name goes before a cell of that spelling"
    page = read_file(path, cells="One!A:B", offset=3, limit=2)
    assert "3\t3\t30\n4\t4\t40\n…[stops before row 5; use cells=\"'One'!A5:B1048576\" to continue]" in page
    assert read_file(path, cells="Two!A1").startswith("Error: ") and '"One", "Q1"' in read_file(path, cells="Two!A1")


def test_a_large_sheet_ends_within_one_read_and_names_where_to_go_on(tmp_path, scripts):
    book = scripts["excel"].Workbook()
    book.sheet("Big", [[f"value {r}", r] for r in range(5000)])
    book.sheet("Next", [["a"]])
    book.save(tmp_path / "big.xlsx")
    text = read_file(tmp_path / "big.xlsx", limit=5000)
    from openprogram.state.store.session.weight import quarters
    assert quarters(text) <= importlib.import_module("openprogram.programs.tools.files.read")._page_quarters()
    assert "…[stops before row " in text and 'not shown: "Next"' in text


def test_the_files_the_skill_writes_are_read_back(tmp_path, scripts):
    from PIL import Image

    Image.new("RGB", (40, 20), "#0072B2").save(tmp_path / "p.png")
    doc = scripts["word"].Document("Report")
    doc.running(header="Top")
    doc.title("Report", "2026")
    doc.contents()
    doc.heading("Results & more")
    doc.text("**Bold *both*** and `code` [link](https://example.com/?a=1&b=2)")
    doc.numbers(["one", ("inner", 1), "two"])
    doc.numbers(["again"])
    doc.table([["Region", "Sales"], ["North", "1,200"]], caption="Table 1")
    doc.image(tmp_path / "p.png", alt="blue")
    doc.save(tmp_path / "a.docx")
    text = read_file(tmp_path / "a.docx")
    for part in ("# Results & more", "[link](https://example.com/?a=1&b=2)", "1. one", "  a) inner", "2. two", "1. again",
                 "| North | 1,200 |", "[image: blue]", "[page header] Top"):
        assert part in text, part

    book = scripts["excel"].Workbook()
    sheet = book.sheet("Data", [["Name", "Day", "N"], ["a", datetime.date(2026, 3, 1), 1.5], ["Total", None, "=SUM(C2:C2)"]], total=True)
    sheet.chart("column", "N", "A2:A2", {"N": "C2:C2"})
    book.save(tmp_path / "a.xlsx")
    assert "2\ta\t2026-03-01\t1.5\n3\tTotal\t\t=SUM(C2:C2)" in read_file(tmp_path / "a.xlsx")

    deck = scripts["powerpoint"].Deck("Deck", footer="Foot")
    deck.cover("Cover", "Sub")
    deck.bullets("Points", ["One", ("Two", 1)], image=tmp_path / "p.png", alt="blue", notes="Say it")
    deck.columns("Columns", [("A", ["x"]), ("B", ["y"])])
    deck.table("Table", [["Region", "Sales"], ["North", "1,200"]])
    deck.chart("Chart", "bar", ["Q1", "Q2"], {"2026": [2, 3.5]}, takeaway="Up")
    deck.save(tmp_path / "a.pptx")
    text = read_file(tmp_path / "a.pptx")
    for part in ("slides 1-5 of 5", "# Cover\nSub", "One\n  Two\n[image: blue]\nSpeaker notes: Say it", "| North | 1,200 |",
                 "[chart; 2026: Q1=2, Q2=3.5]\nUp"):
        assert part in text, part
    assert "Foot" not in text
    page = read_file(tmp_path / "a.pptx", offset=2, limit=1)
    assert "slides 2-2 of 5" in page and "[slide 3]" not in page


def test_every_part_is_well_formed_and_every_relationship_has_its_part(tmp_path, scripts):
    import posixpath
    import xml.etree.ElementTree as ET

    deck = scripts["powerpoint"].Deck()
    deck.cover("A", notes="n")
    deck.chart("B", "pie", ["x", "y"], {"s": [1, 2]})
    deck.save(tmp_path / "a.pptx")
    doc = scripts["word"].Document()
    doc.contents()
    doc.bullets(["x"])
    doc.save(tmp_path / "a.docx")
    book = scripts["excel"].Workbook()
    book.sheet("S", [["a"], [1]]).chart("line", "", "A2:A2", {"a": "A2:A2"})
    book.save(tmp_path / "a.xlsx")
    for name in ("a.pptx", "a.docx", "a.xlsx"):
        with zipfile.ZipFile(tmp_path / name) as archive:
            held = set(archive.namelist())
            assert len(held) == len(archive.namelist())
            types = {node.get("PartName") for node in ET.fromstring(archive.read("[Content_Types].xml")) if node.get("PartName")}
            assert {part.lstrip("/") for part in types} <= held
            for part in held:
                if part.endswith((".xml", ".rels")):
                    root = ET.fromstring(archive.read(part))
                    if part.endswith(".rels"):
                        targets = [node.get("Target") for node in root if node.get("TargetMode") != "External"]
                        assert {posixpath.normpath(target).lstrip("/") for target in targets} <= held, part


def test_a_change_in_place_keeps_every_other_part(tmp_path, scripts):
    ooxml = scripts["ooxml"]
    path = document(tmp_path, paragraph("2025") + paragraph("same"), styles="<w:style/>")
    target = tmp_path / "b.docx"
    ooxml.replace(path, target, {"word/document.xml": [("<w:t>2025</w:t>", "<w:t>2026</w:t>")]})
    assert "2026" in read_file(target) and ooxml.parts(path) == ooxml.parts(target)
    with pytest.raises(ValueError, match="2 times"):
        ooxml.replace(path, tmp_path / "c.docx", {"word/document.xml": [("<w:pPr>", "")]})
    with pytest.raises(ValueError, match="new file"):
        ooxml.replace(path, path, {})


@pytest.mark.parametrize("data, reason", [
    (b"PK broken", "not an Office Open XML file"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600, "protected by a password"),
])
def test_a_file_without_readable_text_keeps_its_size_and_says_why(tmp_path, data, reason):
    path = tmp_path / "x.docx"
    path.write_bytes(data)
    text = read_file(path)
    assert f"(binary, {len(data)} bytes" in text.splitlines()[0] and reason in text


def test_a_file_of_another_computer_is_read_from_its_bytes(tmp_path):
    path = document(tmp_path, paragraph("far away"))
    text = read_office(path.read_bytes(), 1, 1, 2000, shown="host:/srv/a.docx", path="/srv/a.docx")
    assert text.startswith("# host:/srv/a.docx (Word document as Markdown)") and "far away" in text


def test_cells_is_refused_for_other_files(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    assert read_file(tmp_path / "a.txt", cells="A1").startswith("Error: cells names a part of an Excel workbook")


def test_the_built_in_skill_is_offered_and_can_be_replaced(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "_PLUGIN_SKILL_DIRS", {})
    monkeypatch.setattr(loader, "remote_cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(loader, "user_dir", lambda: tmp_path / "user")
    (skill,) = [found for found in loader.list_skills() if found.name == "office-files"]
    assert skill.source == "builtin" and len(skill.description) <= loader.MAX_LISTING_DESC_CHARS
    assert set(loader.skill_resource_tree(skill)) == {f"scripts/{name}" for name in os.listdir(SKILL / "scripts") if name.endswith(".py")}
    own = tmp_path / "user" / "office-files" / "SKILL.md"
    own.parent.mkdir(parents=True)
    own.write_text("---\nname: office-files\ndescription: mine\n---\nbody\n", encoding="utf-8")
    assert loader.get_skill("office-files").description == "mine"


def test_the_skills_files_are_in_the_package():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]["package-data"]["openprogram"]
    package_root = ROOT / "openprogram"
    listed = {path for pattern in data if "skills/builtin" in pattern for path in package_root.glob(pattern)}
    assert {path for path in loader.BUILTIN_DIR.rglob("*") if path.is_file() and "__pycache__" not in path.parts} == listed


def test_a_command_that_is_missing_is_named(tmp_path, scripts, monkeypatch):
    convert = scripts["convert"]
    monkeypatch.setattr(convert, "microsoft_office", lambda: [])
    monkeypatch.setattr(convert, "libreoffice", lambda: "")
    monkeypatch.setattr(convert, "browser", lambda: "")
    (tmp_path / "a.docx").write_bytes(b"x")
    (tmp_path / "a.html").write_bytes(b"x")
    with pytest.raises(RuntimeError, match="LibreOffice"):
        convert.to_pdf(tmp_path / "a.docx", tmp_path / "a.pdf")
    with pytest.raises(RuntimeError, match="Edge, Chrome or Chromium"):
        convert.to_pdf(tmp_path / "a.html", tmp_path / "a.pdf")


def test_a_picture_is_measured_from_its_header(scripts):
    from PIL import Image

    for form, extension in (("PNG", "png"), ("JPEG", "jpg"), ("GIF", "gif")):
        held = io.BytesIO()
        Image.new("RGB", (30, 20)).save(held, form)
        assert scripts["ooxml"].image_size(held.getvalue()) == (30, 20, extension)


