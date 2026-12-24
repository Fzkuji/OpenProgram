"""What of a server's address and failures is shown.

An address, also one in a command's arguments, can carry a credential (user
information, a query value, a path segment that is one), and a failure's text
can repeat the address, a header or whatever the server sent. The status pages, the tool result and the logs get
the parts named here and nothing else of either.
"""
from __future__ import annotations

import contextlib
import os
import re
import socket
import ssl
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import unquote, unquote_plus, urlsplit, urlunsplit

from openprogram.host.security.url_policy import URLPolicyError, normalize_origin

if TYPE_CHECKING:
    from .config import MCPServerConfig

#: Stands for a hidden part of an address.
MASK = "***"
#: A server's own words in an error, at most.
_MAX_WORDS = 300
#: The first error number of Windows sockets.
_WINSOCK = 10000

#: Text that reads as a key, whatever characters it has (``bot123:AAE…``,
#: Base64 with a coded slash): long with digits, letters and digits in one
#: run, or very long without a separator. ``github-enterprise`` is none.
_KEY = re.compile(r"(?s)(?=.*\d).{20,}|(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9]{16,}|[^.-]{32,}")
_ADDRESS = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{0,31}://[^\s\"'<>]+")


def origin(url: str) -> str:
    try:
        return normalize_origin(url)
    except URLPolicyError as error:
        return error.safe_url


def shown_address(url: str) -> str:
    """``url`` with every part that can be a credential replaced by ``***``."""
    try:
        parts = urlsplit(url)
        host = parts.netloc.rpartition("@")
        netloc = f"{MASK}@{host[2]}" if host[1] else host[2]
    except ValueError:
        return origin(url)
    path = "/".join(MASK if _is_key(segment) else segment for segment in parts.path.split("/"))
    query = "&".join(
        f"{name}={MASK}" if equals and not _is_key(name) else MASK
        for name, equals, _ in (pair.partition("=") for pair in parts.query.split("&"))) if parts.query else ""
    shown = urlunsplit((parts.scheme, netloc, path, query, MASK if parts.fragment else ""))
    return shown if MASK in shown else url  # as written when nothing is hidden


def _is_key(text: str) -> bool:
    return _KEY.fullmatch(unquote(text)) is not None


def is_masked_address(url: object) -> bool:
    return isinstance(url, str) and MASK in url


def shown_argument(argument: str) -> str:
    """An argument of a local server's command, its addresses as ``shown_address``
    has them (``npx mcp-remote https://…``, a database's address)."""
    return _ADDRESS.sub(lambda match: shown_address(match.group()), argument)


def stored_command(submitted: list, stored: list[str]) -> list:
    """``submitted`` with the stored argument for each that is as it was shown.
    ``ValueError`` for a hidden part that stands for no stored one."""
    out = []
    for argument in submitted:
        if isinstance(argument, str) and any(MASK in found.group() for found in _ADDRESS.finditer(argument)):
            meant = {kept for kept in stored if shown_argument(kept) == argument}
            if len(meant) != 1:
                raise ValueError("a hidden part stands for no stored address")
            argument = meant.pop()
        out.append(argument)
    return out


def failure_text(config: "MCPServerConfig", exc: BaseException) -> str:
    """One line on a failure of a remote server: its status code or what the
    system said, and the origin. ``exc`` is the failure itself, no group."""
    reason = _reason(exc)
    if reason is None:
        return f"{type(exc).__name__}: {origin(config.url)}"
    return f"{_without_credentials(config, reason)} ({origin(config.url)})"


def status_detail(config: "MCPServerConfig", exc: BaseException) -> str:
    """The same for a status page, for every kind of server. A failure this
    module does not know is named by its type: its text can hold anything."""
    if config.is_remote:
        return failure_text(config, exc)
    from openprogram.host.sandbox import SandboxUnavailable

    if isinstance(exc, OSError) and exc.strerror:
        name = f": {exc.filename}" if isinstance(exc.filename, str) else ""
        return _without_credentials(config, f"{exc.strerror}{name}")
    reason = str(exc) if isinstance(exc, SandboxUnavailable) else _reason(exc)
    return type(exc).__name__ if reason is None else _without_credentials(config, reason)


#: The authorization server gives no client to a program that asks for one (RFC 7591).
NEEDS_OWN_CLIENT = "the server registers no clients by itself: enter a client ID registered with its maker"


def sign_in_detail(exc: BaseException) -> str | None:
    """The status code of a refused sign-in. The SDK puts it before the body."""
    from mcp.client.auth import OAuthRegistrationError

    if reason := getattr(exc, "shown_reason", None):
        return reason
    if isinstance(exc, OAuthRegistrationError):
        answered = re.match(r"Registration failed: (\d{3})", str(exc)[:200])
        busy = answered is not None and (answered[1] == "429" or answered[1] >= "500")
        return http_status(int(answered[1])) if busy else NEEDS_OWN_CLIENT
    code = re.search(r"\((\d{3})\)", str(exc)[:200])
    return http_status(int(code.group(1))) if code else None


def http_status(code: int) -> str:
    try:
        # The standard phrase: the one in the answer is the server's to write.
        return f"HTTP {code} {HTTPStatus(code).phrase}"
    except ValueError:
        return f"HTTP {code}"


def _reason(exc: BaseException) -> str | None:
    import httpx
    from mcp.shared.exceptions import McpError

    if isinstance(exc, McpError):
        if (exc.error.code, exc.error.message) == (32600, "Session terminated"):
            return http_status(404)  # how the SDK reports it
        # What the server answered to this request, as the tool result of a
        # failed call is.
        return f"MCP error {exc.error.code}: {exc.error.message}"
    status = getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "status_code", None)
    if isinstance(status, int):
        return http_status(status)
    if isinstance(exc, URLPolicyError):
        return f"address refused by policy: {exc.reason}"
    if isinstance(exc, httpx.ConnectTimeout):
        return "no connection in time"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "no answer in time"
    if isinstance(exc, httpx.RemoteProtocolError):
        return "the server ended the connection or sent no valid HTTP"
    if isinstance(exc, (httpx.TransportError, OSError)):
        return _system_words(exc)
    return getattr(exc, "shown_reason", None)


def _system_words(exc: BaseException) -> str | None:
    """What the operating system or TLS said, behind the errors of the HTTP stack."""
    seen: set[int] = set()
    waiting = [exc]
    while waiting and len(seen) < 32:
        error = waiting.pop(0)
        if id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, ssl.SSLCertVerificationError):
            return f"TLS certificate refused: {error.verify_message}"
        if isinstance(error, ssl.SSLError):
            return f"TLS failed: {error.reason or 'handshake'}"
        if isinstance(error, socket.gaierror):
            return "host name not found"
        if isinstance(error, OSError) and (words := _error_words(error)):
            return words
        if isinstance(error, BaseExceptionGroup):
            waiting.extend(error.exceptions)
        waiting.extend(e for e in (error.__cause__, error.__context__) if e is not None)
    return None


def _error_words(error: OSError) -> str | None:
    """The system's text for the error's number. ``strerror`` can name an address."""
    if os.name == "nt" and (code := getattr(error, "winerror", None) or error.errno or 0):
        if getattr(error, "winerror", None) or code >= _WINSOCK:
            # The errno beside a Windows error can be a mere EINVAL, and the C
            # library has no text for the numbers of Windows sockets.
            import ctypes

            return ctypes.FormatError(code).strip().rstrip(".")
    return os.strerror(error.errno) if error.errno and error.errno > 0 else None


def _without_credentials(config: "MCPServerConfig", words: str) -> str:
    """``words`` in one bounded line, without what this server was given."""
    from openprogram.models.auth.redaction import redact_text

    # Cut before the search and after it: a credential cut in half is not found.
    words = " ".join(words[:8 * _MAX_WORDS].split())
    for secret in sorted(_credentials(config), key=len, reverse=True):
        words = words.replace(secret, MASK)
    words = redact_text(_ADDRESS.sub(lambda match: origin(match.group()), words))
    words = "".join(char for char in words if char.isprintable())
    return words if len(words) <= _MAX_WORDS else words[:_MAX_WORDS] + "…"


def _credentials(config: "MCPServerConfig") -> set[str]:
    values = [*config.env.values(), *config.headers.values(), config.bearer_token or ""]
    if config.oauth is not None:
        values.append(config.oauth.client_secret or "")
    # "Authorization: Bearer x": the server may repeat x alone.
    values += [value.rpartition(" ")[2] for value in values]
    for address in (config.url, *(found.group() for part in config.command for found in _ADDRESS.finditer(part))):
        with contextlib.suppress(ValueError):
            parts = urlsplit(address)
            coded = [pair.partition("=")[2] or pair for pair in parts.query.split("&")]
            coded += [parts.username or "", parts.password or ""]
            coded += [part for part in parts.path.split("/") if _is_key(part)]
            # The server may repeat a value as it was sent or as it reads it.
            values += [*coded, *map(unquote, coded), *map(unquote_plus, coded)]
    # A short value ("1", "true") is no credential and stands in ordinary words.
    return {value for value in values if len(value) >= 6}


__all__ = ["MASK", "failure_text", "http_status", "is_masked_address", "origin", "shown_address",
           "shown_argument", "sign_in_detail", "status_detail", "stored_command"]
