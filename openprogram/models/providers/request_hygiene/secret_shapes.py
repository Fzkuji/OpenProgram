"""Which parts of a text are keys, tokens and passwords.

Two families, read by :func:`secret_values`:

* tokens with an issuer's prefix (``sk-ant-…``, ``ghp_…``, ``AKIA…``), JSON
  Web Tokens and private key blocks, wherever they stand;
* values given to a name that says what they are: ``DB_PASSWORD=…``,
  ``"apiKey": "…"``, ``--token …``, ``Bearer …``, ``密码：…`` and the password
  in ``postgres://user:password@host``.

A value of the second family counts only when it looks random
(:func:`_looks_random`): source code gives such names to variables, calls,
type names and descriptions far more often than to a secret, and a model
that sees a placeholder there misreads the code. Placeholders of
documentation (``sk-ant-xxxx``, ``your-api-key``) do not count either.
"""

from __future__ import annotations

import re

# Issuer prefixes, each with the substrings a text must hold before the
# pattern is tried. ``sk-`` also begins hyphenated words, so its tail is
# checked by _looks_random too (the third field).
_TOKENS: tuple[tuple[tuple[str, ...], re.Pattern[str], bool], ...] = (
    (("PRIVATE KEY-----",),
     re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"), False),
    (("sk-ant-",), re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"), False),
    (("sk-",), re.compile(r"(?<![\w-])sk-(?:proj-|svcacct-|admin-|or-v1-)?[A-Za-z0-9_\-]{20,}"), True),
    (("sk_live_", "rk_live_", "sk_test_", "rk_test_", "whsec_"),
     re.compile(r"\b(?:[sr]k_(?:live|test)|whsec)_[A-Za-z0-9]{20,}"), False),
    (("ghp_", "gho_", "ghu_", "ghs_", "ghr_"), re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}"), False),
    (("github_pat_",), re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"), False),
    (("glpat-",), re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"), False),
    (("AKIA", "ASIA"), re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), False),
    (("AIza",), re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"), False),
    (("GOCSPX-",), re.compile(r"\bGOCSPX-[A-Za-z0-9_\-]{20,}"), False),
    (("ya29.",), re.compile(r"\bya29\.[A-Za-z0-9_\-]{20,}"), False),
    (("xox", "xapp-"), re.compile(r"\b(?:xox[abeoprs]|xapp)-[A-Za-z0-9-]{10,}"), False),
    (("hf_",), re.compile(r"\bhf_[A-Za-z0-9]{30,}"), False),
    (("npm_",), re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), False),
    (("pypi-",), re.compile(r"\bpypi-[A-Za-z0-9_\-]{50,}"), False),
    (("gsk_",), re.compile(r"\bgsk_[A-Za-z0-9]{40,}"), False),
    (("xai-",), re.compile(r"\bxai-[A-Za-z0-9]{40,}"), False),
    (("pplx-",), re.compile(r"\bpplx-[A-Za-z0-9]{40,}"), False),
    (("SG.",), re.compile(r"\bSG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"), False),
    ((":AA",), re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_\-]{33}\b"), False),
    (("eyJ",), re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), False),
)

# The last word of a name that says its value is a secret, in lower case, and
# whether that value is a password. ``key`` counts only after one of
# _KEY_KINDS: a cache key or a dictionary key is no secret.
_NAMES: tuple[tuple[str, bool], ...] = (
    ("key", False), ("secret", False), ("token", False), ("密钥", False), ("令牌", False),
    ("password", True), ("passwd", True), ("passphrase", True), ("passcode", True), ("pwd", True),
    ("密码", True), ("口令", True),
)
_KEY_KINDS = re.compile(r"(?:api|secret|access|private|encryption|signing|auth|account)[_-]?$")
_OPTION_NAME = re.compile(r"(?:^|[\s\"'])--[a-z0-9-]*$")
_VALUE = r"""(?:\\?"(?P<double>[^"\n]{8,512}?)\\?"|\\?'(?P<single>[^'\n]{8,512}?)\\?'|(?P<bare>[^\s"'`,;，。；]{8,512}))"""
# What stands between a name and its value: ``=``, ``:``, ``:=`` or ``=>``,
# with the closing quote of a quoted name and a type annotation before it.
_ASSIGNED = re.compile(
    r"""\\?["']?\s{0,8}(?::\s?[A-Za-z_][\w.\[\]| ]{0,40}?=(?!=)|:=|=>|=(?![=~])|:(?!:)|：|是|为)\s{0,8}"""
    r"(?:[bru]{1,2}(?=[\"']))?" + _VALUE)
_OPTION = re.compile(r"\s{1,4}" + _VALUE)
_BEARER = re.compile(r"\s{1,4}([A-Za-z0-9._~+/\-]{16,2048}=*)")
_CREDENTIALS = re.compile(r"[^\s/:@\"'<>]{0,64}:([^\s/@\"'<>]{8,256})@")

# What a documented example says instead of a value.
_EXAMPLE = re.compile(r"example|placeholder|change[_-]?me|replace|your[_-]|redacted|removed|dummy|x{4,}|\*{3,}|\.{3}|…"
                      r"|\[\[(?:SECRET|EMAIL)_", re.IGNORECASE)
# Templates and code: a value read from somewhere else, not written here.
_REFERENCE = re.compile(r"\$[{(]|\{\{|%\(|%[sd]\b|\$env:|^\$|^[{(\[<@&]|^\.{0,2}/|^~|^[A-Za-z]:[\\/]|://|\\[dwsDWSbnux]")
_CODE = re.compile(r"[(){}\[\]<>|]")
_PIECES = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_SPECIAL = re.compile(r"[!@#$%^&*+?~]")


def _looks_random(value: str) -> bool:
    """Whether ``value`` is unlike words, identifiers and version numbers: its
    letters come in short runs, between digits or changes of case."""
    pieces = _PIECES.findall(value)
    letters = [piece for piece in pieces if not piece.isdigit()]
    digits = len(pieces) - len(letters)
    if not letters or len(set(value)) < 5:
        return False
    if sum(map(len, letters)) / len(letters) < 3:
        return bool(digits) or len(value) >= 16 and len(letters) >= 6
    # Whole words with digits between them, not one number after them.
    return digits > 1 and not re.search(r"[-_./:]", value)


def _assigned(value: str, *, quoted: bool, password: bool) -> str:
    """The secret in an assigned ``value``, or ``""`` when it is none."""
    if quoted:
        value = value.rstrip("\\")
    else:
        value = re.split(r"&\w+=|\\[nrt]|\\?$", value, maxsplit=1)[0].rstrip(")]}>.")
    if (len(value) < 8 or any(char.isspace() for char in value) or _EXAMPLE.search(value)
            or _REFERENCE.search(value) or not quoted and _CODE.search(value)):
        return ""
    if value[-1] in "-_" and len(value) < 20:
        return ""  # an issuer's prefix alone, as code compares with
    if _looks_random(value):
        return value
    if password and any(char.isdigit() for char in value) and len(set(value)) >= 4:
        # ``Summer2024!`` or ``20240817``: a password a person chose.
        if value.isdigit() or _SPECIAL.search(value) and any(char.isalpha() for char in value):
            return value
    return ""


def _lower(text: str) -> str:
    """``text`` in lower case, every character still at its position."""
    folded = text.lower()
    if len(folded) != len(text):
        folded = "".join(char.lower() if len(char.lower()) == 1 else char for char in text)
    return folded


def _positions(text: str, word: str):
    at = text.find(word)
    while at >= 0:
        yield at
        at = text.find(word, at + len(word))


def _named(text: str, folded: str, found: list[tuple[int, str]]) -> None:
    """The values assigned to a secret's name, and those of ``--token`` options."""
    for word, password in _NAMES:
        for at in _positions(folded, word):
            if word == "key" and not _KEY_KINDS.search(folded, max(0, at - 12), at):
                continue
            end = at + len(word)
            match = _ASSIGNED.match(text, end)
            if match is None and _OPTION_NAME.search(folded, max(0, at - 32), at):
                match = _OPTION.match(text, end)
            if match is None:
                continue
            quoted = match["double"] or match["single"]
            value = _assigned(quoted or match["bare"], quoted=bool(quoted), password=password)
            if value:
                found.append((at, value))


def secret_values(text: str) -> list[str]:
    """Every secret in ``text``, in the order they stand, each once."""
    if len(text) < 8:
        return []
    found: list[tuple[int, str]] = []
    for needles, pattern, checked in _TOKENS:
        if not any(needle in text for needle in needles):
            continue
        for match in pattern.finditer(text):
            value = match.group(0)
            if value.startswith("-----"):
                if len(value) > 200:  # a real key, not a line about the format
                    found.append((match.start(), value))
                continue
            if len(set(value)) < 12 or _EXAMPLE.search(value):
                continue
            if checked and not (_looks_random(value) and max(map(len, re.split(r"[-_]", value))) >= 16):
                continue
            found.append((match.start(), value))
    folded = _lower(text)
    _named(text, folded, found)
    for scheme in ("bearer", "basic"):
        for at in _positions(folded, scheme):
            match = _BEARER.match(text, at + len(scheme))
            value = _assigned(match[1], quoted=True, password=False) if match else ""
            if value:
                found.append((at, value))
    if "@" in text:
        for at in _positions(text, "://"):
            match = _CREDENTIALS.match(text, at + 3)
            if match and _assigned(match[1], quoted=True, password=True):
                found.append((at, match[1]))
    found.sort(key=lambda item: item[0])
    return list(dict.fromkeys(value for _, value in found))


def field_secret(name: str, value: str) -> str:
    """The secret a dict entry holds: ``{"password": "…"}`` in tool arguments."""
    folded = _lower(name)
    for word, password in _NAMES:
        if folded.endswith(word) and (word != "key" or _KEY_KINDS.search(folded, 0, len(folded) - 3)):
            return _assigned(value, quoted=True, password=password)
    return ""


__all__ = ["field_secret", "secret_values"]
