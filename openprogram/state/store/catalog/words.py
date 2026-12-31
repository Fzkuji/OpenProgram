"""Splitting texts and queries into the words of the search index.

A text is split here and not by SQLite: its table then breaks a text only at
spaces and other ASCII separators, so a query and a text are always split the
same way, under every version of SQLite. A Chinese, Japanese or Korean text
has no spaces, so each of its characters is a word. The index of the calls
keeps no positions; there each pair of neighbours is a word.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

try:
    from re import _constants as ops, _parser as parser  # type: ignore[attr-defined]
except ImportError:  # a Python that no longer has them: every pattern is then looked for in what was said
    ops = parser = None

CJK = _CJK = ("\u3005-\u3007\u3040-\u30ff\u3100-\u312f\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff66-\uff9f"
              "\U00020000-\U0003ffff")
_WORD = re.compile(f"[{_CJK}]+|[^\\W_{_CJK}]+")
_IS_CJK = re.compile(f"[{_CJK}]").match
#: Words of calls are cut here: longer ones are encoded data.
LONGEST_WORD = 64
_TOO_LONG = re.compile(f"[0-9A-Za-z]{{{LONGEST_WORD + 1},}}")
# Of a pattern so many texts are looked up; each is compared with every word there is.
_NEEDED, _CHOICES = 6, 100
#: A piece that more words hold narrows nothing down, and asking for all of them takes over half a second.
MOST_WORDS = 10_000
# Letters that ``re.IGNORECASE`` takes for another one although lower case does not make them equal, and `Σ`, whose
# lower case depends on what follows. The index knows only the other one, so that it leads to all that matches.
_SAME = dict(zip("İıſΣς\u00b5\u03d0\u03f5\u03d1\u1fbe\u03f0\u03d6\u03f1\u03d5\u1fd3\u1fe3"
                 "\u1c80\u1c81\u1c82\u1c83\u1c84\u1c85\u1c86\u1c87\u1c88\u1e9b\ufb06",
                 "iisσσ\u03bc\u03b2\u03b5\u03b8\u03b9\u03ba\u03c0\u03c1\u03c6\u0390\u03b0"
                 "\u0432\u0434\u043e\u0441\u0442\u0442\u044a\u0463\ua64b\u1e61\ufb05", strict=True))
_OTHER_FORM = re.compile(f"[{''.join(_SAME)}]")
_META = re.compile(r"[.*+?^${}()|\[\]\\]").search
_ONLY_WORDS = re.compile(r"[^\W_]+(?:\s+[^\W_]+)*").fullmatch


def _without_case(text: str) -> str:
    return _OTHER_FORM.sub(lambda letter: _SAME[letter[0]], text).lower()


def words_said(text: str) -> str:
    """What is indexed of a message."""
    if text.isascii():
        return text     # SQLite splits it at everything but letters and digits, and ignores their case
    return " ".join(" ".join(word) if _IS_CJK(word) else word for word in _WORD.findall(_without_case(text)))


def words_ran(text: str) -> str:
    """What is indexed of a call."""
    if text.isascii():
        return _TOO_LONG.sub(lambda word: word[0][:LONGEST_WORD], text)
    return " ".join(" ".join(_pairs(word)) if _IS_CJK(word) else word[:LONGEST_WORD]
                    for word in _WORD.findall(_without_case(text)))


def _pairs(run: str) -> list[str]:
    """The last character stands alone: a single one is found as the beginning of a pair, or as itself."""
    return [run[at:at + 2] for at in range(len(run))]


# -- queries -------------------------------------------------------------------


@dataclass(frozen=True)
class All:
    """Every one of these is in the text."""

    of: tuple["Tree", ...]


@dataclass(frozen=True)
class Either:
    """One of these is in the text."""

    of: tuple["Tree", ...]


#: Texts that every match holds; ``None`` when nothing is known of it.
Tree = str | All | Either | None


@dataclass(frozen=True)
class Query:
    """What a person looks for: ``matches`` decides, and ``tree`` is what the index can tell of it."""

    matches: re.Pattern[str]
    tree: Tree
    pattern: bool           # its words may stand in any place, and in any order
    #: The words of a text one after the other, the last one perhaps longer. Those come first, and only without any
    #: the pieces of words. Empty where that makes no sense: a pattern says itself where a word begins.
    phrase: re.Pattern[str] | None


def parse(query: str) -> Query:
    """A text, or a regular expression when it is one."""
    query = query.strip()
    if _META(query):
        try:
            return Query(re.compile(query, re.IGNORECASE), _required(query), True, None)
        except (re.error, OverflowError):
            pass    # a text such as `foo(`
        return Query(_ignoring_case(query), query, False, None)
    if _ONLY_WORDS(query):
        # Between words a person types a space, where the text may have a new line, a comma or a quote. Between a
        # Latin and a Chinese, Japanese or Korean word one writes a space or none: `macOS上` is also `macOS 上`.
        return Query(re.compile(_words_in_a_row(query), re.IGNORECASE), query, False, _phrase(query))
    return Query(_ignoring_case(query), query, False, _phrase(query))


def _ignoring_case(text: str) -> re.Pattern[str]:
    return re.compile(re.escape(text), re.IGNORECASE)


def _phrase(text: str) -> re.Pattern[str] | None:
    pattern = _words_in_a_row(text, marks_within=True)
    if not pattern:
        return None
    first = _WORD.search(text)
    begins = "" if first is None or _IS_CJK(first[0]) else f"(?<![^\\W_{_CJK}])"
    return re.compile(begins + pattern, re.IGNORECASE)


def _words_in_a_row(text: str, *, marks_within: bool = False) -> str:
    """``marks_within``: signs may also stand between the characters of a Chinese, Japanese or Korean word."""
    pattern, was_cjk = "", False
    for word in _WORD.findall(text):
        cjk = bool(_IS_CJK(word))
        joined = cjk != was_cjk or cjk and marks_within
        pattern += ("" if not pattern else "[\\W_]*" if joined else "[\\W_]+")
        pattern += "[\\W_]*".join(word) if cjk and marks_within else re.escape(word)
        was_cjk = cjk
    return pattern


def _required(pattern: str) -> Tree:
    """The texts every match of a regular expression holds, read from what Python makes of it."""
    return None if parser is None else _tree(parser.parse(pattern, re.IGNORECASE))


def _tree(items: Iterable[tuple[Any, Any]]) -> Tree:
    needed: list[Tree] = []
    run: list[str] = []

    def end() -> None:
        if run:
            needed.append("".join(run))
            run.clear()

    def add(items: Iterable[tuple[Any, Any]]) -> None:
        for op, value in items:
            if op is ops.LITERAL:
                run.append(chr(value))
            elif op is ops.SUBPATTERN:
                add(value[-1])
            elif op is ops.ATOMIC_GROUP:
                add(value)
            elif op in (ops.MAX_REPEAT, ops.MIN_REPEAT, ops.POSSESSIVE_REPEAT):
                least, most, repeated = value
                end()
                if least:
                    add(repeated)
                    if most != 1:
                        end()
            elif op is ops.BRANCH:
                end()
                needed.append(_any([_tree(branch) for branch in value[1]]))
            elif op is ops.ASSERT:
                end()
                add(value[1])
                end()
            elif op is not ops.AT:
                end()
    add(items)
    end()
    # Any part of what is needed leads to every match: the longest texts, which few others hold, are enough.
    needed = sorted((tree for tree in needed if tree is not None), key=_shortest, reverse=True)[:_NEEDED]
    return None if not needed else needed[0] if len(needed) == 1 else All(tuple(needed))


def _any(trees: list[Tree]) -> Tree:
    return None if None in trees or len(trees) > _CHOICES else Either(tuple(trees))


def _shortest(tree: Tree) -> int:
    """How long a text of it is at least."""
    if isinstance(tree, str):
        return len(tree)
    lengths = [_shortest(inner) for inner in tree.of] if tree is not None else [0]
    return max(lengths) if isinstance(tree, All) else min(lengths)


# -- what the index is asked ---------------------------------------------------

#: ``piece → the words of the index that hold it``, or up to one more than ``MOST_WORDS`` of them.
Lookup = Callable[[str], Sequence[str]]


def expression(query: Query, tree: str, *, pairs: bool, lookup: Lookup | None = None) -> str | None:
    """The FTS5 expression for one text of ``query.tree``; ``""`` when the index has no such word.

    Without ``lookup`` a word of the text begins a word of the index. With it
    a piece from the middle of a word is found too. ``None`` when the text
    has no word that narrows a search down.
    """
    normalized = _without_case(tree)
    matches = list(_WORD.finditer(normalized))
    if not matches:
        return None
    words = [match[0] for match in matches]
    # A non-word character beside the first or last word of a plain-text query forces a token
    # boundary in every matching text (except U+0345, which re.IGNORECASE matches against Greek iota).
    before = normalized[matches[0].start() - 1] if matches[0].start() > 0 else ""
    after = normalized[matches[-1].end()] if matches[-1].end() < len(normalized) else ""
    starts_at_boundary = not query.pattern and bool(before) and before != "\u0345"
    ends_at_boundary = not query.pattern and bool(after) and after != "\u0345"
    cut = (lambda word: word[:LONGEST_WORD]) if pairs else (lambda word: word)
    parts: list[list[str]] = []     # one of each has to be there

    def holding(piece: str, *, at_end: bool = False) -> None:
        assert lookup is not None
        found = lookup(cut(piece))
        if len(found) <= MOST_WORDS:
            parts.append([f'"{word}"' for word in found if not at_end or word.endswith(cut(piece))])

    for at, word in enumerate(words):
        last = at == len(words) - 1
        if _IS_CJK(word):
            parts += [[term] for term in _cjk(word, pairs)]
        elif query.pattern and lookup is not None:
            holding(word)
        elif lookup is not None and at == 0 and not starts_at_boundary:
            holding(word, at_end=not last or (ends_at_boundary and len(word) <= LONGEST_WORD))
        else:
            prefix = (last and not ends_at_boundary) or len(word) > LONGEST_WORD
            parts.append([f'"{cut(word)}"' + ("*" if prefix else "")])
    if not parts:
        return None
    if not all(parts):
        return ""
    if lookup is None and not pairs:
        suffix = "" if ends_at_boundary and len(words[-1]) <= LONGEST_WORD else "*"
        return '"' + " ".join(" ".join(word) if _IS_CJK(word) else word for word in words) + '"' + suffix
    return " AND ".join(f"({' OR '.join(part)})" for part in parts)


def _cjk(run: str, pairs: bool) -> Iterator[str]:
    if not pairs:
        yield f'"{" ".join(run)}"'
    elif len(run) == 1:
        yield f'"{run}"*'
    else:
        yield from (f'"{pair}"' for pair in _pairs(run)[:-1])


def pieces(query: Query, *, cut: bool) -> set[str]:
    """The words whose place inside other words :func:`expression` asks ``lookup`` for."""
    asked: set[str] = set()

    def note(word: str) -> list[str]:
        asked.add(word)
        return [word]

    def walk(tree: Tree) -> None:
        if isinstance(tree, str):
            expression(query, tree, pairs=cut, lookup=note)
        elif tree is not None:
            for inner in tree.of:
                walk(inner)
    walk(query.tree)
    return asked


__all__ = ["All", "CJK", "Either", "LONGEST_WORD", "Query", "Tree", "expression", "parse", "pieces", "words_ran", "words_said"]
