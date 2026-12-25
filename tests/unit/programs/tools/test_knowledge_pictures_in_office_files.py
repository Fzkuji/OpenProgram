"""The text in the pictures of Office files: found where the picture stands, within the limits of scanned pages."""
from __future__ import annotations

import io
import struct
import zipfile

import pytest
from PIL import Image

from openprogram.programs.tools.files import _office
from openprogram.programs.tools.knowledge.collections import pictures, reading, reasons
from tests.unit.programs.tools.test_office_files import R, W, package, paragraph

A = "http://schemas.openxmlformats.org/drawingml/2006/main"


def _png(shade: int = 0, size=(400, 300), **options) -> bytes:
    out = io.BytesIO()
    Image.new("L", size, shade).save(out, options.pop("format", "PNG"), **options)
    return out.getvalue()


def _emf(points: int) -> bytes:
    """The header of a drawing for Windows, ``points`` wide and high."""
    size = points * 10
    head = struct.pack("<II4i4iIIIIHHIIIiiii", 1, 108, 0, 0, size, size, 0, 0, points * 2540 // 72, points * 2540 // 72,
                       0x464D4520, 0x10000, 108, 1, 1, 0, 0, 0, 0, size, size, points * 254 // 720, points * 254 // 720)
    return head.ljust(200, b"\0")


@pytest.fixture
def seen(monkeypatch):
    """A recognizer that says the shade of each picture, and keeps the pictures it was given."""
    given: list[list] = []

    def texts(found, _alive):
        given.append(found)
        return [f"# shade {picture.getpixel((0, 0))}\nseen here" for picture in found]
    monkeypatch.setattr(pictures, "texts", texts)
    return given


def _drawn(relation: str, *, crop: str = "", turned: int = 0) -> str:
    return (f'<w:r><w:drawing xmlns:a="{A}"><docPr name="Picture"/><a:graphic><a:graphicData><a:pic><a:blipFill>'
            f'<a:blip r:embed="{relation}"/><a:srcRect {crop}/></a:blipFill><a:spPr><a:xfrm rot="{turned}"/></a:spPr></a:pic>'
            '</a:graphicData></a:graphic></w:drawing></w:r>')


def _document(path, body: str, media: dict[str, bytes]):
    names = {name.partition(".")[0]: name for name in media}
    package(path, {"word/document.xml": f'<w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>{body}</w:body></w:document>'},
            {"": {"r1": ("officeDocument", "word/document.xml")},
             "word/document.xml": {relation: ("image", f"media/{name}") for relation, name in names.items()}})
    with zipfile.ZipFile(path, "a") as archive:
        for name, data in media.items():
            archive.writestr(f"word/media/{name}", data)
    return str(path)


def _read(path):
    return reading.read_file(str(path), 1)


def test_a_picture_in_a_word_file_is_found_at_its_line_under_its_heading(tmp_path, seen):
    path = _document(tmp_path / "a.docx", (
        paragraph("Plan", '<w:outlineLvl w:val="0"/>') + paragraph("Before") + f"<w:p>{_drawn('one')}</w:p>" + paragraph("After")
        + f"<w:tbl><w:tr><w:tc><w:p>{_drawn('two')}</w:p></w:tc></w:tr></w:tbl><w:p>{_drawn('one')}</w:p>"
        + f"<w:p><w:del>{_drawn('three')}</w:del><w:r><w:t>left</w:t></w:r></w:p>"),
        {"one.png": _png(10), "two.jpg": _png(200, format="JPEG", quality=95), "three.png": _png(99)})
    got = _read(path)
    assert got.state == "ready"
    text = "\n".join(passage.content for passage in got.passages)
    assert text.count("shade 10") == 1, "a logo on every page is read once"
    assert "shade 200" in text and "shade 99" not in text, "in a table too; what was deleted is not there"
    assert text.index("Before") < text.index("[image: Picture]") < text.index("shade 10") < text.index("After")
    assert all(passage.heading == "Plan" for passage in got.passages), "what a picture says is no heading"
    with _office.opened(path, path) as reader:
        lines = _office.document_lines(reader)
    assert (got.passages[-1].place["end_line"], lines[got.passages[0].place["line"] - 1]) == (len(lines), "# Plan")
    assert [len(batch) for batch in seen] == [2]


def test_a_picture_is_read_as_it_is_shown(tmp_path, seen):
    wide = Image.new("L", (600, 400), 0)
    wide.paste(255, (300, 0, 600, 400))
    out = io.BytesIO()
    wide.save(out, "PNG")
    clear = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    clear.paste((10, 10, 10, 255), (100, 100, 200, 200))
    glass = io.BytesIO()
    clear.save(glass, "PNG")
    body = "".join(f"<w:p>{one}</w:p>" for one in (
        _drawn("half", crop='l="50000"'), _drawn("half", turned=5_400_000), _drawn("large"), _drawn("glass"), _drawn("small")))
    _read(_document(tmp_path / "a.docx", body, {
        "half.png": out.getvalue(), "large.png": _png(5, (5000, 1000)), "glass.png": glass.getvalue(), "small.png": _png(0, (100, 100))}))
    [(half, turned, large, on_white)] = seen
    assert half.size == (300, 400) and half.getpixel((0, 0)) == 255, "the part that is cut off is not searched"
    assert turned.size == (400, 600) and turned.getpixel((0, 0)) == 0 and turned.getpixel((0, 599)) == 255
    assert large.size == (2500, 500), "no more is held than is recognized"
    assert on_white.getpixel((0, 0)) == 255 and on_white.getpixel((150, 150)) == 10


def _slides(path, slides: list[bytes]):
    p = f'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="{A}" xmlns:r="{R}"'
    parts = {"ppt/presentation.xml": f'<p:presentation {p}><p:sldIdLst>'
             + "".join(f'<p:sldId id="{256 + at}" r:id="s{at}"/>' for at in range(len(slides))) + "</p:sldIdLst></p:presentation>"}
    links = {"": {"r1": ("officeDocument", "ppt/presentation.xml")},
             "ppt/presentation.xml": {f"s{at}": ("slide", f"slides/slide{at}.xml") for at in range(len(slides))}}
    for at in range(len(slides)):
        parts[f"ppt/slides/slide{at}.xml"] = (
            f'<p:sld {p}><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide {at}</a:t></a:r></a:p></p:txBody></p:sp>'
            '<p:pic><p:nvPicPr><p:cNvPr name="Shot"/></p:nvPicPr><p:blipFill><a:blip r:embed="i"/></p:blipFill></p:pic>'
            "</p:spTree></p:cSld></p:sld>")
        links[f"ppt/slides/slide{at}.xml"] = {"i": ("image", f"../media/m{at}.png")}
    package(path, parts, links)
    with zipfile.ZipFile(path, "a") as archive:
        for at, data in enumerate(slides):
            archive.writestr(f"ppt/media/m{at}.png", data)
    return str(path)


def test_the_pictures_of_slides_are_read_several_at_a_time_in_their_order(tmp_path, seen):
    told = []
    got = reading.read_file(_slides(tmp_path / "a.pptx", [_png(at) for at in range(10)]), 1, lambda **facts: told.append(facts))
    assert [len(batch) for batch in seen] == [8, 2] and {"page": 9, "pages": 10} in told
    assert [(passage.place["slide"], f"shade {passage.place['slide'] - 1}" in passage.content, passage.heading)
            for passage in got.passages] == [(at + 1, True, f"Slide {at}") for at in range(10)]


def test_the_limit_of_scanned_pages_holds_for_pictures(tmp_path, seen, monkeypatch):
    monkeypatch.setattr(reading, "_MOST_SCANNED", 3)
    got = _read(_slides(tmp_path / "a.pptx", [_png(at) for at in range(5)]))
    assert sum(len(batch) for batch in seen) == 3
    assert (got.state, got.reason) == (
        "partial", "the text in 2 of its 5 pictures is not searched: the text of 3 pictures is recognized at most")


def test_without_a_recognizer_the_document_is_searched_and_says_what_is_missing(tmp_path, monkeypatch):
    def none(*_args):
        raise pictures.NoRecognizer
    monkeypatch.setattr(pictures, "texts", none)
    got = _read(_slides(tmp_path / "a.pptx", [_png(0), _png(1)]))
    assert got.state == "partial" and "Slide 1" in got.passages[1].content
    assert got.reason == f"the text in 2 of its 2 pictures is not searched: {pictures.MISSING}"
    monkeypatch.setattr(reasons, "current", lambda: "zh")
    assert reasons.reason_text(got.reason).startswith("2 张图片中有 2 张的文字不会被搜索：")
    assert reasons.reason_text(got.reason).isascii() is False and "not" not in reasons.reason_text(got.reason)


def test_a_drawing_is_not_run_and_only_a_large_one_is_missed(tmp_path, seen):
    body = f"<w:p>{_drawn('small')}</w:p>" + paragraph("words")
    assert _read(_document(tmp_path / "a.docx", body, {"small.emf": _emf(40)})).state == "ready"
    got = _read(_document(tmp_path / "b.docx", f"<w:p>{_drawn('large')}</w:p><w:p>{_drawn('bad')}</w:p>" + paragraph("words"),
                          {"large.emf": _emf(400), "bad.png": b"\x89PNG\r\n\x1a\nbroken"}))
    assert got.reason == "the text in 2 of its 2 pictures is not searched: they are stored in a form that cannot be decoded"
    assert seen == []


def test_pictures_of_open_document_files_are_read_too(tmp_path, seen):
    space = "urn:oasis:names:tc:opendocument:xmlns:"
    names = " ".join(f'xmlns:{short}="{space}{long}:1.0"' for short, long in (
        ("office", "office"), ("text", "text"), ("draw", "drawing"))) + ' xmlns:xlink="http://www.w3.org/1999/xlink"'
    path = tmp_path / "a.odt"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        archive.writestr("content.xml", (
            f"<office:document-content {names}><office:body><office:text><text:p>Before</text:p><text:p>"
            '<draw:frame draw:name="Shot"><draw:image xlink:href="Pictures/a.svg"/><draw:image xlink:href="Pictures/a.png"/></draw:frame>'
            "</text:p></office:text></office:body></office:document-content>"))
        archive.writestr("Pictures/a.png", _png(7))
        archive.writestr("Pictures/a.svg", "<svg/>")
    got = _read(path)
    assert got.state == "ready" and "shade 7" in got.passages[0].content


def test_a_photo_without_letters_adds_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(pictures, "texts", lambda found, _alive: [" - 1"] * len(found))
    got = _read(_slides(tmp_path / "a.pptx", [_png()]))
    assert got.passages[0].content == "Slide 0\n[image: Shot]"


def test_light_letters_on_glass_get_a_dark_ground():
    glass = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
    glass.paste((250, 250, 250, 255), (100, 100, 200, 200))
    assert pictures._grey(glass).getpixel((0, 0)) == 0
