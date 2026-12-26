"""The file tools on text in the system's code page or in an encoding the file declares."""
from __future__ import annotations

import asyncio
import codecs
import itertools
import sys

import pytest

from openprogram.host._platform.ripgrep import ripgrep
from openprogram.programs.tools.files import grep as grep_module
from openprogram.programs.tools.files.apply_patch import execute as apply_patch
from openprogram.programs.tools.files.edit import edit
from openprogram.programs.tools.files.grep import grep
from openprogram.programs.tools.files.read import execute as read_file
from openprogram.programs.tools.files.write import execute as write_file
from openprogram.state.files import text_encoding

TEXT = "// 计算总价\r\nint total;  // 单位：元\nreturn total;\r\n"
#: One character each, whose two bytes in code page 936 are valid UTF-8.
SHORT = "学习"


def _call(tool, **arguments):
    result = asyncio.run(tool.execute("call", arguments, None, None))
    return "".join(block.text for block in result.content)


def _patch(path, *lines):
    return apply_patch(patch="\n".join(["*** Begin Patch", f"*** Update File: {path}", "@@", *lines, "*** End Patch"]))


@pytest.fixture
def code_page(monkeypatch):
    def use(name):
        monkeypatch.setattr(text_encoding, "_FALLBACK", name)
    monkeypatch.setattr(text_encoding, "reads_simplified_chinese", lambda: False)
    use("cp936")
    return use


@pytest.fixture(params=["with rg", "without rg"])
def search_program(request, monkeypatch):
    if request.param == "without rg":
        monkeypatch.setattr(grep_module, "ripgrep", lambda: None)
    elif ripgrep() is None:
        pytest.skip("rg is not installed")


@pytest.fixture
def source(tmp_path, code_page):
    path = tmp_path / "price.c"
    path.write_bytes(TEXT.encode("cp936"))
    return path


def test_text_in_the_code_page_is_read_and_the_encoding_is_said(source):
    note, header, *lines = read_file(str(source)).splitlines()
    assert "not UTF-8" in note and "cp936 (GBK)" in note and header.startswith("# ")
    assert lines == ["     1\t// 计算总价", "     2\tint total;  // 单位：元", "     3\treturn total;"]
    assert "cp936" in read_file(str(source), offset=3)  # Also where the page itself is ASCII.


@pytest.mark.parametrize("change", [
    lambda path: _call(edit, file_path=str(path), old_string="单位：元", new_string="单位：分"),
    lambda path: _patch(path, "-int total;  // 单位：元", "+int total;  // 单位：分"),
], ids=["edit", "apply_patch"])
def test_a_change_keeps_the_encoding_and_every_other_byte(source, change):
    assert "in cp936 (GBK)" in change(source)
    assert source.read_bytes() == TEXT.replace("单位：元", "单位：分").encode("cp936")


@pytest.mark.parametrize("change", [
    lambda path: _call(edit, file_path=str(path), old_string="元", new_string="😀"),
    lambda path: _patch(path, "-return total;", "+return total;  // 😀"),
    lambda path: write_file(str(path), "// 😀\n"),
], ids=["edit", "apply_patch", "write"])
def test_a_character_the_encoding_lacks_is_refused(source, change):
    answer = change(source)
    assert answer.startswith("Error: ") and "😀 (U+1F600) cannot be encoded" in answer and "cp936 (GBK)" in answer
    assert source.read_bytes() == TEXT.encode("cp936")


def test_a_patch_that_one_file_cannot_hold_changes_none(source, tmp_path):
    other = tmp_path / "a.txt"
    other.write_text("one\n", encoding="utf-8")
    answer = apply_patch(patch=(f"*** Begin Patch\n*** Update File: {other}\n@@\n-one\n+two\n"
                                f"*** Update File: {source}\n@@\n-return total;\n+😀\n*** End Patch"))
    assert "cannot be encoded" in answer
    assert other.read_text(encoding="utf-8") == "one\n"


def test_a_patch_moves_a_file_in_its_encoding(source, tmp_path):
    moved = tmp_path / "moved.c"
    assert "Updated" in _patch(source, "-return total;", "+return 总价;")
    answer = apply_patch(patch=(f"*** Begin Patch\n*** Update File: {source}\n*** Move to: {moved}\n@@\n"
                                "-return 总价;\n+return 0;\n*** End Patch"))
    assert answer.startswith(f"Moved {source}")
    assert moved.read_bytes() == TEXT.replace("return total", "return 0").encode("cp936")


def test_an_approved_change_writes_the_bytes_and_a_changed_file_is_refused(source, monkeypatch):
    from openprogram.runtime.permissions.approvals import file_state

    approved = file_state.capture("edit", {"file_path": str(source)})
    monkeypatch.setattr(file_state, "current_files", lambda: approved)
    assert "Edited" in _call(edit, file_path=str(source), old_string="单位：元", new_string="分")
    changed = TEXT.replace("单位：元", "分").encode("cp936")
    assert source.read_bytes() == changed
    source.write_bytes(changed + b"x")
    assert "File state changed" in _call(edit, file_path=str(source), old_string="分", new_string="元")
    assert source.read_bytes() == changed + b"x"


def test_a_file_written_anew_keeps_its_encoding(source):
    answer = write_file(str(source), "新的内容\n")
    assert "in cp936 (GBK)" in answer and "with the file's CRLF and LF line ends" in answer
    assert source.read_bytes() == "新的内容\r\n".encode("cp936")


@pytest.mark.parametrize(("content", "encoding"), [
    ('<meta charset="utf-8">新\n', "utf-8"), ('<meta charset="gbk">新\n', "cp936"), ("\ufeff新\n", "utf-8"),
])
def test_an_encoding_the_new_text_states_decides(source, content, encoding):
    write_file(str(source), content)
    assert source.read_bytes() == content.replace("\n", "\r\n").encode(encoding)


def test_a_file_with_lines_in_two_encodings_is_shown_and_not_changed(tmp_path, code_page):
    path, data = tmp_path / "log.txt", "使用制表符\n".encode() + "使用制表符\nend\n".encode("cp936")
    path.write_bytes(data)
    page = read_file(str(path))
    assert "beside lines in cp936" in page.splitlines()[0]
    assert "     1\t使用制表符\n     2\t使用制表符" in page
    for answer in (_call(edit, file_path=str(path), old_string="end", new_string="ende"), _patch(path, "-end", "+ende")):
        assert answer.startswith("Error: ") and "beside lines in cp936" in answer
    assert path.read_bytes() == data


def test_a_change_to_utf8_that_the_code_page_fits_too_is_said(tmp_path, code_page):
    path = tmp_path / "a.txt"
    path.write_bytes(f"{SHORT} = 1\n".encode("cp936"))
    path.read_bytes().decode("utf-8")
    assert "UTF-8" not in _call(edit, file_path=str(path), old_string="= 1", new_string="= 2")
    assert path.read_bytes() == f"{SHORT} = 2\n".encode("cp936")
    assert "in UTF-8, though what the file held is valid cp936 (GBK) too" in _call(
        edit, file_path=str(path), old_string="= 2", new_string="= 二")


def test_a_single_byte_page_does_not_decide_over_an_east_asian_one(tmp_path, code_page):
    code_page("cp1252")
    path = tmp_path / "price.c"
    text = f"{SHORT}\r\n{TEXT}"  # A line that is valid UTF-8 does not make it a file of two encodings.
    path.write_bytes(text.encode("cp936"))
    assert "Its bytes fit gb18030" in read_file(str(path)).splitlines()[0]
    # The bytes of an ASCII change are the same in either encoding.
    assert "Edited" in _call(edit, file_path=str(path), old_string="int total", new_string="long total")
    changed = text.replace("int total", "long total").encode("cp936")
    assert path.read_bytes() == changed
    for answer in (_call(edit, file_path=str(path), old_string="long total", new_string="é"),
                   _patch(path, "-return total;", "+return é;")):
        assert "would store this change differently" in answer
    assert path.read_bytes() == changed


def test_a_change_inside_a_character_of_another_fitting_encoding_is_refused(tmp_path, code_page):
    code_page("cp1252")
    path, data = tmp_path / "a.txt", "癈\n".encode("gbk")
    path.write_bytes(data)
    second = chr(data[1])
    assert second.isascii()
    assert "would store this change differently" in _call(edit, file_path=str(path), old_string=second, new_string="0")
    assert path.read_bytes() == data


def test_text_only_a_single_byte_page_fits_is_changed_in_it(tmp_path, code_page):
    code_page("cp1252")
    path = tmp_path / "a.txt"
    path.write_bytes("un café, déjà vu\r\n".encode("cp1252"))
    assert "in cp1252," in _call(edit, file_path=str(path), old_string="vu", new_string="là")
    assert path.read_bytes() == "un café, déjà là\r\n".encode("cp1252")


def test_gb18030_text_past_the_code_page_is_changed_in_gb18030(tmp_path, code_page):
    path, text = tmp_path / "a.txt", "姓名：𠮷田\n"
    path.write_bytes(text.encode("gb18030"))
    assert "𠮷田" in read_file(str(path))
    assert "in gb18030" in _call(edit, file_path=str(path), old_string="田", new_string="野")
    assert path.read_bytes() == text.replace("田", "野").encode("gb18030")


@pytest.mark.parametrize("system", ["cp936", "cp1252", "utf-8"])
def test_a_declared_encoding_holds_on_every_system(tmp_path, code_page, system):
    code_page(system)
    path, text = tmp_path / "page.html", '<meta charset="gb2312">\n<p>镕—“引”</p>\n'
    path.write_bytes(text.encode("gbk"))  # Not all of it is in GB2312.
    page = read_file(str(path))
    assert "is in gbk, as it declares" in page.splitlines()[0] and "镕—“引”" in page
    assert "Updated" in _patch(path, "-<p>镕—“引”</p>", "+<p>新</p>")
    assert path.read_bytes() == '<meta charset="gb2312">\n<p>新</p>\n'.encode("gbk")


def test_control_characters_do_not_rule_out_a_declared_encoding(tmp_path):
    path = tmp_path / "a.py"
    path.write_bytes(b"# coding: latin-1\nx = '\x92\xe9'\ny = 1\n")
    assert "Edited" in _call(edit, file_path=str(path), old_string="y = 1", new_string="y = 2")
    assert path.read_bytes() == b"# coding: latin-1\nx = '\x92\xe9'\ny = 2\n"


def test_without_a_code_page_an_unstated_encoding_stays_unknown(tmp_path, code_page):
    code_page("utf-8")
    path = tmp_path / "a.txt"
    path.write_bytes(TEXT.encode("cp936"))
    assert "states no encoding; \ufffd marks" in read_file(str(path)).splitlines()[0]
    for answer in (_call(edit, file_path=str(path), old_string="total;", new_string="x"), _patch(path, "-return total;", "+x")):
        assert "is not valid UTF-8" in answer
    assert write_file(str(path), "新\n") == (
        f"Wrote 4 bytes to {path}; in UTF-8, as the encoding the file had is not known")
    assert path.read_text(encoding="utf-8") == "新\n"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_a_byte_order_mark_stays(tmp_path, encoding):
    path = tmp_path / "a.txt"
    path.write_bytes("一\r\n二\r\n".encode(encoding))
    assert "Updated" in _patch(path, "-一", "+甲")
    assert path.read_bytes() == "甲\r\n二\r\n".encode(encoding)
    write_file(str(path), "丙\n")
    assert path.read_bytes() == "丙\r\n".encode(encoding)


def test_a_search_finds_and_shows_text_in_the_code_page(tmp_path, source, search_program):
    other = tmp_path / "new.c"
    other.write_text(TEXT, encoding="utf-8", newline="")
    both = {str(source), str(other)}
    assert set(_call(grep, pattern="单位", path=str(tmp_path)).splitlines()) == both
    # ``.`` crosses the characters between the ASCII ends.
    assert set(_call(grep, pattern="int.*元", path=str(tmp_path)).splitlines()) == both
    assert set(_call(grep, pattern=";.+：", path=str(tmp_path), output_mode="count").splitlines()) == {f"{p}:1" for p in both}
    for pattern in ("int total", "int total.*"):
        shown = _call(grep, pattern=pattern, path=str(tmp_path), output_mode="content").splitlines()
        assert set(shown) == {f"{path}:2:int total;  // 单位：元" for path in both} and len(shown) == 2
    assert _call(grep, pattern="单位", path=str(source), output_mode="count").endswith("1")
    assert _call(grep, pattern="没有", path=str(tmp_path)).startswith("No matches (ignored files are left out")
    assert _call(grep, pattern="没有", path=str(source)) == "No matches"


def test_a_search_finds_text_in_every_encoding_a_file_states(tmp_path, code_page, search_program):
    code_page("utf-8")  # As on macOS and Linux: no code page helps.
    texts = {
        "gbk.py": ("# coding: gbk\nname = '单位'\n", "gbk"),
        "page.html": ("<meta charset=\"big5\">\n<p>單位</p>\n", "big5"),
        "sjis.xml": ("<?xml version=\"1.0\" encoding=\"Shift_JIS\"?>\n<a>単位</a>\n", "shift_jis"),
        "latin.py": ("# coding: latin-1\nname = 'Größe'\n", "latin-1"),
        "hz.py": ("# coding: cp852\nname = 'Größe'\n", "cp852"),  # rg does not know this one.
        "utf16.txt": ("单位\n", "utf-16"),
        "utf8.txt": ("单位 Größe\n", "utf-8"),
    }
    for name, (text, encoding) in texts.items():
        (tmp_path / name).write_bytes(text.encode(encoding))

    def found(pattern, **options):
        answer = _call(grep, pattern=pattern, path=str(tmp_path), **options)
        return {line.removeprefix(str(tmp_path) + "\\").removeprefix(str(tmp_path) + "/") for line in answer.splitlines()}

    assert found("单位") == {"gbk.py", "utf16.txt", "utf8.txt"}
    assert found("[單単]位") == {"page.html", "sjis.xml"}
    assert found("gr.ße", case_insensitive=True) == {"latin.py", "hz.py", "utf8.txt"}
    assert found("name = '.+'", output_mode="content") == {
        "gbk.py:2:name = '单位'", "latin.py:2:name = 'Größe'", "hz.py:2:name = 'Größe'"}
    assert found("单位", glob="*.py") == {"gbk.py"}
    assert found("单位", file_type="html", include_ignored=True) == {"No matches"}
    # Later pages follow one order across the encodings.
    pages = [found("单位|Größe", head_limit=1, offset=offset) for offset in (1, 2, 3, 4)]
    assert len({name for page in pages for name in page if not name.startswith("[")}) == 4
    assert found("单位|Größe", offset=5) == {"No matches"}


def test_a_search_finds_the_lines_of_both_encodings_of_one_file(tmp_path, code_page, search_program):
    path = tmp_path / "log.txt"
    path.write_bytes("第一行：单位元\n".encode() * 2 + "第二行：单位分\n".encode("cp936"))
    assert _call(grep, pattern="单位.", path=str(tmp_path), output_mode="content").splitlines() == [
        f"{path}:1:第一行：单位元", f"{path}:2:第一行：单位元", f"{path}:3:第二行：单位分"]
    assert _call(grep, pattern="单位分", path=str(path), output_mode="count") == f"{path}:1"


@pytest.mark.skipif(sys.platform != "win32", reason="the ANSI code page of Windows")
def test_the_code_page_of_this_windows_is_used(tmp_path):
    page = text_encoding.code_page()
    if page is None:
        pytest.skip("the system's code page is UTF-8")
    text = {"cp936": "中文", "cp932": "日本語", "cp949": "한국어", "cp950": "繁體"}.get(page, "naïve … à la")
    try:
        data = f"{text}\r\nend\r\n".encode(page)
    except UnicodeEncodeError:
        pytest.skip(f"no sample for {page}")
    path = tmp_path / "a.txt"
    path.write_bytes(data)
    assert text in read_file(str(path)) and page in read_file(str(path)).splitlines()[0]
    assert "Edited" in _call(edit, file_path=str(path), old_string="end", new_string="done")
    assert path.read_bytes() == data.replace(b"end", b"done")


def test_a_reader_of_chinese_gets_chinese_text_on_a_western_system(tmp_path, code_page, monkeypatch):
    code_page("cp1252")
    monkeypatch.setattr(text_encoding, "reads_simplified_chinese", lambda: True)
    path, text = tmp_path / "a.txt", "第一行：你好，世界。\r\nend\r\n"
    path.write_bytes(text.encode("gb18030"))
    assert text_encoding.read_text(path) == text.replace("\r\n", "\n")  # An AGENTS.md reads as the tools show it.
    assert "你好，世界" in read_file(str(path)) and "gb18030" in read_file(str(path)).splitlines()[0]
    assert "Edited" in _call(edit, file_path=str(path), old_string="世界", new_string="中国")
    assert path.read_bytes() == text.replace("世界", "中国").encode("gb18030")


@pytest.mark.parametrize("change", [
    lambda path, old, new: _call(edit, file_path=str(path), old_string=old, new_string=new),
    lambda path, old, new: _patch(path, f"-{old}", f"+{new}"),
], ids=["edit", "apply_patch"])
def test_an_emoji_in_chinese_text_on_a_western_system_does_not_change_how_it_is_read(tmp_path, code_page, monkeypatch, change):
    code_page("cp1252")
    monkeypatch.setattr(text_encoding, "reads_simplified_chinese", lambda: True)
    path = tmp_path / "a.txt"
    path.write_bytes("中文笔记\r\nend\r\n".encode("gb18030"))
    assert "in gb18030" in change(path, "end", "😀😀")
    assert "in gb18030" in change(path, "😀😀", "再写一行")
    assert path.read_bytes() == "中文笔记\r\n再写一行\r\n".encode("gb18030")
    # Too few characters are left to tell Chinese from the code page.
    before = path.read_bytes()
    refused = _call(edit, file_path=str(path), old_string="中文笔记\n再写一行", new_string="中文")
    assert refused.startswith("Error: ") and "would be read as another text" in refused
    assert path.read_bytes() == before


@pytest.mark.parametrize("page", ["cp1252", "cp936", "cp932", "cp950", "cp1251", "utf-8"])
@pytest.mark.parametrize("chinese", [False, True], ids=["", "reads chinese"])
def test_what_is_written_is_read_back(tmp_path, code_page, monkeypatch, page, chinese):
    code_page(page)
    monkeypatch.setattr(text_encoding, "reads_simplified_chinese", lambda: chinese)
    files = {"gb18030": ["第一行：你好，世界。\r\nend\r\n", "字符𠮷和㐀，都是汉字。\n", "中文\n"], "cp932": ["これは日本語です。\r\nend\r\n"],
             "cp1252": ["un café, déjà vu\r\nend\r\n", "price 5 €\n"], "cp950": ["這是繁體中文的文件。\r\n"], "cp949": ["한국어 문서입니다.\r\n"],
             "cp1251": ["Это русский текст.\r\n"], "cp1256": ["مرحبا\n"], "utf-8": ["héllo 中\r\n"], "utf-8-sig": ["héllo 中\r\n"],
             "utf-16": ["héllo 中\r\n"], "utf-32": ["héllo 中\n"]}
    accepted = 0
    for encoding, texts in files.items():
        for body, start in itertools.product(texts, ("", f"# coding: {encoding}\n")):
            data = (start + body).encode(encoding)
            try:
                file = text_encoding.file_text(data)
            except text_encoding.UndecodableText:
                continue
            text = file.text
            news = [text, "", body, text[:1], text[:2], text[:len(text) // 2], text[-3:], "".join(filter(str.isascii, text)),
                    *(text + added for added in ("😀", "😀😀😀", "é", "新", "新的文字", "\ufeff", "\x85", "\ue000", "\0")),
                    *(f"# coding: {name}\n{body}" for name in ("gbk", "utf-8", "latin-1", "shift_jis", "big5"))]
            for new, write in itertools.product(news, (
                    file.encoded, lambda new: text_encoding.as_the_file(new, data),
                    lambda new: text_encoding.rewritten(tmp_path / "a.txt", data, new)[0])):
                try:
                    stored = write(new)
                except text_encoding.UnwritableText:
                    continue
                stored = stored if isinstance(stored, bytes) else stored.encode()
                again = text_encoding.file_text(stored)
                assert text_encoding.with_lf(again.text) == text_encoding.with_lf(new), (encoding, start, new)
                accepted += 1
    assert accepted > 500


def test_an_encoding_goes_with_the_declaration_that_states_it(tmp_path, code_page):
    path = tmp_path / "a.py"
    path.write_bytes("# coding: big5\nx = '中文'\n".encode("big5"))
    assert "in utf-8, while the file was in big5" in _call(edit, file_path=str(path), old_string="# coding: big5\n", new_string="")
    assert path.read_bytes() == "x = '中文'\n".encode()
    # A byte order mark states UTF-16, until the text declares another encoding.
    start = codecs.BOM_UTF16_LE
    path.write_bytes(start + "# coding: utf-8\nx = '中文'\n".encode("utf-16-le"))
    assert "Edited" in _call(edit, file_path=str(path), old_string="x", new_string="y")
    assert path.read_bytes() == start + "# coding: utf-8\ny = '中文'\n".encode("utf-16-le")
    assert "in gbk, while the file was in utf-16-le" in write_file(str(path), "# coding: gbk\ny = '中文'\n")
    assert path.read_bytes() == "# coding: gbk\ny = '中文'\n".encode("gbk")
    # The declaration is within the first 4096 bytes of GBK, though not of the same text in UTF-8.
    path = tmp_path / "a.html"
    page = "<!--" + "中" * 900 + '--><meta charset="gbk">\nend\n'
    path.write_bytes(page.encode("gbk"))
    assert "Edited" in _call(edit, file_path=str(path), old_string="end", new_string="ende")
    assert path.read_bytes() == page.replace("end", "ende").encode("gbk")


@pytest.mark.parametrize("data", [
    "un café, déjà vu: où, là, Ünïcödé\r\n".encode("cp1252"), "これは日本語です。".encode("cp932"),
    "這是繁體中文的文件。".encode("cp950"), "éàü ÀÉ ßß".encode("cp1252"),
])
def test_other_text_is_not_taken_for_chinese(data):
    assert not text_encoding._is_simplified_chinese(data)


def test_a_reader_of_chinese_finds_chinese_text_on_a_western_system(tmp_path, code_page, monkeypatch, search_program):
    code_page("cp1252")
    monkeypatch.setattr(text_encoding, "reads_simplified_chinese", lambda: True)
    files = {"a.c": TEXT.encode("cp936"), "b.c": TEXT.encode(), "c.c": "un café, déjà vu : 1\r\n".encode("cp1252")}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    first, second, third = (str(tmp_path / name) for name in files)
    assert set(_call(grep, pattern="单位", path=str(tmp_path)).splitlines()) == {first, second}
    assert _call(grep, pattern="déjà", path=str(tmp_path)) == third
    assert sorted(_call(grep, pattern=" .+", path=str(tmp_path), output_mode="count").splitlines()) == [
        f"{first}:3", f"{second}:3", f"{third}:1"]


@pytest.mark.parametrize("page", ["cp1252", "cp936", "cp932"])
@pytest.mark.parametrize("data", [
    "计算总价，单位：元。\n这是一个测试文件".encode()[:-1],
    "第一行\n计算总价".encode() + b"\xe4\n" + "这是一个测试\n".encode(),
    "déjà vu, un café où là ï".encode()[:-1],
], ids=["end", "middle", "french"])
def test_utf8_with_a_character_cut_off_is_not_taken_for_the_code_page(tmp_path, code_page, page, data):
    code_page(page)
    path = tmp_path / "a.txt"
    path.write_bytes(data)
    shown = read_file(str(path))
    assert "not valid UTF-8" in shown.splitlines()[0]
    assert data.decode("utf-8", "replace").splitlines()[-1] in shown
    assert text_encoding.decoded(data) == data.decode("utf-8", "replace")
    word = "vu" if b"vu" in data else "总价"
    assert "is not valid UTF-8" in _call(edit, file_path=str(path), old_string=word, new_string="新")
    assert path.read_bytes() == data


def test_shift_jis_on_chinese_windows_is_not_changed_as_gbk(tmp_path, code_page):
    path, text = tmp_path / "a.txt", "これは日本語です。\r\nend\r\n"
    path.write_bytes(text.encode("cp932"))
    assert "Its bytes fit cp932" in read_file(str(path)).splitlines()[0]
    assert "would store this change differently" in _call(edit, file_path=str(path), old_string="end", new_string="完")
    assert path.read_bytes() == text.encode("cp932")
    assert "Edited" in _call(edit, file_path=str(path), old_string="end", new_string="done")
    assert path.read_bytes() == text.replace("end", "done").encode("cp932")


@pytest.mark.parametrize("data", ["price 5 €\nend\n", "a – b, 5 €\nend\n"])
def test_a_sign_of_a_western_text_does_not_make_it_east_asian(tmp_path, code_page, data):
    code_page("cp1252")
    path = tmp_path / "a.txt"
    path.write_bytes(data.encode("cp1252"))
    assert "Edited" in _call(edit, file_path=str(path), old_string="end", new_string="finí")
    assert path.read_bytes() == data.replace("end", "finí").encode("cp1252")


def test_a_character_the_codec_would_replace_is_refused(tmp_path):
    path, data = tmp_path / "a.py", b"# coding: shift_jis\nx = 1\n"
    path.write_bytes(data + "# 表\n".encode("shift_jis"))
    before = path.read_bytes()
    # Python's codec stores a backslash for the yen sign.
    assert "¥ (U+00A5) cannot be encoded" in _call(edit, file_path=str(path), old_string="x = 1", new_string="x = '¥'")
    assert path.read_bytes() == before


@pytest.mark.parametrize(("start", "charset", "encoding"), [
    ('<meta charset="gb2312">', "utf-8", "utf-8"), ('<meta charset="gb2312">', "gb18030", "gbk"),
    ('<meta charset="gb2312">', "big5", "big5"), ("<title>", "utf-8", "utf-8"),
])
def test_a_change_of_the_declaration_changes_the_encoding(tmp_path, code_page, start, charset, encoding):
    path, text = tmp_path / "page.html", f"{start}\r\n<p>中文</p>\r\n"
    path.write_bytes(text.encode("gbk"))
    new = f'<meta charset="{charset}">'
    assert "Edited" in _call(edit, file_path=str(path), old_string=start, new_string=new)
    assert path.read_bytes() == text.replace(start, new).encode(encoding)
    assert "中文" in read_file(str(path))


def test_a_file_that_is_no_text_is_not_changed(tmp_path, code_page):
    path = tmp_path / "a.bin"
    for data in (b"PK\x03\x04end\x00\x01\xff\xfe", b"\x89PNG\r\n\x1a\nend\xff\x81\x80", b"\xff\xfeend"):
        path.write_bytes(data)
        for answer in (_call(edit, file_path=str(path), old_string="end", new_string="x"), _patch(path, "-end", "+x")):
            assert answer.startswith("Error: ")
        assert path.read_bytes() == data


def test_a_script_written_anew_starts_with_its_interpreter_line(tmp_path):
    path = tmp_path / "run.sh"
    path.write_bytes(b"\xef\xbb\xbf#!/bin/sh\necho 1\n")
    write_file(str(path), "#!/bin/sh\necho 2\n")
    assert path.read_bytes() == b"#!/bin/sh\necho 2\n"
