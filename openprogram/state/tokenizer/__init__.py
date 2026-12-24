"""The tokenizer every token count uses, with its vocabulary in the package.

``tiktoken`` fetches a vocabulary from the network the first time and keeps
it in the temporary folder, which the system empties. Counting tokens has to
work without a network, so the one the product uses ships with it.
"""
from __future__ import annotations

import base64
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import tiktoken

NAME = "o200k_base"
VOCABULARY = Path(__file__).with_name("o200k_base.tiktoken")
_SPECIAL = {"<|endoftext|>": 199999, "<|endofprompt|>": 200018}
# As ``tiktoken_ext.openai_public.o200k_base`` defines it.
_PATTERN = "|".join([
    r"""[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?i:'s|'t|'re|'ve|'m|'ll|'d)?""",
    r"""[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?""",
    r"""\p{N}{1,3}""",
    r""" ?[^\s\p{L}\p{N}]+[\r\n/]*""",
    r"""\s*[\r\n]+""",
    r"""\s+(?!\S)""",
    r"""\s+""",
])

_o200k_lock = threading.Lock()
_o200k_encoding: tiktoken.Encoding | None = None


def _build_o200k() -> tiktoken.Encoding:
    import tiktoken

    ranks = {}
    with VOCABULARY.open("rb") as lines:
        for line in lines:
            token, rank = line.split()
            ranks[base64.b64decode(token)] = int(rank)
    encoding = tiktoken.Encoding(NAME, pat_str=_PATTERN, mergeable_ranks=ranks, special_tokens=_SPECIAL)
    # Encoding and decoding use the copy inside tiktoken's own library; the object only keeps this one for pickling.
    ranks.clear()
    return encoding


def _clear_o200k_cache() -> None:
    global _o200k_encoding
    with _o200k_lock:
        _o200k_encoding = None


def o200k() -> tiktoken.Encoding:
    """The o200k encoding. Raises ImportError where ``tiktoken`` is not installed.

    Single-flight initialized under ``_o200k_lock`` so concurrent first calls
    construct one Encoding instance and share it; failures are never cached.
    """
    global _o200k_encoding
    cached = _o200k_encoding
    if cached is not None:
        return cached
    with _o200k_lock:
        if _o200k_encoding is None:
            _o200k_encoding = _build_o200k()
        return _o200k_encoding


# Preserve ``functools.cache``-style cache_clear() compatibility for callers/tests.
o200k.cache_clear = _clear_o200k_cache  # type: ignore[attr-defined]


def encoding(name: str) -> tiktoken.Encoding:
    """The encoding ``name``; any other than o200k is ``tiktoken``'s to fetch."""
    if name == NAME:
        return o200k()
    import tiktoken

    return tiktoken.get_encoding(name)


__all__ = ["NAME", "encoding", "o200k"]
