"""Removing secrets for good from text and structured values.

Two families of shapes, each used where it fits:

* :func:`remove_secret_values` walks dicts and lists: a key named like a
  secret (:data:`SECRET_FIELD_NAMES`, or ending in ``token``/``key``/
  ``secret``/``password``) loses its whole value, and strings lose bearer
  tokens, ``sk-`` keys and credentials carried in URLs. Provider
  recordings, exported transcripts and diagnostics bundles go through it.
* :func:`remove_secrets` replaces the high-precision shapes of
  :data:`SECRET_PATTERNS` and :data:`SECRET_ASSIGNMENT_PATTERNS` in free
  text: the same shapes request redaction swaps for placeholders
  (``models.providers.request_hygiene.redaction``), without keeping the value, for
  copies that must never hold it, such as an imported transcript.

Both live in the state layer because the store's import and export paths
need them as much as the provider layer above does.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import re
from typing import Any, Iterable, Iterator, Mapping

PLACEHOLDER = "[secret removed]"
_ACTIVE_RUNTIME_SECRETS: ContextVar[frozenset[str]] = ContextVar(
    "active_runtime_secrets", default=frozenset()
)


@contextmanager
def active_secret_redaction_scope(
    secrets: Iterable[str] | Mapping[str, str] | None,
) -> Iterator[None]:
    """Register active runtime secret plaintexts in the current context so scrubbers strip them."""
    if secrets is None:
        yield
        return
    values = secrets.values() if isinstance(secrets, Mapping) else secrets
    added = frozenset(
        s for s in values if isinstance(s, str) and len(s) >= 4
    )
    if not added:
        yield
        return
    token = _ACTIVE_RUNTIME_SECRETS.set(_ACTIVE_RUNTIME_SECRETS.get() | added)
    try:
        yield
    finally:
        _ACTIVE_RUNTIME_SECRETS.reset(token)


def _scrub_active_secrets(text: str, replacement: str = PLACEHOLDER) -> str:
    active = _ACTIVE_RUNTIME_SECRETS.get()
    if not active or not text:
        return text
    cleaned = text
    for secret in sorted(active, key=len, reverse=True):
        if secret in cleaned:
            cleaned = cleaned.replace(secret, replacement)
    return cleaned

# Field names whose value is a secret wherever it appears — request options,
# model headers, nested provider-specific dicts.
SECRET_FIELD_NAMES = frozenset({
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "id_token",
    "token",
    "cookie",
    "set-cookie",
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-goog-api-key",
    "api-key",
    "secret",
    "client_secret",
    "password",
    "session_key",
})
_SECRET_FIELD_SUFFIX = re.compile(r"(?:^|[-_])(?:token|key|secret|password)$", re.IGNORECASE)

# Secret-looking values that survive field-name matching, e.g. a bearer token
# pasted into a free-form string field or a URL query parameter.
_SECRET_VALUE_PATTERNS = (
    re.compile(r"(?i)\b(?:bearer|basic|bot|token|key)\s+[\w.:\-~+/]+=*"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)([?&](?:api[_-]?key|access[_-]?token|token)=)[^&\s]+"),
    re.compile(r"(?i)(https?://)[^/@\s:]*:[^/@\s]+@"),
)


def remove_secret_values(value: Any) -> Any:
    """Return ``value`` with every secret field and secret-looking string replaced.

    Recurses through dicts and lists. Dict keys are matched case-insensitively
    against :data:`SECRET_FIELD_NAMES`; matching keys lose their whole value.
    Remaining strings are scanned for bearer tokens, ``sk-`` keys and secrets
    carried in URL query parameters.
    """
    if isinstance(value, dict):
        return {
            key: PLACEHOLDER if is_secret_field_name(key)
            else remove_secret_values(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [remove_secret_values(item) for item in value]
    if isinstance(value, str):
        cleaned = _scrub_active_secrets(value)
        for pattern in _SECRET_VALUE_PATTERNS:
            cleaned = pattern.sub(
                lambda match: (
                    match.group(1) + PLACEHOLDER + "@"
                    if match.groups() and match.group(1).lower().startswith("http")
                    else match.group(1) + PLACEHOLDER
                    if match.groups()
                    else PLACEHOLDER
                ),
                cleaned,
            )
        return cleaned
    return value


def is_secret_field_name(value: Any) -> bool:
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", str(value)).lower()
    return name in SECRET_FIELD_NAMES or _SECRET_FIELD_SUFFIX.search(name) is not None


# High-precision shapes only: a false positive breaks the request it hides
# (a placeholder where a hash or id was needed), so generic long strings are
# not treated as secrets.
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
)
# ``Bearer <token>`` and ``password=…`` style assignments: only the value
# (group 1) is a secret.
SECRET_ASSIGNMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/\-]{20,}=*)"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret(?:[_-]?key)?|password|passwd|pwd|access[_-]?token"
        r"|auth[_-]?token|client[_-]?secret)\b[\"']?\s*[:=]\s*[\"']?([^\s\"',;]{8,})"
    ),
)


# Exact mandatory substrings aligned 1:1 with SECRET_PATTERNS so clean text
# skips regex scans completely via C-level Boyer-Moore substring checks.
_SECRET_PATTERN_NEEDLES: tuple[tuple[str, ...], ...] = (
    ("-----BEGIN ",),
    ("sk-ant-",),
    ("sk-",),
    ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"),
    ("github_pat_",),
    ("AKIA", "ASIA"),
    ("AIza",),
    ("xox",),
    ("eyJ",),
)
# Case-folded field keywords required by SECRET_ASSIGNMENT_PATTERNS[1] (secret
# also covers secret_key / client_secret).
_ASSIGNMENT_NEEDLES: tuple[str, ...] = (
    "api_key",
    "api-key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "pwd",
    "access_token",
    "access-token",
    "accesstoken",
    "auth_token",
    "auth-token",
    "authtoken",
)


def remove_secrets(text: str, replacement: str = "[secret removed]") -> str:
    """``text`` with every secret shape above replaced for good.

    The same high-precision shapes as a request, without a vault: for
    copies that must never hold the value (an imported transcript), where
    nothing will ask for it back. Emails are not secrets and stay."""
    if not text or len(text) < 12:
        return text
    text = _scrub_active_secrets(text, replacement)
    for pattern, needles in zip(SECRET_PATTERNS, _SECRET_PATTERN_NEEDLES):
        if any(needle in text for needle in needles):
            text = pattern.sub(replacement, text)
    folded = text.lower() if text.isascii() else text.casefold()
    if "bearer" in folded:
        text = SECRET_ASSIGNMENT_PATTERNS[0].sub(
            lambda m: _replace_group(m, replacement), text,
        )
    if (":" in text or "=" in text) and any(needle in folded for needle in _ASSIGNMENT_NEEDLES):
        text = SECRET_ASSIGNMENT_PATTERNS[1].sub(
            lambda m: _replace_group(m, replacement), text,
        )
    return text


def _replace_group(match: re.Match[str], replacement: str) -> str:
    """The match with only its value (group 1) replaced, by position."""
    start, end = match.span(1)
    base = match.start(0)
    whole = match.group(0)
    return whole[:start - base] + replacement + whole[end - base:]


_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]\d{3}[\s.\-]\d{4}(?!\w)")
_SSN_RE = re.compile(r"\b(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
_IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


@dataclass(frozen=True)
class PIIRedactionPolicy:
    """Configurable redaction rules for PII and secret scrubbing."""

    redact_emails: bool = True
    redact_phones: bool = True
    redact_ssn: bool = True
    redact_credit_cards: bool = True
    redact_ipv4: bool = True
    redact_jwts: bool = True
    redact_secrets: bool = True


class PIIRedactor:
    """Scrub structured dicts/lists and raw strings according to ``PIIRedactionPolicy``."""

    def __init__(self, policy: PIIRedactionPolicy | None = None) -> None:
        self.policy = policy or PIIRedactionPolicy()

    def redact_text(self, text: str) -> str:
        if not text or not isinstance(text, str):
            return text
        cleaned = text
        pol = self.policy
        if pol.redact_jwts:
            cleaned = _JWT_RE.sub("[jwt redacted]", cleaned)
        if pol.redact_secrets:
            cleaned = remove_secrets(cleaned)
        if pol.redact_emails:
            cleaned = _EMAIL_RE.sub("[email redacted]", cleaned)
        if pol.redact_ssn:
            cleaned = _SSN_RE.sub("[ssn redacted]", cleaned)
        if pol.redact_credit_cards:
            cleaned = _CARD_RE.sub(
                lambda m: "[card redacted]"
                if _luhn_valid(re.sub(r"\D", "", m.group(0)))
                else m.group(0),
                cleaned,
            )
        if pol.redact_phones:
            cleaned = _PHONE_RE.sub("[phone redacted]", cleaned)
        if pol.redact_ipv4:
            cleaned = _IPV4_RE.sub("[ip redacted]", cleaned)
        return cleaned

    def redact(self, value: Any) -> Any:
        if isinstance(value, dict):
            scrub = self.policy.redact_secrets
            return {
                k: PLACEHOLDER if (scrub and is_secret_field_name(k)) else self.redact(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self.redact(item) for item in value]
        if isinstance(value, tuple):
            return [self.redact(item) for item in value]
        if isinstance(value, str):
            cleaned = self.redact_text(value)
            if self.policy.redact_secrets:
                cleaned = remove_secret_values(cleaned)
            return cleaned
        return value


def redact_pii_and_secrets(
    value: Any,
    *,
    policy: PIIRedactionPolicy | None = None,
) -> Any:
    """Recursively redact PII (emails, phones, SSNs, Luhn cards, IPv4, JWTs) and secrets."""
    return PIIRedactor(policy=policy).redact(value)


__all__ = [
    "PLACEHOLDER",
    "PIIRedactionPolicy",
    "PIIRedactor",
    "SECRET_ASSIGNMENT_PATTERNS",
    "SECRET_FIELD_NAMES",
    "SECRET_PATTERNS",
    "active_secret_redaction_scope",
    "is_secret_field_name",
    "redact_pii_and_secrets",
    "remove_secret_values",
    "remove_secrets",
]
