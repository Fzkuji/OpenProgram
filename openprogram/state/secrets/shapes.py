"""Which parts of a text are keys, tokens and passwords.

The one list for every place that looks for them: request redaction
(``models.providers.request_hygiene.redaction``), copies that must never hold
a secret (``removal.py``: imports, exports, diagnostics) and the checks on
what a tool sends out (``state.safeguards``).

Two families, read by :func:`find_secrets`:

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

A value without quotes ends at a comma or a semicolon and holds no bracket,
because it is code more often than not. Only a line that is an assignment and
nothing else, as in a ``.env`` file (:func:`_line_value`), gives its whole
value; it ends at a quote there too.
"""

from __future__ import annotations

import re
from typing import NamedTuple

class Shape(NamedTuple):
    """One issuer's token format."""

    kind: str
    #: Substrings of which a text must hold one before the pattern is tried.
    needles: tuple[str, ...]
    pattern: re.Pattern[str]
    #: The prefix also begins ordinary words, so the rest must look random too.
    checked: bool = False


def _shape(kind: str, needles: str | tuple[str, ...], pattern: str, *, checked: bool = False) -> Shape:
    return Shape(kind, (needles,) if isinstance(needles, str) else needles, re.compile(pattern), checked)


#: Every token format OpenProgram knows, the more specific prefix first. All
#: other places that look for a token read it from here.
SHAPES: tuple[Shape, ...] = (
    _shape("private_key", "PRIVATE KEY-----",
           r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    _shape("private_key", "AGE-SECRET-KEY-1", r"\bAGE-SECRET-KEY-1[0-9A-Z]{58}\b"),
    _shape("anthropic", "sk-ant-", r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    _shape("openai", "sk-", r"(?<![\w-])sk-(?:proj-|svcacct-|admin-|or-v1-)?[A-Za-z0-9_\-]{20,}", checked=True),
    _shape("stripe", ("sk_live_", "rk_live_", "sk_test_", "rk_test_", "whsec_"),
           r"\b(?:[sr]k_(?:live|test)|whsec)_[A-Za-z0-9]{20,}"),
    _shape("github", ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"), r"\bgh[pousr]_[A-Za-z0-9]{36,}"),
    _shape("github", "github_pat_", r"\bgithub_pat_[A-Za-z0-9_]{22,}"),
    _shape("gitlab", "glpat-", r"\bglpat-[A-Za-z0-9_\-]{20,}"),
    _shape("aws", ("AKIA", "ASIA"), r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    _shape("google", "AIza", r"\bAIza[0-9A-Za-z_\-]{35}"),
    _shape("google", "GOCSPX-", r"\bGOCSPX-[A-Za-z0-9_\-]{20,}"),
    _shape("google", "ya29.", r"\bya29\.[A-Za-z0-9_\-]{20,}"),
    _shape("google", "1//0", r"(?<![\w/])1//0[A-Za-z0-9_\-]{40,}"),
    _shape("slack", ("xox", "xapp-"), r"\b(?:xox[abeoprs]|xapp)-[A-Za-z0-9-]{10,}"),
    _shape("slack", "hooks.slack.com/", r"\bhooks\.slack\.com/(?:services|workflows)/[A-Za-z0-9/]{30,}"),
    _shape("discord", "/api/webhooks/", r"\bdiscord(?:app)?\.com/api/webhooks/\d{17,20}/[A-Za-z0-9_\-]{60,}"),
    _shape("huggingface", "hf_", r"\bhf_[A-Za-z0-9]{30,}"),
    _shape("npm", "npm_", r"\bnpm_[A-Za-z0-9]{36}\b"),
    _shape("pypi", "pypi-", r"\bpypi-[A-Za-z0-9_\-]{50,}"),
    _shape("groq", "gsk_", r"\bgsk_[A-Za-z0-9]{40,}"),
    _shape("xai", "xai-", r"\bxai-[A-Za-z0-9]{40,}"),
    _shape("perplexity", "pplx-", r"\bpplx-[A-Za-z0-9]{40,}"),
    _shape("nvidia", "nvapi-", r"\bnvapi-[A-Za-z0-9_\-]{40,}"),
    _shape("replicate", "r8_", r"\br8_[A-Za-z0-9]{37}\b"),
    _shape("tavily", "tvly-", r"\btvly-[A-Za-z0-9_\-]{20,}", checked=True),
    _shape("sendgrid", "SG.", r"\bSG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"),
    _shape("telegram", ":AA", r"\b\d{8,10}:AA[A-Za-z0-9_\-]{33}\b"),
    _shape("digitalocean", ("dop_v1_", "doo_v1_", "dor_v1_"), r"\bdo[opr]_v1_[a-f0-9]{64}\b"),
    _shape("shopify", ("shpat_", "shpss_", "shpca_", "shppa_"), r"\bshp(?:at|ss|ca|pa)_[a-fA-F0-9]{32}\b"),
    _shape("databricks", "dapi", r"\bdapi[0-9a-f]{32}(?:-\d)?\b"),
    _shape("linear", ("lin_api_", "lin_oauth_"), r"\blin_(?:api|oauth)_[A-Za-z0-9]{40,}"),
    _shape("notion", "ntn_", r"\bntn_[A-Za-z0-9]{40,}"),
    _shape("atlassian", "ATATT3", r"\bATATT3[A-Za-z0-9_\-=]{100,}"),
    _shape("figma", "figd_", r"\bfigd_[A-Za-z0-9_\-]{36,}"),
    _shape("supabase", ("sbp_", "sb_secret_"), r"\b(?:sbp_[a-f0-9]{40}|sb_secret_[A-Za-z0-9_\-]{28,})"),
    _shape("grafana", ("glsa_", "glc_"), r"\b(?:glsa_[A-Za-z0-9]{32}_[a-f0-9]{8}|glc_[A-Za-z0-9+/=]{50,})"),
    _shape("vault", ("hvs.", "hvb."), r"\bhv[sb]\.[A-Za-z0-9_\-]{24,}"),
    _shape("postman", "PMAK-", r"\bPMAK-[a-f0-9]{24}-[a-f0-9]{34}\b"),
    _shape("jwt", "eyJ", r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
)

_NEEDLES = tuple((needle, at) for at, shape in enumerate(SHAPES) for needle in shape.needles)


def shapes_in(text: str) -> tuple[Shape, ...]:
    """The formats of which ``text`` holds a needle. Every text a request or an
    import brings is asked, and nearly all hold none, so nothing is called for
    each of the needles."""
    held = {at for needle, at in _NEEDLES if needle in text}
    return tuple([SHAPES[at] for at in sorted(held)]) if held else ()


#: What the user reads for each kind, in English and Chinese.
KIND_LABELS: dict[str, tuple[str, str]] = {
    "private_key": ("Private key", "私钥"),
    "anthropic": ("Anthropic API key", "Anthropic API key"),
    "openai": ("API key (sk-…)", "API key（sk-…）"),
    "stripe": ("Stripe key", "Stripe 密钥"),
    "github": ("GitHub token", "GitHub 令牌"),
    "gitlab": ("GitLab token", "GitLab 令牌"),
    "aws": ("AWS access key ID", "AWS 访问密钥 ID"),
    "google": ("Google key or token", "Google 密钥或令牌"),
    "slack": ("Slack token or webhook", "Slack 令牌或 webhook"),
    "discord": ("Discord webhook", "Discord webhook"),
    "huggingface": ("Hugging Face token", "Hugging Face 令牌"),
    "npm": ("npm token", "npm 令牌"),
    "pypi": ("PyPI token", "PyPI 令牌"),
    "groq": ("Groq API key", "Groq API key"),
    "xai": ("xAI API key", "xAI API key"),
    "perplexity": ("Perplexity API key", "Perplexity API key"),
    "nvidia": ("NVIDIA API key", "NVIDIA API key"),
    "replicate": ("Replicate token", "Replicate 令牌"),
    "tavily": ("Tavily API key", "Tavily API key"),
    "sendgrid": ("SendGrid API key", "SendGrid API key"),
    "telegram": ("Telegram bot token", "Telegram 机器人令牌"),
    "digitalocean": ("DigitalOcean token", "DigitalOcean 令牌"),
    "shopify": ("Shopify token", "Shopify 令牌"),
    "databricks": ("Databricks token", "Databricks 令牌"),
    "linear": ("Linear API key", "Linear API key"),
    "notion": ("Notion token", "Notion 令牌"),
    "atlassian": ("Atlassian API token", "Atlassian API 令牌"),
    "figma": ("Figma token", "Figma 令牌"),
    "supabase": ("Supabase key", "Supabase 密钥"),
    "grafana": ("Grafana token", "Grafana 令牌"),
    "vault": ("HashiCorp Vault token", "HashiCorp Vault 令牌"),
    "postman": ("Postman API key", "Postman API key"),
    "jwt": ("JSON Web Token", "JSON Web Token"),
    "password": ("Password", "密码"),
    "named": ("Key or token", "密钥或令牌"),
    "url_password": ("Password in an address", "网址里的密码"),
    "email": ("Email address", "邮箱地址"),
    "own": ("Your own entry", "你自己添加的条目"),
}

# The last word of a name that says its value is a secret, in lower case, and
# whether that value is a password. ``key`` counts only after one of
# _KEY_KINDS: a cache key or a dictionary key is no secret.
_NAMES: tuple[tuple[str, bool], ...] = (
    ("key", False), ("secret", False), ("token", False), ("密钥", False), ("令牌", False),
    ("password", True), ("passwd", True), ("passphrase", True), ("passcode", True), ("pwd", True),
    ("密码", True), ("口令", True),
)
_KEY_KINDS = re.compile(r"(?:api|secret|access|private|encryption|signing|auth|account)[_-]?$")
# Tokens that mark a place in a listing or a repeated request, not an access.
_NO_ACCESS = re.compile(r"(?:page|continuation|clientrequest|client_request|change|sync|cancel|lifecycleaction)[_-]?$")
_OPTION_NAME = re.compile(r"(?:^|[\s\"'])--[a-z0-9-]*$")
_VALUE = r"""(?:\\?"(?P<double>[^"\n]{8,512}?)\\?"|\\?'(?P<single>[^'\n]{8,512}?)\\?'|(?P<bare>[^\s"'`,;，。；]{8,512}))"""
# What stands between a name and its value: ``=``, ``:``, ``:=`` or ``=>``,
# with the closing quote of a quoted name and a type annotation before it.
_ASSIGNED = re.compile(
    r"""\\?["']?\s{0,8}(?::\s?[A-Za-z_][\w.\[\]| ]{0,40}?=(?!=)|:=|=>|=(?![=~])|:(?!:)|：|是|为)\s{0,8}"""
    r"(?:[bru]{1,2}(?=[\"']))?" + _VALUE)
_OPTION = re.compile(r"\s{1,4}" + _VALUE)
_BEARER = re.compile(r"\s{1,4}([A-Za-z0-9._~+/\-]{16,2048}=*)")
# A name that starts its line, also after the line number of a file's listing or
# of a search, and as JSON writes a line break; and the rest of the line, when
# it is one word and at most a comment.
_LINE_NAME = re.compile(r"(?:\A|\n|\\n|\d[\t:|→] ?)[+\-]?(?:(?:export|set|SET|ENV)[ \t]+)?[A-Za-z_][\w.\-]{0,63}\Z")
_LINE_VALUE = re.compile(r"=([^\s\"'`]{8,512}?)(?:\\[nrt]|[ \t]*(?:[ \t]#[^\n]*)?(?:\r?\n|\Z))")
_CREDENTIALS = re.compile(r"[^\s/:@\"'<>]{0,64}:([^\s/@\"'<>]{8,256})@")

# What a documented example says instead of a value.
_EXAMPLE = re.compile(r"example|placeholder|change[_-]?me|replace|your[_-]|redacted|removed|dummy|x{4,}|\*{3,}|\.{3}|…"
                      r"|\[\[(?:SECRET|EMAIL)_", re.IGNORECASE)
# Templates and code: a value read from somewhere else, not written here.
_REFERENCE = re.compile(r"\$[{(]|\{\{|%\(|%[sd]\b|\$env:|^\$|^\.{1,2}/|^~/|^[A-Za-z]:[\\/]|://|\\[dwsDWSbnux]")
# First characters of a path, a reference or a template, which a random value can have too (_refers).
_LEADS = "/@&~<([{"
# What a chosen password has after such a character and no identifier, path or sum has;
# and an address's query or coded character, which has it too.
_CHOSEN = re.compile(r"[!@#$%^&*?~]")
_ADDRESS_PART = re.compile(r"[/\\]|\?\w+=|%[0-9A-Fa-f]{2}")
_CLOSING = {"<": ">", "(": ")", "[": "]", "{": "}"}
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


def _refers(value: str, *, password: bool = False) -> bool:
    """Whether ``value`` is a path, a reference or a template by its first
    character: ``/etc/key1.pem``, ``@param2``, ``&buffer1``, ``<token-1>``. A
    random value that begins with one (Base64 has the slash) has no word
    between its separators and nothing that closes its bracket. Under the name
    of a password, ``@Summer2024!`` is one a person chose."""
    if value[:1] not in _LEADS:
        return False
    if _CLOSING.get(value[0], "\0") in value:
        return True
    if (password and not _ADDRESS_PART.search(value, 1) and any(map(str.isdigit, value))
            and _CHOSEN.search(value, 0 if value[0] == "~" else 1)):
        return False
    parts = [part for part in re.split(r"[/.\\_:-]", value[1:]) if part]
    letters = [piece for piece in _PIECES.findall(value) if not piece.isdigit()]
    return (any(re.fullmatch(r"[A-Za-z]?[a-z]{2,}|[A-Z]{3,}|v\d+", part) for part in parts)
            or not letters or sum(map(len, letters)) / len(letters) >= 3)


def _assigned(value: str, *, quoted: bool, password: bool) -> str:
    """The secret in an assigned ``value``, or ``""`` when it is none."""
    if quoted:
        value = value.rstrip("\\")
    else:
        value = re.split(r"&\w+=|\\[nrt]|\\?$", value, maxsplit=1)[0].rstrip(")]}>.")
    if (len(value) < 8 or any(char.isspace() for char in value) or _EXAMPLE.search(value)
            or _REFERENCE.search(value) or _refers(value, password=password) or not quoted and _CODE.search(value)):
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


class Secret(NamedTuple):
    """One secret of a text. ``name`` is what the text calls it
    (``DB_PASSWORD``), or empty."""

    value: str
    kind: str
    name: str = ""


_NAME_BEFORE = re.compile(r"[\w.\-]{0,63}\Z")


def _name_at(text: str, at: int, end: int) -> str:
    before = _NAME_BEFORE.search(text, max(0, at - 63), at)
    return ((before.group(0) if before else "") + text[at:end]).lstrip("-.")


def _line_value(text: str, end: int) -> str:
    """The value of a line that is ``NAME=value`` and nothing else, as a
    ``.env`` file has it, where the name ends at ``end``; ``""`` for any other
    place. It is taken whole: a password there needs no quotes for a bracket,
    a comma or a semicolon."""
    if not text.startswith("=", end) or _LINE_NAME.search(text, max(0, end - 96), end) is None:
        return ""
    match = _LINE_VALUE.match(text, end)
    if match is None:
        return ""
    value = match[1].rstrip(",;")
    # Several pairs in one line (``Password=…;Server=…``) are no such value, nor is a call or an index.
    return "" if re.search(r"[;,&]\w+=|\(\)|^[A-Za-z_][\w.]*[(\[].*[)\]]$", value) else value


def _named(text: str, folded: str, found: list[tuple[int, Secret]]) -> None:
    """The values assigned to a secret's name, and those of ``--token`` options."""
    for word, password in _NAMES:
        if word not in folded:
            continue
        for at in _positions(folded, word):
            if word == "key" and not _KEY_KINDS.search(folded, max(0, at - 12), at):
                continue
            if word == "token" and _NO_ACCESS.search(folded, max(0, at - 17), at):
                continue
            end = at + len(word)
            whole = _line_value(text, end)
            value = whole and _assigned(whole, quoted=True, password=password)
            if value:
                found.append((at, Secret(value, "password" if password else "named", _name_at(text, at, end))))
                continue
            match = _ASSIGNED.match(text, end)
            if match is None and _OPTION_NAME.search(folded, max(0, at - 32), at):
                match = _OPTION.match(text, end)
            if match is None:
                continue
            quoted = match["double"] or match["single"]
            value = _assigned(quoted or match["bare"], quoted=bool(quoted), password=password)
            if value:
                found.append((at, Secret(value, "password" if password else "named", _name_at(text, at, end))))


def find_secrets(text: str, shapes: tuple[Shape, ...] | None = None) -> list[Secret]:
    """Every secret in ``text``, in the order they stand, each value once.
    ``shapes``: what :func:`shapes_in` answers for it, when the caller asked."""
    if len(text) < 8:
        return []
    found: list[tuple[int, Secret]] = []
    for kind, _needles, pattern, checked in shapes_in(text) if shapes is None else shapes:
        for match in pattern.finditer(text):
            value = match.group(0)
            if value.startswith("-----"):
                if len(value) > 200:  # a real key, not a line about the format
                    found.append((match.start(), Secret(value, kind)))
                continue
            if len(set(value)) < 12 or _EXAMPLE.search(value):
                continue
            if checked and not (_looks_random(value) and max(map(len, re.split(r"[-_]", value))) >= 16):
                continue
            found.append((match.start(), Secret(value, kind)))
    folded = _lower(text)
    _named(text, folded, found)
    for scheme in ("bearer", "basic"):
        if scheme not in folded:
            continue
        for at in _positions(folded, scheme):
            match = _BEARER.match(text, at + len(scheme))
            value = _assigned(match[1], quoted=True, password=False) if match else ""
            if value:
                found.append((at, Secret(value, "named", "Authorization")))
    if "@" in text:
        for at in _positions(text, "://"):
            match = _CREDENTIALS.match(text, at + 3)
            if match and _assigned(match[1], quoted=True, password=True):
                found.append((at, Secret(match[1], "url_password")))
    found.sort(key=lambda item: item[0])  # stable: a token's own format before the name it is given to
    out: dict[str, Secret] = {}
    for _, secret in found:
        known = out.get(secret.value)
        if known is None:
            out[secret.value] = secret
        elif known.kind in _BY_NAME and secret.kind not in _BY_NAME:
            out[secret.value] = secret._replace(name=known.name)
        elif not known.name and secret.name:
            out[secret.value] = known._replace(name=secret.name)
    return list(out.values())


_BY_NAME = frozenset({"password", "named", "url_password"})


def secret_values(text: str, shapes: tuple[Shape, ...] | None = None) -> list[str]:
    """The values of :func:`find_secrets`."""
    return [secret.value for secret in find_secrets(text, shapes)]


def field_secret(name: str, value: str) -> str:
    """The secret a dict entry holds: ``{"password": "…"}`` in tool arguments."""
    folded = _lower(name)
    for word, password in _NAMES:
        if not folded.endswith(word):
            continue
        start = len(folded) - len(word)
        if (word != "key" or _KEY_KINDS.search(folded, 0, start)) \
                and not (word == "token" and _NO_ACCESS.search(folded, 0, start)):
            return _assigned(value, quoted=True, password=password)
    return ""


__all__ = ["KIND_LABELS", "SHAPES", "Secret", "Shape", "field_secret", "find_secrets", "secret_values", "shapes_in"]
