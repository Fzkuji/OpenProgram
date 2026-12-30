"""Splitting memory texts and messages into the words a search compares.

Text without spaces is split too: each run of Chinese, Japanese or Korean
characters becomes its characters and its pairs of neighbours, and a run ends
where a word in Latin letters begins, so ``用Redis实现`` holds ``redis``.
"""
from __future__ import annotations

import re
import unicodedata

from openprogram.state.store.catalog.words import CJK

#: Raised when :func:`tokenize` splits a text differently: every index is then made again.
RULE = 2

_CJK_RUN = re.compile(f"[{CJK}]+")
_WORD = re.compile(f"[{CJK}]+|[^\\W_{CJK}]+")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")
#: A day, or a month without a day.
_DATE = re.compile(r"(?<![\d-])(\d{4})-(\d{2})(?:-(\d{2}))?(?![\d-])")

#: Words that say nothing about a subject: function words, and what a person
#: types to ask, to acknowledge or to keep a conversation going ("ok", "继续").
STOPWORDS = frozenset("""
a an the and or but if so of to in on at for with from by about as into onto
is are was were be been being am do does did done have has had will would
can could should shall may might must it its this that these those there here
i me my mine you your yours we us our he she they them his her their
what which who whom whose how why when where
not no yes yeah yep ok okay okey k kk sure fine cool great nice good thanks
thank thx ty please pls continue go keep going on next again more also too
just now then let lets hi hello hey right alright
""".split()) | frozenset("""
继续 好的 好吧 好 嗯 嗯嗯 哦 噢 行 行吧 可以 对 对的 是的 谢谢 多谢 收到 明白 知道了 没问题
你好 您好 哈喽 嗨 早安 晚安 拜拜 再见 请问 帮我看 帮我查 看一下 查一下 问一下
请 一下 然后 接着 下一步 开始
什么 为什么 怎么 怎么样 怎样 如何 哪里 哪个 哪些 哪天 哪一天 多少 几个 是不是 有没有 要不要 能不能 会不会
这个 那个 这些 那些 这么 那么 这里 那里 现在 应该 需要 还是 以后 以前 之前 之后 时候 的话 帮我 告诉我 你觉得
""".split())
#: Characters that only bind a sentence together.
_STOP_CHARACTERS = frozenset("的了吗呢吧啊呀嘛是")
#: High-frequency single CJK function/verb/adjective characters that are too
#: broad to include as standalone search unigrams in mixed-language queries.
_CJK_SINGLE_FILLERS = frozenset(
    "在看说做去来有用吃住写打给把从到跟和与也都还就很太最再要想会能让被比按向往对为替问查找买发走开上下里中外前后大小多新老好坏高矮长短"
)
#: The fillers of more than one character, longest first, cut out of a Chinese run.
_RUN_FILLERS = re.compile("|".join(sorted(
    (word for word in STOPWORDS if len(word) > 1 and _CJK_RUN.fullmatch(word)), key=len, reverse=True)))


def _normalize(text: str) -> str:
    """Normalize fullwidth IME Latin/digits (e.g. ``Ｒｅｄｉｓ``, ``Ａ１００``)
    to canonical forms with zero overhead on pure ASCII inputs."""
    return text if text.isascii() else unicodedata.normalize("NFKC", text)


def _pairs(run: str) -> list[str]:
    return [first + second for first, second in zip(run, run[1:])]


def _parts(word: str) -> list[str]:
    """The words ``camelCase`` and ``PascalCase`` are made of."""
    if not word.isascii() or word.islower() or word.isupper():
        return []
    parts = _CAMEL.findall(word)
    return [part.casefold() for part in parts] if len(parts) > 1 else []


def _dates(text: str) -> list[str]:
    """Each day and its month as one word, so that a date is not three common numbers."""
    found = []
    for year, month, day in _DATE.findall(text):
        found.append(year + month)
        if day:
            found.append(year + month + day)
    return found


def tokenize(text: str) -> list[str]:
    """Every word of ``text``, as the index keeps it.

    An identifier in mixed case is kept whole and followed by its parts.
    Fullwidth Latin letters and digits are normalized via NFKC so CJK IME
    inputs match their ASCII counterparts.
    """
    text = _normalize(text)
    tokens: list[str] = []
    for run in _WORD.findall(text):
        if _CJK_RUN.match(run):
            tokens.extend(run)
            tokens.extend(_pairs(run))
        else:
            tokens.append(run.casefold())
            tokens.extend(_parts(run))
    tokens.extend(_dates(text))
    return tokens


def _extract_terms(text: str) -> tuple[list[str], list[str]]:
    """Split ``text`` into ``(primary_terms, lone_cjk_chars)``."""
    text = _normalize(text)
    terms: list[str] = []
    lone: list[str] = []
    for year, month, day in _DATE.findall(text):
        terms.append(year + month + day)
    for run in _WORD.findall(_DATE.sub(" ", text)):
        if not _CJK_RUN.match(run):
            word = run.casefold()
            if word not in STOPWORDS:
                terms.append(word)
            continue
        kept = "".join(" " if char in _STOP_CHARACTERS else char for char in _RUN_FILLERS.sub(" ", run))
        for piece in kept.split():
            if piece in STOPWORDS:
                continue
            if len(piece) == 1:
                lone.append(piece)
            else:
                terms.extend(_pairs(piece))
    return terms, lone


def content_terms(text: str) -> list[str]:
    """The words of ``text`` that name something, each once.

    Stopwords and fillers are left out. A Chinese run loses its fillers and
    binding characters first, and the pieces left become their pairs of
    neighbours, the same ones :func:`tokenize` keeps. A lone character counts
    only when nothing else is left. Empty for "ok 继续" or "thanks": a message
    that names nothing.
    """
    terms, lone = _extract_terms(text)
    return list(dict.fromkeys(terms or lone))


def search_terms(text: str) -> list[str]:
    """What a search looks up for ``text``: its content words, identifier parts,
    and substantive single-character CJK nouns (for mixed CJK/English queries),
    or every word when none of them names anything."""
    normalized = _normalize(text)
    primary, lone = _extract_terms(normalized)
    terms = list(dict.fromkeys(primary or lone))
    if not terms:
        return list(dict.fromkeys(tokenize(normalized)))
    if primary and lone:
        # Rescue substantive single-character CJK nouns (e.g. ``狗`` in ``狗的vet``)
        # without adding noisy function characters or diluting coverage.
        for char in lone:
            if char not in _CJK_SINGLE_FILLERS and char not in _STOP_CHARACTERS:
                terms.append(char)
    for run in _WORD.findall(normalized):
        terms.extend(part for part in _parts(run) if part not in STOPWORDS)
    return list(dict.fromkeys(terms))


__all__ = ["RULE", "STOPWORDS", "content_terms", "search_terms", "tokenize"]
