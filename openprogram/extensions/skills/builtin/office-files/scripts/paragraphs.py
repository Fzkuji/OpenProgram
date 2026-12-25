"""The text of one paragraph of Word, PowerPoint or a cell: read with its formats, and changed without losing them.

A paragraph is a row of runs, each with a format, among links, fields,
notes, pictures and equations. ``marked`` gives its text with a numbered mark
around every part that has another format (``Sales grew by <1>12 %</1>.``)
and an empty mark for every object (``See Table <2/>.``); ``write_marked``
puts a text with the same marks in its place. ``write`` takes a plain text:
what stays the same keeps its format, and what is new takes the format of
what it replaces.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import difflib
import re

from markup import Element, new
from ooxml import esc

#: Stands for an object in a plain text.
OBJECT = "\ufffc"
_MARK = re.compile(r"<(/?)(\d+)(/?)>")
_WORD = re.compile(r"[ \t]+|\n|\ufffc|[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]|[^\W_]+|.", re.DOTALL)
#: What holds runs and gives them something in common, such as a link.
_HOLDERS = frozenset({"hyperlink", "sdt", "smartTag", "customXml", "ins", "moveTo", "dir", "bdo"})
_TRACKED = frozenset({"ins", "moveTo"})
_REMOVED = frozenset({"del", "moveFrom"})
#: The format of the paragraph and what else is no part of its text.
_FRAME = frozenset({"pPr", "rPh", "phoneticPr", "endParaRPr"})
_STARTS = frozenset({"bookmarkStart", "commentRangeStart", "permStart", "moveFromRangeStart", "moveToRangeStart",
                     "customXmlInsRangeStart", "customXmlDelRangeStart", "customXmlMoveFromRangeStart", "customXmlMoveToRangeStart"})
_ENDS = frozenset(name.replace("Start", "End") for name in _STARTS)
_CELL_TEXTS = frozenset({"si", "is", "text"})
_NOTHING = frozenset({"proofErr", "lastRenderedPageBreak", "softHyphen"})
#: What Word notes in a run's format on its own, without a difference to be seen.
_UNSEEN = re.compile(r"""<(?:\w+:)?(?:lang|noProof)\b[^<>]*/>|\s(?:\w+:)?(?:hint|lang|altLang|dirty|err|noProof|smtClean|rsid\w*)="[^"]*\"""")


@dataclass
class _Field:
    """A field with a text, such as a link to a page: its codes stand before and after."""

    before: list[Element]
    after: list[Element] = field(default_factory=list)


@dataclass(eq=False)
class _Piece:
    #: ``text``, ``object``, or ``start`` / ``end`` for what marks a place and has no text.
    kind: str
    text: str = ""
    run: Element | None = None
    #: What stands in the XML for an object or a place.
    nodes: list[Element] = field(default_factory=list)
    path: tuple = ()

    @property
    def format(self) -> str:
        look = self.run.child("rPr") if self.run is not None else None
        return _UNSEEN.sub("", look.xml()).replace(" />", "/>") if look is not None else ""


def _held(run: Element, node: Element) -> Element:
    """A run with only that node."""
    look = run.child("rPr")
    return Element(run.name, run.given, [look.copy(), node] if look is not None else [node])


def _pieces(holder: Element, path: tuple, accept: bool) -> list[_Piece]:
    out: list[_Piece] = []
    for node in holder.children():
        name = node.local
        if name in _FRAME:
            continue
        if name == "r":
            out += _of_run(node, path)
        elif name == "br":  # PowerPoint has line breaks beside its runs
            out.append(_Piece("text", "\n", node, path=path))
        elif name == "t":  # a cell's text without a format
            out.append(_Piece("text", node.text(), path=path))
        elif name in _HOLDERS or name == "fldSimple" and "HYPERLINK" in node.get("instr"):
            if accept and name in _TRACKED:
                out += _pieces(node, path, accept)
            elif name == "sdt":
                if (content := node.child("sdtContent")) is not None:
                    out += _pieces(content, (*path, node), accept)
            else:
                out += _pieces(node, (*path, node), accept)
        elif name in _REMOVED:
            if not accept:
                out.append(_Piece("start", nodes=[node], path=path))
        elif name in _STARTS or name in _ENDS:
            out.append(_Piece("start" if name in _STARTS else "end", nodes=[node], path=path))
        elif name not in _NOTHING:
            out.append(_Piece("object", nodes=[node], path=path))
    return out


def _of_run(run: Element, path: tuple) -> list[_Piece]:
    out = []
    for node in run.children():
        name = node.local
        if name == "rPr" or name in _NOTHING:
            continue
        if name == "t":
            out.append(_Piece("text", node.text(), run, path=path))
        elif name == "tab":
            out.append(_Piece("text", "\t", run, path=path))
        elif name in ("br", "cr") and node.get("type") not in ("page", "column"):
            out.append(_Piece("text", "\n", run, path=path))
        elif name == "noBreakHyphen":
            out.append(_Piece("text", "\u2011", run, path=path))
        else:
            out.append(_Piece("object", run=run, nodes=[_held(run, node)], path=path))
    return out


def _code(piece: _Piece) -> tuple[str, str]:
    """``(type of the field character, instruction)`` of a piece that belongs to a field."""
    if piece.kind != "object" or piece.run is None or len(piece.nodes) != 1:
        return "", ""
    node = piece.nodes[0].children()[-1]
    return (node.get("fldCharType"), "") if node.local == "fldChar" else ("", node.text()) if node.local == "instrText" else ("", "")


def _fields(pieces: list[_Piece], paragraph: Element) -> list[_Piece]:
    """A field that is calculated becomes one object; a link keeps its text; one that goes on in other paragraphs keeps its codes."""
    out: list[_Piece] = []
    at = 0
    while at < len(pieces):
        how, said = _code(pieces[at])
        if how != "begin":
            if how in ("separate", "end") or said:
                pieces[at].kind = "end" if how == "end" else "start"
            out.append(pieces[at])
            at += 1
            continue
        depth, end, middle, instruction = 0, None, None, ""
        for index in range(at, len(pieces)):
            how, said = _code(pieces[index])
            depth += 1 if how == "begin" else -1 if how == "end" else 0
            if how == "separate" and depth == 1 and middle is None:
                middle = index
            if depth == 1 and middle is None:
                instruction += said
            if depth == 0:
                end = index
                break
        if end is None:
            pieces[at].kind = "start"
            out.append(pieces[at])
            at += 1
        elif middle is not None and instruction.strip().upper().startswith("HYPERLINK") and end > middle + 1:
            link = _Field([node for piece in pieces[at:middle + 1] for node in piece.nodes], pieces[end].nodes)
            depth = len(pieces[at].path)
            for piece in _fields(pieces[middle + 1:end], paragraph):
                piece.path = (*piece.path[:depth], link, *piece.path[depth:])
                out.append(piece)
            at = end + 1
        else:
            nodes: list[Element] = []
            for piece in pieces[at:end + 1]:
                nodes += piece.nodes or _runs(piece.run, piece.text, paragraph)
            out.append(_Piece("object", nodes=nodes, path=pieces[at].path))
            at = end + 1
    return out


# ---- writing ----------------------------------------------------------------


def _kind(paragraph: Element) -> str:
    """``cell`` for a text of a workbook, ``drawing`` for PowerPoint, charts and diagrams, ``word`` for Word."""
    return "cell" if paragraph.local in _CELL_TEXTS else "drawing" if paragraph.prefix == "a:" else "word"


def _runs(run: Element | None, text: str, paragraph: Element) -> list[Element]:
    """The runs that hold ``text`` in the format of ``run``."""
    prefix, kind = paragraph.prefix, _kind(paragraph)
    look = run.child("rPr") if run is not None else None
    given = run.given if run is not None and run.local == "r" else ""

    def made(held: list[Element]) -> Element:
        return Element(prefix + "r", given, [look.copy(), *held] if look is not None else [*held])

    def said(piece: str) -> Element:
        space = ' xml:space="preserve"' if kind != "drawing" and (piece != piece.strip() or "  " in piece) else ""
        return Element(prefix + "t", space, [esc(piece).replace("&quot;", '"')])

    if kind == "cell":
        return [made([said(text)])] if text else []
    if kind == "drawing":
        out = []
        for number, line in enumerate(text.split("\n")):
            if number:
                out.append(Element(prefix + "br", "", [look.copy()] if look is not None else []))
            if line:
                out.append(made([said(line)]))
        return out
    names = {"\n": "br", "\t": "tab", "\u2011": "noBreakHyphen"}
    held = [Element(prefix + names[piece]) if piece in names else said(piece) for piece in re.split(r"([\n\t\u2011])", text) if piece]
    return [made(held)] if held else []


def _nested(items: list[_Piece], depth: int, paragraph: Element) -> list[Element]:
    """The elements of the items; neighbours in the same link, field or control share it."""
    out: list[Element] = []
    at = 0
    while at < len(items):
        holder = items[at].path[depth] if len(items[at].path) > depth else None
        end = at + 1
        if holder is None:
            piece = items[at]
            if piece.kind == "text":
                while end < len(items) and items[end].kind == "text" and len(items[end].path) <= depth and items[end].run is piece.run:
                    end += 1
                out += _runs(piece.run, "".join(item.text for item in items[at:end]), paragraph)
            else:
                out += piece.nodes
        else:
            while end < len(items) and len(items[end].path) > depth and items[end].path[depth] is holder:
                end += 1
            inside = _nested(items[at:end], depth + 1, paragraph)
            if isinstance(holder, _Field):
                out += [*holder.before, *inside, *holder.after]
            elif (content := holder.child("sdtContent")) is not None:
                kept = [Element(node.name, node.given, inside) if node is content else node for node in holder.children()]
                out.append(Element(holder.name, holder.given, kept))
            else:
                kept = [node for node in holder.children() if node.local.endswith("Pr")]
                out.append(Element(holder.name, holder.given, [*kept, *inside]))
        at = end
    return out


def _put(paragraph: Element, items: list[_Piece]) -> None:
    frame = [node for node in paragraph.children() if node.local in _FRAME]
    first = [node for node in frame if node.local == "pPr"]
    last = [node for node in frame if node.local != "pPr"]
    if _kind(paragraph) == "cell" and all(item.kind == "text" and item.run is None for item in items):
        held = _runs(None, "".join(item.text for item in items), paragraph)
        paragraph.held = [*(held[0].children() if held else [Element(paragraph.prefix + "t")]), *last]
        return
    paragraph.held = [*first, *_nested(items, 0, paragraph), *last]


# ---- plain text ---------------------------------------------------------------


def _all(paragraph: Element, accept: bool) -> list[_Piece]:
    return _fields(_pieces(paragraph, (), accept), paragraph)


def text(paragraph: Element) -> str:
    """What the paragraph says; an object in it is U+FFFC. Tracked changes read as if accepted."""
    return "".join(piece.text if piece.kind == "text" else OBJECT for piece in _all(paragraph, True) if piece.kind in ("text", "object"))


def look_of(paragraph: Element) -> list[tuple[str, str]]:
    """The paragraph's parts with the XML of their formats, a text that is only split into several runs as one part."""
    out: list[tuple[str, str]] = []
    for piece in _all(paragraph, True):
        if piece.kind not in ("text", "object"):
            continue
        held = "".join(node.xml() for node in piece.nodes) if piece.kind == "object" else "".join(f"<{holder.name}{holder.given}>" for holder in piece.path if isinstance(holder, Element))
        look = held + piece.format
        said = piece.text if piece.kind == "text" else OBJECT
        if out and out[-1][1] == look and piece.kind == "text":
            out[-1] = (out[-1][0] + said, look)
        else:
            out.append((said, look))
    return out


def _format_for(old: list[tuple[str, _Piece]], first: int, last: int) -> _Piece | None:
    """The piece whose format a new text takes that replaces the characters from ``first`` to ``last``, or stands before ``first``."""
    if not old:
        return None
    if last > first:
        weights: dict[tuple, tuple[int, _Piece]] = {}
        for char, piece in old[first:last]:
            weight, held = weights.get((piece.path, piece.format), (0, piece))
            weights[piece.path, piece.format] = weight + (not char.isspace()), held
        return max(weights.values(), key=lambda held: held[0])[1]
    before = old[first - 1][1] if first else None
    behind = old[first][1] if first < len(old) else None
    if before is None:
        return behind
    if before.path and (behind is None or behind.path != before.path):
        # A text that follows a link is no part of it.
        return next((piece for piece in (behind, *(held for _char, held in old)) if piece is not None and not piece.path), before)
    return before


def _usual(paragraph: Element) -> Element | None:
    """A run with the format of a text in a paragraph that has none."""
    run = next((node for node in paragraph.children() if node.local == "r"), None)
    look = paragraph.child("pPr", "rPr") or paragraph.child("endParaRPr")
    if run is not None or look is None:
        return run
    held = [node for node in look.copy().children() if node.local not in ("ins", "del", "moveFrom", "moveTo", "rPrChange")]
    return Element(paragraph.prefix + "r", "", [Element(paragraph.prefix + "rPr", look.given, held)])


def write(paragraph: Element, wanted: str) -> None:
    """Gives the paragraph another text. Objects, links and places in it stay where they are."""
    pieces = _all(paragraph, False)
    old = [(char, piece) for piece in pieces if piece.kind == "text" for char in piece.text]
    #: Everything without a text, with the number of characters before it.
    fixed: list[tuple[int, _Piece]] = []
    count = 0
    for piece in pieces:
        if piece.kind == "text":
            count += len(piece.text)
        else:
            fixed.append((count, piece))
    wanted = wanted.replace(OBJECT, "").replace("\r\n", "\n")
    before = "".join(char for char, _piece in old)
    left, right = _WORD.findall(before), _WORD.findall(wanted)
    starts, at = [], 0
    for word in left:
        starts.append(at)
        at += len(word)
    starts.append(at)
    source: list[_Piece | None] = []
    #: For each place between two old characters, the place between the new ones.
    moved = [0] * (len(old) + 1)
    for how, i1, i2, j1, j2 in difflib.SequenceMatcher(None, left, right, autojunk=False).get_opcodes():
        first, last = starts[i1], starts[i2]
        size = sum(len(word) for word in right[j1:j2])
        for index in range(first, last + 1):
            moved[index] = len(source) + (index - first if how == "equal" else size if index == last else 0)
        if how == "equal":
            source += [piece for _char, piece in old[first:last]]
        elif size:
            source += [_format_for(old, first, last)] * size
    items: list[_Piece] = []
    waiting = [(moved[place], piece) for place, piece in fixed]
    plain = _Piece("text", run=_usual(paragraph))
    for index, char in enumerate(wanted):
        while waiting and waiting[0][0] <= index:
            items.append(waiting.pop(0)[1])
        piece = source[index] or plain
        if items and items[-1].kind == "text" and items[-1].run is piece.run and items[-1].path == piece.path:
            items[-1].text += char
        else:
            items.append(_Piece("text", char, piece.run, path=piece.path))
    _put(paragraph, items + [piece for _place, piece in waiting])


def look(paragraph: Element, paint: Callable[[Element], None], only: str | None = None) -> bool:
    """Gives the text another format: ``paint`` changes the ``rPr`` of a run. ``only`` names the words that are meant, wherever
    the paragraph has them; False when it has none."""
    pieces = _all(paragraph, False)
    said = "".join(piece.text for piece in pieces if piece.kind == "text")
    spans = [(0, len(said))] if only is None else [match.span() for match in re.finditer(re.escape(only), said)] if only else []
    painted: dict[int, Element] = {}

    def other(run: Element | None) -> Element:
        if id(run) not in painted:
            old = run.child("rPr") if run is not None else None
            own = old.copy() if old is not None else Element(paragraph.prefix + "rPr")
            paint(own)
            painted[id(run)] = Element(paragraph.prefix + "r", run.given if run is not None and run.local == "r" else "", [own])
        return painted[id(run)]

    items: list[_Piece] = []
    at = 0
    for piece in pieces:
        if piece.kind != "text":
            items.append(piece)
            continue
        cuts = sorted({at, at + len(piece.text), *(min(max(edge, at), at + len(piece.text)) for span in spans for edge in span)})
        for first, last in zip(cuts, cuts[1:]):
            inside = any(start <= first and last <= end for start, end in spans)
            items.append(_Piece("text", piece.text[first - at:last - at], other(piece.run) if inside else piece.run, path=piece.path))
        at += len(piece.text)
    if spans and said:
        _put(paragraph, items)
    return bool(spans)


# ---- text with marks -------------------------------------------------------------


@dataclass
class Marked:
    """A paragraph's text for a translator. ``around`` is what stands before and after it and is not shown."""

    text: str
    #: By number: the piece with the format, the link, or the object.
    marks: dict[int, tuple[str, object]]
    base: _Piece | None
    before: list[_Piece]
    after: list[_Piece]
    #: By number, the format most of the text in a link has.
    inner: dict[int, _Piece]


def _escaped(said: str) -> str:
    return re.sub(r"<(?=/?\d+/?>)", "&lt;", said)


def marked(paragraph: Element) -> Marked | None:
    """The text with its marks, or None when the paragraph has none."""
    pieces = _all(paragraph, True)
    starts = [piece for piece in pieces if piece.kind == "start"]
    ends = [piece for piece in pieces if piece.kind == "end"]
    for piece in starts + ends:
        piece.path = ()
    shown = [piece for piece in pieces if piece.kind in ("text", "object")]
    if not any(piece.text.strip() for piece in shown):
        return None
    # A field at an end belongs to the sentence: "page 3" is "第 3 页" in another language. A picture or a note stays outside.
    solid = [index for index, piece in enumerate(shown) if piece.text.strip()
             or any(node.local in ("fldChar", "fldSimple", "fld") for held in piece.nodes for node in held.walk())]
    before, middle, after = shown[:solid[0]], shown[solid[0]:solid[-1] + 1], shown[solid[-1] + 1:]
    head, tail = middle[0], middle[-1]
    if blank := head.text[:len(head.text) - len(head.text.lstrip())]:
        before.append(_Piece("text", blank, head.run, path=head.path))
        head.text = head.text[len(blank):]
    if blank := tail.text[len(tail.text.rstrip()):]:
        after.insert(0, _Piece("text", blank, tail.run, path=tail.path))
        tail.text = tail.text[:-len(blank)]
    marks: dict[int, tuple[str, object]] = {}
    inner: dict[int, _Piece] = {}

    def said(items: list[_Piece], depth: int) -> tuple[str, _Piece | None]:
        weights: dict[str, tuple[int, _Piece]] = {}
        for piece in items:
            if piece.kind == "text" and len(piece.path) <= depth:
                weight, first = weights.get(piece.format, (0, piece))
                weights[piece.format] = weight + len(piece.text.strip()), first
        base = max(weights.values(), key=lambda held: held[0])[1] if weights else None
        out, at = "", 0
        while at < len(items):
            piece, end = items[at], at + 1
            if len(piece.path) > depth:
                holder = piece.path[depth]
                while end < len(items) and len(items[end].path) > depth and items[end].path[depth] is holder:
                    end += 1
                number = len(marks) + 1
                marks[number] = "holder", holder
                inside, most = said(items[at:end], depth + 1)
                if most is not None:
                    inner[number] = most
                out += f"<{number}>{inside}</{number}>"
            elif piece.kind == "object":
                while end < len(items) and items[end].kind == "object" and len(items[end].path) <= depth:
                    end += 1
                number = len(marks) + 1
                marks[number] = "object", items[at:end]
                out += f"<{number}/>"
            else:
                while end < len(items) and items[end].kind == "text" and len(items[end].path) <= depth and (
                        items[end].format == piece.format or not items[end].text.strip()):
                    end += 1
                words = "".join(item.text for item in items[at:end])
                if piece.format == (base.format if base is not None else "") or not words.strip():
                    out += _escaped(words)
                else:
                    number = len(marks) + 1
                    marks[number] = "format", piece
                    core = words.strip()
                    lead = words[:len(words) - len(words.lstrip())]
                    out += f"{lead}<{number}>{_escaped(core)}</{number}>{words[len(lead) + len(core):]}"
            at = end
        return out, base

    whole, base = said(middle, 0)
    return Marked(whole, marks, base, starts + before, after + ends, inner)


def fault(source: str, wanted: str) -> str:
    """Why ``wanted`` cannot take the place of ``source``, whose marks it must have, or ""."""
    needed = sorted((number, bool(alone)) for _end, number, alone in _MARK.findall(source) if not _end)
    open_: list[str] = []
    found = []
    for end, number, alone in _MARK.findall(wanted):
        if end:
            if not open_ or open_.pop() != number:
                return f"the mark </{number}> closes nothing"
        else:
            found.append((number, bool(alone)))
            if not alone:
                open_.append(number)
    if open_:
        return f"the mark <{open_[-1]}> is not closed"
    if sorted(found) != needed:
        return "each mark of the text must occur exactly once"
    return "" if _MARK.sub("", wanted).strip() else "the text is empty"


def write_marked(paragraph: Element, held: Marked, wanted: str) -> None:
    """Puts a text with the marks of ``held`` (``marked`` of this paragraph) in its place. Without marks it has one format."""
    items: list[_Piece] = []
    #: The open marks: the holders among them and the format in force.
    open_: list[tuple[str, tuple, _Piece | None]] = []
    path: tuple = ()
    look = held.base
    fallback = next((piece for number, (kind, piece) in held.marks.items() if kind == "format"), None) or next(iter(held.inner.values()), None)

    def add(words: str) -> None:
        if words:
            source = look or fallback
            items.append(_Piece("text", words.replace("&lt;", "<") if re.search(r"&lt;/?\d+/?>", words) else words,
                                source.run if isinstance(source, _Piece) else None, path=path))

    at = 0
    for match in _MARK.finditer(wanted):
        add(wanted[at:match.start()])
        at = match.end()
        kind, meant = held.marks.get(int(match[2]), ("", None))
        if match[1]:
            if open_:
                _number, path, look = open_.pop()
        elif match[3]:
            if kind == "object":
                for piece in meant:
                    items.append(_Piece("object", nodes=piece.nodes, path=path))
        else:
            open_.append((match[2], path, look))
            if kind == "holder":
                path, look = (*path, meant), held.inner.get(int(match[2]))
            elif kind == "format":
                look = meant
    add(wanted[at:])
    _put(paragraph, [*held.before, *items, *held.after])


def unmarked(said: str) -> str:
    """A text without its marks."""
    return re.sub(r"&lt;(?=/?\d+/?>)", "<", _MARK.sub("", said))


def empty(paragraph: Element) -> None:
    """Takes everything out of the paragraph but its format."""
    look = next((run.child("rPr") for run in paragraph.walk() if run.local == "r" and run.child("rPr") is not None), None)
    paragraph.held = [node for node in paragraph.children() if node.local in _FRAME]
    if look is not None and paragraph.prefix == "w:":
        frame = paragraph.child("pPr")
        if frame is None:
            frame = new(paragraph, "pPr")
            paragraph.held.insert(0, frame)
        if frame.child("rPr") is None:
            # The format of the paragraph's mark is that of a text written there later.
            before = next((index for index, node in enumerate(frame.held) if isinstance(node, Element) and node.local in ("sectPr", "pPrChange")), len(frame.held))
            frame.held.insert(before, look.copy())
