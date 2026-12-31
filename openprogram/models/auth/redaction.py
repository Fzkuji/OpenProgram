"""Scrub credential-shaped values out of text and JSON-like data.

Used from every layer that writes text a person may read later: a model
credential helper's error (``models.auth``), a failed attempt's stored error
(``runtime.execution``) and the support bundle (``operations.diagnostics``),
so it lives with the credentials, the lowest of them.

Builds on :func:`openprogram.state.secrets.removal.remove_secret_values`,
the recursive scrubber the provider recorder already trusts, so the support
bundle, credential-helper errors and recordings cannot drift into
disagreeing about what counts as a secret. Two gaps in it matter here and
are closed locally:

* it matches dict keys *exactly* against ``SECRET_FIELD_NAMES``, so a
  config written as ``openai_api_key`` or ``github_token`` slips
  through unless the value happens to look like a key. Config files are
  exactly where such compound names live, so this module matches keys
  by substring as well.
* it takes whole tokens, and a log line often holds the start of one, so
  this module takes an issuer's prefix with ten more characters.
"""
from __future__ import annotations

import re
from typing import Any

from openprogram.state.secrets.removal import PLACEHOLDER, SECRET_FIELD_NAMES, remove_secret_values, remove_secrets_from_prose
from openprogram.state.secrets.shapes import SHAPES

# Substring-matched against a lowercased mapping key, to catch the
# compound names (``openai_api_key``, ``github_token``) that the
# recorder's exact-match set does not. Deliberately broad: a false
# positive costs a maintainer one question, a false negative posts a
# live credential to a bug tracker.
SENSITIVE_KEY_PARTS = tuple(SECRET_FIELD_NAMES) + (
    "credential", "passwd", "private_key", "signature", "session_id",
    "access_key", "auth",
)

# A token's issuer prefix with less behind it than a whole token has: a log
# line cuts a token off. The prefixes are the shared list's.
EXTRA_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:" + "|".join(sorted(
        {re.escape(needle) for shape in SHAPES for needle in shape.needles
         if len(needle) >= 3 and re.sub(r"[-_.]", "", needle).isalnum() and needle not in ("sk-", "xox")},
        key=len, reverse=True)) + r"|xox[a-z]-)[A-Za-z0-9_\-.]{10,}"),
)

# ``some_token: <opaque blob>`` in otherwise unstructured text, where
# there is no dict key to inspect because the line is a log message.
# The match starts at the sensitive word and its tail is bounded: an open
# run of name characters on either side makes a long token cost quadratic
# time, and whatever precedes the word is kept anyway.
_KEYED_VALUE_PATTERN = re.compile(
    r"(?i)((?:%s)[A-Za-z0-9_.-]{0,64}[\"']?\s*[:=]\s*[\"']?)"
    r"([A-Za-z0-9._~+/-]{8,}=*)"
    % "|".join(re.escape(part) for part in SENSITIVE_KEY_PARTS)
)
# Credentials in a URL of any scheme; the recorder's pattern covers http(s).
_URL_CREDENTIAL_PATTERN = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,31}://)[^/@\s:]*:[^/@\s]+@")
# A password is secret at any length, so this one has no minimum.
_PASSWORD_PATTERN = re.compile(
    r"(?i)((?:password|passwd|passphrase|pwd)[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s\"',;&]+)"
)
# Everything after a cookie header's name is secret, including ``name=value`` pairs.
_COOKIE_PATTERN = re.compile(r"(?i)(cookie[\"']?\s*[:=]\s*)[^\r\n]+")


def is_sensitive_key(key: str) -> bool:
    lowered = str(key).lower()
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)


def redact_text(text: str, *, prose: bool = False) -> str:
    """Scrub credential-shaped substrings out of free text.

    ``prose``: a sentence somebody reads, in which "key can" is no key and its value."""
    text = remove_secrets_from_prose(text) if prose else remove_secret_values(text)
    for pattern in EXTRA_VALUE_PATTERNS:
        text = pattern.sub(PLACEHOLDER, text)
    text = _URL_CREDENTIAL_PATTERN.sub(lambda m: m.group(1) + PLACEHOLDER + "@", text)
    for pattern in (_COOKIE_PATTERN, _PASSWORD_PATTERN, _KEYED_VALUE_PATTERN):
        text = pattern.sub(lambda m: m.group(1) + PLACEHOLDER, text)
    return text


def redact_value(value: Any) -> Any:
    """Recursively redact a JSON-like structure.

    A sensitive *key* redacts its whole subtree: an ``auth`` block has
    nothing inside worth keeping, and descending would risk emitting the
    parts that match no pattern.
    """
    if isinstance(value, dict):
        return {
            k: (PLACEHOLDER if is_sensitive_key(k) else redact_value(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return remove_secret_values(value)


__all__ = ["EXTRA_VALUE_PATTERNS", "SENSITIVE_KEY_PARTS", "is_sensitive_key", "redact_text", "redact_value"]
