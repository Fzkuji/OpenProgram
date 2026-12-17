"""The tokenizer every token count uses, with its vocabulary in the package.

``tiktoken`` fetches a vocabulary from the network the first time and keeps
it in the temporary folder, which the system empties. Counting tokens has to
work without a network, so the one the product uses ships with it.
"""
from __future__ import annotations

import base64
import functools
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


@functools.cache
def o200k() -> tiktoken.Encoding:
    """The o200k encoding. Raises ImportError where ``tiktoken`` is not installed."""
    import tiktoken

    ranks = {}
    for line in VOCABULARY.read_bytes().splitlines():
        token, rank = line.split()
        ranks[base64.b64decode(token)] = int(rank)
    return tiktoken.Encoding(NAME, pat_str=_PATTERN, mergeable_ranks=ranks, special_tokens=_SPECIAL)


def encoding(name: str) -> tiktoken.Encoding:
    """The encoding ``name``; any other than o200k is ``tiktoken``'s to fetch."""
    if name == NAME:
        return o200k()
    import tiktoken

    return tiktoken.get_encoding(name)


__all__ = ["NAME", "encoding", "o200k"]
