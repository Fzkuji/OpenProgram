---
name: office-files
description: Make, change or convert Word, Excel, PowerPoint and PDF files (.docx, .xlsx, .pptx, .pdf; old .doc, .xls, .ppt). Use it whenever the user wants a document, spreadsheet, slide deck or PDF as a file, or a change at a place in one.
category: documents
version: 1
---

# Word, Excel, PowerPoint and PDF files

The scripts in `scripts/` need only Python's standard library, and those for PDF also `pypdf`, which `execute_code` has, so nothing has to be installed. Work in this order:

1. Read what the user gave you. `read` shows the content of Word, Excel, PowerPoint, OpenDocument, RTF and PDF files, the formats of Office 97 to 2003 too; `cells="Sheet1!A1:F40"` picks a part of a workbook.
2. Write the content first: the message, the sections, the real numbers. Never fill a gap with invented data; say what is missing.
3. Generate the file into a temporary folder with the scripts below.
4. Check it (see "Check the result"), correct it, and check again.
5. Publish it with `write(file_path="<final path>", source_path="<temporary file>")`, which records it in the file history. A final file that exists already must be read first.

## Run the scripts

Use `execute_code`, whose Python is always present. `SKILL` is the directory reported with this text. In a conversation on another machine (SSH, WSL, a container) the scripts were copied there and run there with its `python3`, and `write(file_path=..., source_path=...)` publishes a file of that machine or one the user attached.

```python
import sys
sys.dont_write_bytecode = True      # the skill's folder belongs to the program
sys.path.insert(0, SKILL + "/scripts")
from word import Document           # or: from excel import Workbook / from powerpoint import Deck
```

Without `execute_code`, any Python 3.9 or later runs the same code. `python -B SKILL/scripts/convert.py tools` lists what else the computer has (Microsoft Office, LibreOffice, a browser, Python libraries). When python-docx, openpyxl or python-pptx is already there you may use it, for example to change a workbook's cells. Do not install anything unless the user agrees.

## Word

```python
doc = Document("Third quarter report", author="", page="A4")      # page="Letter" for the US and Canada
doc.running(header="Third quarter report", footer="Internal")     # page numbers are on
doc.title("Third quarter report", "1 October 2026")
doc.contents()                                                    # only when there are more than about 5 pages
doc.heading("Summary")                                            # levels 1 to 4
doc.text("Sales grew by **12 %**. See [the data](https://example.com).")
doc.bullets(["First point", ("A detail", 1)])
doc.numbers(["First step", "Second step"])
doc.table([["Region", "Sales"], ["North", "1,200"]], caption="Table 1. Sales by region")
doc.image("chart.png", width_cm=14, caption="Figure 1. Sales by month", alt="Sales rise from May")
doc.quote("..."); doc.code("..."); doc.page_break()
doc.save("report.docx")
```

- Use `heading` for every heading: the outline, the navigation pane and the contents depend on it.
- For a text in Chinese, Japanese or Korean pass `language="zh-CN"` and a font of that language in `east_asian_font`, such as "SimSun", "Microsoft YaHei", "PingFang SC" or "Yu Gothic".
- Letters, contracts and forms keep plain black: `color="000000"`.

## Excel

```python
import datetime
book = Workbook("Sales 2026")
sheet = book.sheet("Sales", [
    ["Region", "Quarter end", "Sales", "Share"],
    ["North", datetime.date(2026, 9, 30), 1200, "=C2/C$4"],
    ["South", datetime.date(2026, 9, 30), 900, "=C3/C$4"],
    ["Total", None, "=SUM(C2:C3)", "=SUM(D2:D3)"],
], total=True, formats={"C": "#,##0", "D": "0.0%"})
sheet.chart("column", "Sales by region", "A2:A3", {"Sales": "C2:C3"}, at="F2")   # column, bar, line, area, pie
book.save("sales.xlsx")
```

- Numbers are numbers and dates are dates, never text. Percentages are fractions with a `%` format.
- Every total, share and difference is a formula, so that the workbook follows a change of its data. Put assumptions in cells of their own with a label and refer to them.
- One table per sheet, starting at A1, with one header row. Explanations go to a sheet "Notes".
- `save` calculates the formulas it knows (arithmetic, comparisons, `SUM`, `SUMIFS`, `COUNTIF`, `AVERAGE`, `IF`, `IFERROR`, `ROUND`, `VLOOKUP`, `INDEX`, `MATCH`, `XLOOKUP`, dates, texts and others; the list is `formulas.FUNCTIONS`) and stores the results, which `read` then shows. A formula it does not know has no result until a program opens the file; `read` says so. Compare important results with your own calculation.
- A formula is written in English with commas between the arguments. `save` refuses one that Excel could not read, and functions that fill several cells (`FILTER`, `UNIQUE`, `SORT`): write their results as values.

## PowerPoint

```python
deck = Deck("Sales 2026", footer="Sales review")
deck.cover("Sales grew by 12 % in the third quarter", "Sales team\nOctober 2026")
deck.section("Results")
deck.bullets("The north brought two thirds of the growth", ["Two new shops", ("Opened in July", 1)], image="map.png", alt="...", notes="What to say")
deck.columns("Two ways to go on", [("Expand", ["..."]), ("Consolidate", ["..."])])
deck.figures("Three numbers sum up the quarter", [("+12 %", "sales"), ("4,200", "orders"), ("98 %", "on time")])
deck.table("The south fell behind", [["Region", "Sales"], ["North", "1,200"], ["South", "900"]])
deck.chart("Growth started in July", "column", ["Q1", "Q2", "Q3"], {"2025": [3, 4, 4], "2026": [4, 4, 6]}, takeaway="Q3 is 50 % above last year")
deck.picture("The new shop", "shop.jpg", caption="Opened on 3 July")
deck.save("sales.pptx")
```

- One message per slide, written as a sentence in its title. At most about six short items; the details go to `notes`.
- Show numbers as a chart, a table or `figures`, not as bullets. Change the kind of slide from one to the next.
- `color` (cover, titles, table header) and `accent` (large numbers, bullets) take the user's or company's colours as RRGGBB.

## PDF

- From a Word, Excel or PowerPoint file: `convert.to_pdf("report.docx", "report.pdf")`. It uses Microsoft Office on Windows, else LibreOffice.
- From a page you design: write one HTML file with `@page { size: A4; margin: 2cm }`, `break-inside: avoid` on tables and figures and the fonts of the computer, then `convert.to_pdf("report.html", "report.pdf")`. It uses Edge, Chrome or Chromium. This works without any Office program.
- To join, split, rotate or fill PDFs use `pypdf`. To change words on a page see "Change one place"; for more than a few sentences change the source and convert again.
- To make a Word file of a PDF: `pdf_to_word.convert("in.pdf", "out.docx")`. It takes over headings, paragraphs, lists, tables and pictures, not the look of the pages, and returns what it left out.

## Change one place

The user points at a place in the file viewer, or you look for it. A place is written the same everywhere: `p12` or `p12-p14` in a Word document, `header1:p2`, `footnotes:p3` or `comments:p1` in its other parts, `slide3:p4`, `slide3` or `notes3:p1` in a presentation, `'Sheet 1'!B2:D5` in a workbook. Change that place and nothing else.

```python
import places
places.find("in.docx", "third quarter")                          # [("p12", "Sales in the third quarter ..."), ...]
places.read("in.docx", "p12-p14")                                # [("p12", text), ...]
places.change("in.docx", "out.docx", {"p12": "The new text."}, expected={"p12": "The text the user saw."})
places.change("in.xlsx", "out.xlsx", {"Data!B2": 1300, "Data!C2:C4": [["=B2*2"], ["=B3*2"], ["=B4*2"]]})
places.format("in.docx", "out.docx", {"p12": {"bold": True, "only": "new"}, "p13": {"align": "center", "size": 14}})
```

- A paragraph takes a text, a list of texts (as many paragraphs), None (it is deleted) or `places.Xml(...)`, whose present state `places.xml(file, place)` shows. Words that stay keep their format. Give all changes of one file in one call: the numbers are those of the file before it.
- `expected` stops the change when the place says something else by now. Then read it again and look for the words.
- A cell takes a number, a text, True or False, a date, a formula with `=` or None. Formulas are calculated again.
- A look has `bold`, `italic`, `underline`, `color`, `size`, `font`, `align` and `only`; a cell also `fill` and `number`.

```python
import pdf_places
pdf_places.read("in.pdf", 3)                                     # the paragraphs of page 3
pdf_places.replace("in.pdf", "out.pdf", 3, "the old words", "the new words", near=(72, 411))
```

`replace` sets the paragraph again in its own room and font. It says why when it cannot: a scanned page, a password, an author who forbids changes, a text that is too long for the place. `near` is needed only when the words occur more than once on the page. Several changes go one after the other, each from the file the last one wrote.

Both read the new file again and raise an error, without a file, when something is wrong. Then publish it under the same name with `write(file_path="report.docx", source_path="out.docx")`: the file viewer shows what changed, and the user can undo it. When the report says that the original is signed, ask the user before you publish the changed file.

## Translate a document

Use the tool `translate_document`, or `openprogram translate FILE --to LANGUAGE` where you do not have it. It keeps layout, pictures and formulas, uses the user's glossary and writes a new file. In a workbook it also translates the names of the sheets with every reference to them, and the answer lists the new names. Do not translate a whole document yourself. For a part of one, translate the text and use `places.change`.

## Change an existing file

Keep what the user has: its styles, layout and everything you were not asked about. Never rebuild a file from its text. For words and cells use "Change one place"; this is for everything else.

```python
import ooxml
ooxml.parts("in.docx")                       # word/document.xml, word/header1.xml, ppt/slides/slide1.xml, xl/worksheets/sheet1.xml ...
xml = ooxml.part("in.docx", "word/document.xml")
ooxml.replace("in.docx", "out.docx", {"word/document.xml": [("<w:t>2025</w:t>", "<w:t>2026</w:t>")]})
```

Each old text must occur exactly once; take more of the XML around it when it does not. Word splits a sentence into several `<w:r>` runs, so look at the XML before you replace. Text needs `&amp;`, `&lt;` and `&gt;`. In a workbook, shared texts are in `xl/sharedStrings.xml`, and one entry can serve many cells. Give the result a new name unless the user asked to overwrite the file.

After a change in a workbook's cells `ooxml.replace` calculates its formulas again and stores the results, also those in charts. A formula it does not know, and one that uses its result, is left without a result until Excel or LibreOffice opens the file; `convert.modern("out.xlsx", "final.xlsx")` fills in all of them when one of the two is present. openpyxl stores no results at all: `recalculate.workbook("in.xlsx", "out.xlsx")` adds them and says how many formulas of how many have one.

The old and foreign formats (.doc, .xls, .ppt, .rtf, .odt, .ods, .odp, .xlsb) are read-only here. To change such a file, make a new one of it first: `convert.modern("old.doc", "new.docx")`, also `.xlsx` and `.pptx`. It needs Microsoft Office or LibreOffice; without them, write a new file from what `read` shows and tell the user that the layout is new.

## Check the result

1. `check.problems("report.docx")` finds what would make Word, Excel or PowerPoint repair or refuse the file; an empty list means that nothing was found. Always run it after `ooxml.replace`.
2. `read` the new file: the order, the numbers, no placeholder text, no empty slide.
3. Look at it:

```python
import check, convert
print(check.problems("report.docx"))
convert.to_pdf("report.docx", "check.pdf")
convert.pages("check.pdf", "check-pages")    # page-001.png ... ; look at each with the read tool
```

Look for text that is cut off or overlaps, a table wider than its page, a heading alone at the foot of a page, a nearly empty last page, characters shown as boxes, and `#REF!` or `########` in cells. Correct them in the code and generate again.

`pages` uses Windows or macOS itself, else Poppler, MuPDF, Ghostscript or a browser (Edge, Chrome, Chromium; about three seconds a page, so give `execute_code` a longer `timeout`). It also shows the pages of a scanned PDF that has no text.

When neither Microsoft Office nor LibreOffice is there, a Word, Excel or PowerPoint file cannot be shown as pages. Then tell the user that you checked the content and the file's structure but not the look.
