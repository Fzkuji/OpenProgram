"""Render a command body with user-supplied arguments and env.

Substitutions supported (subset of the design doc §3 — enough for
Phase 1/2, the rest land later):

  $ARGUMENTS                  full args string (verbatim)
  $0 $1 ... $9                positional args (shell-quoted parse)
  {{name}}                    named arg, declared via ``arguments:``
  ${OPENPROGRAM_COMMAND_DIR}  absolute dir containing the source file
  ${OPENPROGRAM_SESSION_ID}   current session id
  ${OPENPROGRAM_CWD}          current working directory

Shell `!` blocks and `@` file refs are deferred to a later phase; they
need a security review before being turned on.
"""
from __future__ import annotations

import os
import re
import shlex
from typing import Any


_NAMED_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_-]*)\s*\}\}")
_POS_RE = re.compile(r"\$(\d)")
_ENV_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")


# A run of quoted text and other characters: --description="two words" is one word.
# An apostrophe quotes only a whole word, because file names contain it.
_WINDOWS_WORD_RE = re.compile(r"""'([^']*)'(?=\s|$)|((?:"[^"]*"|[^\s"])+)""")


def split_words(raw: str) -> list[str]:
    """The words of a line the user typed; quotes group, an open one raises ``ValueError``.

    As a shell splits them, except that on Windows a backslash is an ordinary
    character, as in ``C:\\Users\\me``.
    """
    if os.name != "nt":
        return shlex.split(raw)
    words = _WINDOWS_WORD_RE.findall(raw)
    if raw.count('"') != sum(quoted.count('"') + word.count('"') for quoted, word in words):
        raise ValueError("No closing quotation")
    return [quoted or word.replace('"', "") for quoted, word in words]


def parse_args(raw: str) -> list[str]:
    """Split a raw argument string into positional tokens.

    Tries shell-style first (quotes / escapes); falls back to
    whitespace split when a quote is not closed.
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        return split_words(raw)
    except ValueError:
        return raw.split()


def render(
    body: str,
    *,
    raw_args: str = "",
    declared_args: list[dict[str, Any]] | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Render ``body`` with the substitutions defined above.

    Named args are taken from ``raw_args``: split into words, then mapped
    positionally onto ``declared_args``. Anything not declared by name
    is still reachable via ``$ARGUMENTS`` / ``$N``.
    """
    if not body:
        return ""
    declared_args = declared_args or []
    env = env or {}

    positional = parse_args(raw_args)

    # Map positional → named by declaration order.
    named: dict[str, str] = {}
    for i, spec in enumerate(declared_args):
        name = spec.get("name") if isinstance(spec, dict) else None
        if not name:
            continue
        if i < len(positional):
            named[name] = positional[i]
        else:
            named[name] = ""

    _COMBINED_RE = re.compile(
        r"\$ARGUMENTS|\$(\d)|\{\{\s*([A-Za-z_][A-Za-z0-9_-]*)\s*\}\}|\$\{([A-Z][A-Z0-9_]*)\}"
    )
    args_str = raw_args.strip()

    def _replace(match: re.Match) -> str:
        if match.group(0) == "$ARGUMENTS":
            return args_str
        pos_idx = match.group(1)
        if pos_idx is not None:
            idx = int(pos_idx)
            return positional[idx] if idx < len(positional) else ""
        named_key = match.group(2)
        if named_key is not None:
            return named.get(named_key, "")
        env_key = match.group(3)
        return env.get(env_key, "") if env_key is not None else ""

    return _COMBINED_RE.sub(_replace, body)
