"""The encoding of text a person or another program wrote.

A byte order mark at the start states it. Windows PowerShell 5.1 writes
redirected output as UTF-16, ``regedit`` exports UTF-16, and such text is half
zero bytes: a test for zero bytes alone takes it for a binary file. Text
without a mark is UTF-8, or in the Windows ANSI code page, which
``Set-Content`` of PowerShell 5.1 and older editors write.
"""
from __future__ import annotations

import codecs
import hashlib
import locale
import logging
import os
import re
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Callable

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.host._platform.language import tr

_log = logging.getLogger(__name__)

#: Codec of text that is not UTF-8: the ANSI code page on Windows. It does not
#: change with Python's UTF-8 mode, as the locale encoding does.
_FALLBACK = "mbcs" if sys.platform == "win32" else "utf-8"

#: UTF-32 LE before UTF-16 LE, whose mark is the start of the other's.
BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)

#: How many bytes at the start of a file say whether it holds text.
HEAD_BYTES = 8192

#: The encoding of a text that can be shown, but not stored again as it was.
UNKNOWN = "unknown"

_LINE_END_RE = re.compile(r"(\r\n|\r|\n)")
_LINE_ENDS = {"\r\n": "CRLF", "\n": "LF", "\r": "CR"}

#: What bytes that are not UTF-8 look like, as a regular expression of ripgrep: a byte that
#: never occurs, a character that is too short or too long, or written in a form UTF-8 forbids.
NOT_UTF_8 = (
    r"(?-u:[\xC0\xC1\xF5-\xFF]|\xE0[\x80-\x9F]|\xED[\xA0-\xBF]|\xF0[\x80-\x8F]|\xF4[\x90-\xBF]"
    r"|(?:^|[\x00-\x7F])[\x80-\xBF]|[\xC2-\xDF][\x80-\xBF]{2}|[\xE0-\xEF][\x80-\xBF]{3}|[\xF0-\xF4][\x80-\xBF]{4}"
    r"|(?:[\xC2-\xDF]|[\xE0-\xEF][\x80-\xBF]?|[\xF0-\xF4][\x80-\xBF]{0,2})(?:[^\x80-\xBF]|$))"
)

_PEP263_ENCODING_RE = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.MULTILINE)
_XML_ENCODING_RE = re.compile(rb"""<\?xml[^>]+encoding=["']([-\w.]+)["']""", re.IGNORECASE)
_META_CHARSET_RE = re.compile(rb"""<meta[^>]+charset=["']?([-\w.]+)["']?""", re.IGNORECASE)
_ASCII = bytes(range(32, 127))

#: The East Asian code pages of Windows. Bytes that are no text in one of them
#: do not decode, while a single-byte page such as 1252 decodes nearly any.
_DOUBLE_BYTE = {"cp932": "Shift-JIS", "cp936": "GBK", "cp949": "Korean", "cp950": "Big5"}

#: What stands for a byte that is no text in a code page: a C1 control character or one for private use.
_NO_TEXT_RE = re.compile("[\x80-\x9f\ue000-\uf8ff]")
#: What single bytes of a Western text are in a double-byte page: © and ° are half-width katakana.
_SINGLE_BYTES_RE = re.compile("[\x80-\xa0\uf8f0-\uf8f3\uff61-\uff9f]")
#: A character of GB18030 outside ASCII. Group 1 holds one of two bytes and is empty for one of four, such as an emoji.
_GB18030_RE = re.compile(rb"[\x81-\xfe][\x30-\x39][\x81-\xfe][\x30-\x39]|([\x81-\xfe][\x40-\xfe])")


def wide_encoding(head: bytes) -> tuple[str, bytes] | None:
    """``(encoding, mark)`` when ``head``, the start of a file, is UTF-16 or UTF-32 text.

    The bytes after the mark have to decode, and to no NUL: a binary file can
    begin with the same two bytes. ``head`` may stop inside a character.
    """
    for mark, encoding in BYTE_ORDER_MARKS:
        if encoding == "utf-8" or not head.startswith(mark):
            continue
        try:
            text = codecs.getincrementaldecoder(encoding)().decode(head[len(mark):])
        except UnicodeDecodeError:
            continue
        if "\0" not in text:
            return encoding, mark
    return None


def holds_text(data: bytes) -> bool:
    """Whether a file that starts with ``data`` holds text: no NUL character is in its first :data:`HEAD_BYTES`."""
    head = data[:HEAD_BYTES]
    return b"\0" not in head or wide_encoding(head) is not None


def _declaration(head: bytes) -> re.Match[bytes] | None:
    """Where the text of a file declares its encoding: group 1 is the name, at its place in ``head``."""
    first_two = b"".join(head[:4096].splitlines(True)[:2]).replace(b"\r", b"\n")
    return (_PEP263_ENCODING_RE.search(first_two) or _XML_ENCODING_RE.search(first_two)
            or _META_CHARSET_RE.search(head[:2048]))


def declared_encoding(head: bytes) -> str | None:
    """The codec the text of a file names: a Python coding line, an XML declaration, an HTML ``charset``."""
    match = _declaration(head)
    if match is None:
        return None
    try:
        name = codecs.lookup(match.group(1).decode("ascii", errors="ignore")).name
        # The declaration was read as ASCII, so a file in UTF-16 or a transform is not what it names.
        return name if _ASCII.decode(name) == _ASCII.decode("ascii") else None
    except (LookupError, UnicodeError):
        return None


def code_page() -> str | None:
    """The Windows ANSI code page, as ``cp936``. ``None`` where the system has none: macOS, Linux, UTF-8."""
    name = locale.getencoding() if _FALLBACK == "mbcs" else _FALLBACK
    return name if re.fullmatch(r"cp\d+", name) and name != "cp65001" else None


class UnwritableText(ValueError):
    """A text that cannot take the place of the one in a file. The message goes on from the file's path and is for
    a model; :meth:`for_person` has the one for a person."""

    def __init__(self, reason: str, *, encoding: str = "", missing: str = "") -> None:
        super().__init__(reason)
        self.encoding = encoding  # The one in which the text would be read as another, or that has no code for ...
        self.missing = missing    # ... these characters of it.

    def for_person(self) -> str:
        if self.missing:
            return tr(f"The encoding {self.encoding} has no code for: {self.missing}.",
                      f"编码 {self.encoding} 中没有这些字符：{self.missing}。")
        if self.encoding:
            return tr(f"Stored in {self.encoding}, this text would be read as another one the next time.",
                      f"以 {self.encoding} 存储后，此文本下次会被读成另一段文本。")
        return tr("The encoding of this file is not known, so the change cannot be saved in it.",
                  "无法确定此文件的编码，因此不能把修改保存进去。")


class UndecodableText(UnwritableText):
    """No encoding is known for a file's bytes, so none for a text that is to take their place either."""

    def __init__(self, reason: str, *, mixed: bool = False) -> None:
        super().__init__(reason)
        self.mixed = mixed  # Lines in UTF-8 beside lines in the code page.


@dataclass(frozen=True)
class FileText:
    """The text of a file, and what writing it back in the same encoding takes."""

    data: bytes
    text: str                   # Without the byte order mark, line ends as they are.
    encoding: str = "utf-8"
    mark: bytes = b""
    declared: bool = False      # The file names the encoding in its text.
    also: tuple[str, ...] = ()  # Other encodings its bytes fit equally well.

    @property
    def in_code_page(self) -> bool:
        """The system's code page was assumed: the file does not say its encoding."""
        return self.encoding != "utf-8" and not self.mark and not self.declared

    @property
    def name(self) -> str:
        page = code_page() if self.encoding == _FALLBACK else None
        return _page_name(page) if page else self.encoding

    def encoded(self, text: str) -> str | bytes:
        """``text`` as the file is to hold it: bytes, or ``str`` for UTF-8 without a mark.

        :func:`file_text` reads exactly ``text`` from the bytes. ``UnwritableText`` when it would not, when the
        encoding lacks a character, or when the file is in one of several encodings that would store the new
        text differently.
        """
        if self.encoding == "utf-8" and not self.mark:
            return text
        declared = self._declared_anew(text)
        if declared:
            return text if _family(declared) == "utf-8" else FileText(b"", "", declared, declared=True).encoded(text)
        body = _bytes_of(text, self.encoding)
        if body is None:
            missing = [char for char in dict.fromkeys(text) if _bytes_of(char, self.encoding) is None][:5]
            chars = ", ".join(f"{char} (U+{ord(char):04X})" if char.isprintable() else f"U+{ord(char):04X}"
                              for char in missing)
            raise UnwritableText(
                f"is in {self.name}, in which {chars} cannot be encoded. Nothing was changed. "
                "Use characters this encoding has, or convert the file to UTF-8 first.",
                encoding=self.name, missing=chars)
        payload = self.mark + body
        if self.in_code_page and self.also and not _same_in(self.also, self.data, payload):
            raise UnwritableText(
                f"is not UTF-8 and states no encoding: its bytes fit {self.name}, the system's code page, and "
                f"{' and '.join(self.also)} too, which would store this change differently. Nothing was changed. "
                "Convert the file to UTF-8 first, or change it with a command that names its encoding.")
        if _read_as(payload) != ("\ufeff" if self.mark else "") + text:
            raise UnwritableText(
                f"is in {self.name}, in which the bytes of the new text would be read as another text the next time. "
                "Nothing was changed. Convert the file to UTF-8 first.", encoding=self.name)
        return payload

    def written_note(self, text: str) -> str:
        """What the result of writing ``text`` says about an encoding the file does not state."""
        declared = self._declared_anew(text)
        if declared:
            return f"; in {declared}, while the file was in {self.name}"
        if text.isascii():
            return ""
        if self.in_code_page:
            return f"; in {self.name}, the file's encoding"
        if self.also and any(not char.isascii() for char in set(text) - set(self.text)):
            return f"; in UTF-8, though what the file held is valid {' and '.join(self.also)} too"
        return ""

    def _declared_anew(self, text: str) -> str | None:
        """The encoding ``text`` goes into when that is not the file's: the one it declares, and UTF-8 when it lacks
        the declaration that alone stated the file's. A UTF-16 file stays in it until its declaration changes."""
        if self.encoding == "utf-8":
            return None
        if self.encoding.startswith("utf-"):
            before, declared = (declared_encoding(each[:4096].encode("utf-8", "replace")) for each in (self.text, text))
            declared = None if declared == before else declared
        else:  # Looked for where file_text will: a character can take more bytes in UTF-8.
            declared = (declared_encoding(text[:4096].encode(self.encoding, "replace"))
                        or ("utf-8" if self.declared else None))
        return declared if declared and _family(declared) != _family(self.encoding) else None


def _read_as(data: bytes) -> str | None:
    """The text :func:`file_text` reads from ``data``, a byte order mark as its first character."""
    try:
        file = file_text(data)
    except UndecodableText:
        return None
    return "\ufeff" + file.text if file.mark else file.text


def _page_name(page: str) -> str:
    return f"{page} ({_DOUBLE_BYTE[page]})" if page in _DOUBLE_BYTE else page


def _family(encoding: str) -> str:
    """The code page an encoding belongs to, whichever of its names is given."""
    name = codecs.lookup(encoding == _FALLBACK and code_page() or encoding).name
    return {"gb2312": "gbk", "gb18030": "gbk", "big5": "cp950", "euc_kr": "cp949", "shift_jis": "cp932",
            "utf-8-sig": "utf-8"}.get(name, name)


def _bytes_of(text: str, encoding: str) -> bytes | None:
    """``text`` in ``encoding``, or ``None`` when that lacks a character. Some codecs
    store another character instead: Shift-JIS a backslash for the yen sign."""
    try:
        data = text.encode(encoding)
        return data if data.decode(encoding) == text else None
    except UnicodeError:
        return None


def _same_in(encodings: tuple[str, ...], before: bytes, after: bytes) -> bool:
    """Whether the change from ``before`` to ``after`` is the same text in each of ``encodings``:
    ASCII for ASCII, and not in the middle of a character, whose second byte can be ASCII."""
    start = len(os.path.commonprefix([before, after]))
    old, new = before[start:], after[start:]
    end = len(os.path.commonprefix([old[::-1], new[::-1]]))
    if not (old[:len(old) - end].isascii() and new[:len(new) - end].isascii()):
        return False
    return all(_strict(before[:start], encoding) is not None and _strict(after, encoding) is not None
               for encoding in encodings)


def _strict(data: bytes, encoding: str) -> str | None:
    """``data`` as text of ``encoding`` that gives the same bytes back, or ``None``."""
    try:
        text = data.decode(encoding)
        return text if text.encode(encoding) == data else None
    except (UnicodeError, LookupError):
        return None


def file_text(data: bytes) -> FileText:
    """The text of a file that is to be written back, decoded without loss.

    A byte order mark decides, then UTF-8, then the encoding the text
    declares, then the system's code page. ``UndecodableText`` when none of
    them decodes every byte.
    """
    for mark, encoding in BYTE_ORDER_MARKS:
        if data.startswith(mark):
            try:
                return FileText(data, data[len(mark):].decode(encoding), encoding, mark)
            except UnicodeDecodeError as exc:
                raise UndecodableText(f"has a {encoding} BOM but contains invalid {encoding} byte sequences "
                                      f"({exc}); refusing to overwrite with corrupted text.") from None
    page = code_page()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        invalid = exc
    else:
        # Only text whose every character takes two bytes can be a double-byte page's text as well.
        both = (page in _DOUBLE_BYTE and not text.isascii() and max(text) < "\u0800"
                and _strict(data, _FALLBACK) is not None)
        return FileText(data, text, also=(_page_name(page),) if page and both else ())
    declared = declared_encoding(data)
    if declared:
        # A page labelled gb2312 holds GBK, as browsers read it, and GB18030 is what GBK became.
        for encoding in {"gb2312": ("gbk", "gb18030"), "gbk": ("gbk", "gb18030")}.get(declared, (declared,)):
            text = _strict(data, encoding)
            if text is not None:
                return FileText(data, text, encoding, declared=True)
        raise UndecodableText(f"could not be decoded using its declared encoding {declared!r}.")
    if page and b"\0" not in data:
        others = _east_asian(data, page)
        if "gb18030" in others and reads_simplified_chinese():
            text = _strict(data, "gb18030")
            if text is not None and _is_simplified_chinese(data):
                return FileText(data, text, "gb18030")
        in_utf8, in_code_page = _lines(data)
        if None not in in_utf8:  # UTF-8 throughout, with a character cut off somewhere.
            page = None
        elif not others and _has_utf8_lines(in_utf8, in_code_page) and "\ufffd" not in "".join(
                other for utf8, other in zip(in_utf8, in_code_page) if utf8 is None):
            raise UndecodableText(
                f"holds lines in UTF-8 beside lines in {_page_name(page)}, the system's code page, so no "
                "single encoding can be kept. Convert it to UTF-8 first.", mixed=True)
        for encoding in (_FALLBACK, "gb18030") if page == "cp936" else (_FALLBACK,) if page else ():
            text = _strict(data, encoding)
            if text is not None and not _NO_TEXT_RE.search(text):
                return FileText(data, text, encoding, also=others)
    raise UndecodableText(f"is not valid UTF-8 ({invalid}) and declares no text encoding; refusing to edit to "
                          "avoid corrupting non-UTF-8 characters.")


@lru_cache(maxsize=1)
def reads_simplified_chinese() -> bool:
    """Whether simplified Chinese is among the languages the user has set up in Windows."""
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\International\User Profile") as key:
            languages = winreg.QueryValueEx(key, "Languages")[0]
    except OSError:
        return False
    return any(re.match(r"zh-(hans|cn|sg)\b", str(language), re.IGNORECASE) for language in languages)


def _is_simplified_chinese(data: bytes) -> bool:
    """Whether the GB18030 text ``data`` is Chinese beyond doubt for a reader of Chinese.

    Nearly all of its characters outside ASCII are punctuation or among the
    3,755 most common of GB 2312, whose two bytes are both above A0. Accented
    letters of a Western text stand beside ASCII letters and do not form them.
    A character of four bytes says nothing either way.
    """
    pairs = [pair for pair in _GB18030_RE.findall(data) if pair]
    common = sum(0xB0 <= first <= 0xD7 and second >= 0xA1 for first, second in pairs)
    marks = sum(first in (0xA1, 0xA3) and second >= 0xA1 for first, second in pairs)
    return common >= 4 and common + marks >= 0.9 * len(pairs)


def _east_asian(data: bytes, page: str) -> tuple[str, ...]:
    """The double-byte encodings that ``data`` fits, which ``page`` decodes as well.

    The pages of Chinese and Korean use the same bytes, so beside one of them only Shift-JIS says anything.
    """
    encodings = ("gb18030", "cp950", "cp949", "cp932") if page not in _DOUBLE_BYTE else ("cp932",)
    fitting = {encoding: _strict(data, encoding) for encoding in encodings if encoding != page}
    return tuple(encoding for encoding, text in fitting.items()
                 if text is not None and not _SINGLE_BYTES_RE.search(text))


def shown_text(data: bytes) -> tuple[str, str]:
    """The text of a file that :func:`holds_text`, to look at, and the name of its encoding,
    :data:`UNKNOWN` where a change could not be stored in it."""
    try:
        file = file_text(data)
    except UndecodableText:
        return decoded(data), UNKNOWN
    return file.text, file.name


def fitting(data: bytes) -> dict[str, str]:
    """The encodings a file may be read in when its own is :data:`UNKNOWN`, each with the text it gives. Every
    byte is text in them, so which one is right only a reader can tell. A byte order mark leaves no choice."""
    if any(data.startswith(mark) for mark, _ in BYTE_ORDER_MARKS):
        return {}
    texts = {encoding: _strict(data, encoding) for encoding in (*_east_asian(data, ""), "cp1252", "cp1251")}
    return {encoding: text for encoding, text in texts.items() if text is not None}


def text_of(data: bytes) -> str:
    """The text of a file whose bytes are ``data``, with ``\n`` line ends."""
    return with_lf(shown_text(data)[0])


def with_lf(text: str) -> str:
    """``text`` with ``\n`` line ends."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def with_line_ends(text: str, before: str) -> str:
    """``text`` with the line ends of ``before``, the text it takes the place of.

    Without a CR in ``before`` the text stays as it is, and one kind of line
    end holds for all of it. Of several kinds the lines before the first and
    after the last difference keep theirs; between them a line keeps the one
    that the same line had, and a new line gets that of the line at its place.
    """
    if "\r" not in before:
        return text
    parts = _LINE_END_RE.split(before)
    old, ends = parts[::2], parts[1::2]
    new = with_lf(text).split("\n")
    if len(set(ends)) == 1:
        return ends[0].join(new)
    most = min(len(old), len(new))
    first = next((at for at in range(most) if old[at] != new[at]), most)
    last = next((at for at in range(most - first) if old[-1 - at] != new[-1 - at]), most - first)
    kept: defaultdict[str, deque[str]] = defaultdict(deque)
    for line, end in zip(old[first:len(old) - last], ends[first:]):
        kept[line].append(end)
    chosen = ends[:first]
    for at, line in enumerate(new[first:len(new) - last], first):
        chosen.append(kept[line].popleft() if kept[line] else ends[min(at, len(ends) - 1)])
    chosen += ends[len(old) - last:]
    return "".join(line + end for line, end in zip(new, [*chosen[:len(new) - 1], ""]))


def as_the_file(text: str, data: bytes) -> bytes:
    """``text``, which a person wrote in place of that of a file that holds ``data``, in the encoding, with the
    byte order mark and with the line ends of the file. ``UnwritableText`` as from ``encoded``, and when the
    encoding of the file is not known."""
    # The person read the text in this encoding, so of those the bytes fit it is the right one.
    before = replace(file_text(data), also=())
    payload = before.encoded(with_line_ends(text.removeprefix("\ufeff") if before.mark else text, before.text))
    return payload if isinstance(payload, bytes) else payload.encode("utf-8")


def as_utf8(text: str, data: bytes) -> str:
    """``text``, which a person wrote in place of that of a file that holds ``data``, for storing in UTF-8: with
    the line ends of the file, and ``utf-8`` for the encoding it declares."""
    head = text[:4096].encode("ascii", "replace")  # One byte for each character.
    declaration = _declaration(head)
    if declaration and declared_encoding(head) != "utf-8":
        text = f"{text[:declaration.start(1)]}utf-8{text[declaration.end(1):]}"
    try:
        before = file_text(data).text
    except UndecodableText:
        # A line end is the same byte in every encoding a file without a mark can have.
        encoding = next((encoding for mark, encoding in BYTE_ORDER_MARKS if data.startswith(mark)), "latin-1")
        before = data.decode(encoding, "replace")
    return with_line_ends(text, before)


def rewritten(path: str | os.PathLike, data: bytes, content: str) -> tuple[str | bytes, str]:
    """``content`` as the whole new text of the file at ``path``, which holds ``data``, and
    what the result says of its encoding and line ends.

    The file keeps its line ends, and its byte order mark or code page as with
    ``encoded``. UTF-8 takes the place of a code page that the file does not
    state when its bytes fit another one too, and a script for
    :func:`for_powershell` is in UTF-8. ``UnwritableText`` as from ``encoded``.
    """
    try:
        before = file_text(data)
    except UndecodableText:
        return content, "" if content.isascii() else "; in UTF-8, as the encoding the file had is not known"
    given, content = content, with_line_ends(content, before.text)
    kinds = set(_LINE_END_RE.findall(before.text)) if content != given else set()
    ends = f"; with the file's {' and '.join(_LINE_ENDS[end] for end in _LINE_ENDS if end in kinds)} line ends" if kinds else ""
    if sys.platform == "win32" and os.fspath(path).lower().endswith(_POWERSHELL_SUFFIXES):
        return content, ends
    if not before.mark and (before.encoding == "utf-8" or content.startswith("\ufeff")):
        return content, ends
    if before.encoding == "utf-8" and content.startswith("#!"):
        return content, ends  # The system reads that line only at the very start of a file.
    content = content.removeprefix("\ufeff")
    if before.in_code_page and before.also and not declared_encoding(content[:4096].encode("utf-8", "replace")):
        note = "" if content.isascii() else f"; in UTF-8, while the file was in {before.name}"
        return content, note + ends
    note = (f"; in {before.name} with the file's byte order mark" if before.mark and not before._declared_anew(content)
            else before.written_note(content))
    return before.encoded(content), note + ends


def decoded(data: bytes) -> str:
    """The text in ``data``, the output of a program or what :func:`file_text` cannot tell, with ``\n`` line ends.

    A byte order mark decides; otherwise the text is UTF-8, or in the Windows
    ANSI code page when it is not valid UTF-8.
    """
    for mark, encoding in BYTE_ORDER_MARKS:
        if data.startswith(mark):
            data = data[len(mark):]
            break
    else:
        encoding = "utf-8"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        if encoding == "utf-8":
            text = _not_all_utf8(data)
        else:
            text = data.decode(encoding, errors="replace")
    return with_lf(text)


def decoded_or_none(data: bytes) -> str | None:
    """:func:`text_of`, or ``None`` when ``data`` holds no text."""
    text, encoding = shown_text(data)
    return None if "\0" in text or encoding == UNKNOWN and _FALLBACK == "utf-8" else with_lf(text)


def _not_all_utf8(data: bytes) -> str:
    """Text in the ANSI code page, which may also hold lines in UTF-8.

    One ``git diff`` shows files of both kinds, and ``Add-Content`` of
    PowerShell 5.1 appends in the code page to a UTF-8 file. A valid UTF-8
    line does not prove that by itself: the two bytes of one Chinese character
    in code page 936 can form one UTF-8 character. A line that has fewer
    characters in UTF-8 than in the code page proves it. Without such a line
    all of the text is in the code page.
    """
    in_utf8, in_code_page = _lines(data)
    if None not in in_utf8 or _has_utf8_lines(in_utf8, in_code_page):
        return "\n".join(other if utf8 is None else utf8 for utf8, other in zip(in_utf8, in_code_page))
    return "\n".join(in_code_page)


def _lines(data: bytes) -> tuple[list[str | None], list[str]]:
    """Each line of ``data`` in UTF-8, where it is valid or :func:`_damaged_utf8`, and in the code page."""
    lines = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    return ([text if (text := _utf8_or_none(line)) is not None else _damaged_utf8(line) for line in lines],
            [line.decode(_FALLBACK, errors="replace") for line in lines])


def _damaged_utf8(line: bytes) -> str | None:
    """``line`` when it is UTF-8 with a character cut off, as in a file half written, or ``None``.

    By chance text of a code page has few characters that are valid UTF-8, and
    hardly one of three bytes, so many of them for each invalid one tell.
    """
    text = line.decode("utf-8", errors="replace")
    invalid = text.count("\ufffd")
    beyond = [char for char in text if char > "\x7f" and char != "\ufffd"]
    return text if sum(4 if char > "\u07ff" else 1 for char in beyond) > 4 * invalid else None


def _has_utf8_lines(in_utf8: list[str | None], in_code_page: list[str]) -> bool:
    return any(utf8 is not None and len(utf8) < len(other) for utf8, other in zip(in_utf8, in_code_page))


def _utf8_or_none(line: bytes) -> str | None:
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return None


def text_sha256(text: str) -> str:
    """By what a text that a person agreed to is known: a pin and the review of a folder hold it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_text(path: str | os.PathLike) -> str:
    """The text of the file at ``path``, as :func:`text_of` gives it.

    ``OSError`` when it cannot be read, ``UnicodeError`` when it holds no text.
    """
    text = text_of(Path(filesystem_path(path)).read_bytes())
    if "\0" in text:
        raise UnicodeError("the file holds no text, or states no encoding that can be read")
    return text


#: Files Windows PowerShell 5.1 reads in the ANSI code page unless they start with a byte order mark.
_POWERSHELL_SUFFIXES = (".ps1", ".psm1", ".psd1")


def for_powershell(path: str | os.PathLike, text: str) -> str:
    """``text`` as a UTF-8 file at ``path`` has to hold it for Windows PowerShell 5.1 to read it.

    On Windows a PowerShell script with characters outside ASCII gets a byte
    order mark. A script that already holds such characters in UTF-8 without
    a mark stays without one, and so does one without a mark whose text has a
    ``#!`` line, which other systems find only at the very start of a file.
    """
    if (sys.platform != "win32" or text.isascii() or text.startswith("\ufeff")
            or not os.fspath(path).lower().endswith(_POWERSHELL_SUFFIXES)):
        return text
    try:
        before = Path(filesystem_path(path)).read_bytes()
    except OSError:
        before = b""
    if before.startswith(codecs.BOM_UTF8):
        return "\ufeff" + text
    unmarked = text.startswith("#!") or not before.isascii() and _utf8_or_none(before) is not None
    return text if unmarked else "\ufeff" + text


#: Unreadable files already logged, so one that is read every turn is named once.
_reported: set[tuple[str, str]] = set()


def text_or_none(path: str | os.PathLike, *, read: Callable[[str | os.PathLike], str] = read_text) -> str | None:
    """:func:`read_text` (or ``read``) for one file among several: ``None`` for a file to leave out.

    The log names a file that is there but cannot be read, once.
    """
    try:
        return read(path)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        problem = (os.fspath(path), str(exc))
        if problem not in _reported:
            _reported.add(problem)
            _log.warning("%s is left out: %s", *problem)
        return None
