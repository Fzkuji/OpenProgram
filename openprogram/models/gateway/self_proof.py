"""Is the gateway at an address this OpenProgram's, or another one's?

After yetone/magpie ``internal/gateway/selfproof.go`` and the probe of
``internal/agent/reach.go`` (``magpieProbe``, ``selfAsk``,
``answersAsMagpie``, ``magpieAt``, ``magpieAsked``; MIT License, Copyright
(c) yetone). Every OpenProgram's gateway info (``GET /gateway/openai/v1``)
names itself ``openprogram``, so a reverse proxy in front of this gateway and
an OpenProgram on a server of the user's answer the same. A probe asks the info with
``?self=<nonce>`` and this gateway answers ``self``: HMAC-SHA256 of the nonce
under a secret made once in the gateway's state folder, so every process of
this profile answers alike. The secret never leaves it: another
OpenProgram can't answer for this one, nor can a relay that echoes what it
is sent.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from openprogram.host._platform.filesystem import publish_new_file

#: The query parameter a probe's nonce goes in. A query, not a header: a
#: cache in front of a proxy keys on it.
PARAM = "self"
#: The longest nonce answered.
NONCE_MAX = 128
#: The gateway's own name in its info.
NAME = "openprogram"
#: How long a probe's answer is taken as it is (magpie ``reachAge``).
AGE = 20.0

_secret_lock = threading.Lock()
_secret: tuple[str, Optional[bytes]] = ("", None)


def secret_path() -> Path:
    from .keys import gateway_dir
    return gateway_dir() / "self-secret"


def _read(path: Path) -> Optional[bytes]:
    try:
        key = bytes.fromhex(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return key if len(key) == 32 else None


def secret() -> Optional[bytes]:
    """This gateway's secret, made the first time it is asked for: written to
    a file of its own and then published, so two processes making it at
    once agree on the one that got there first. ``None`` when it can't be
    read or made, which proves nothing."""
    global _secret
    path = secret_path()
    with _secret_lock:
        if _secret[0] == str(path) and _secret[1] is not None:
            return _secret[1]
        key = _read(path)
        if key is None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.parent / f".self-secret-{secrets.token_hex(8)}"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(secrets.token_bytes(32).hex() + "\n")
                try:
                    publish_new_file(tmp, path)  # fails when another got there first
                except OSError:
                    pass
                finally:
                    tmp.unlink(missing_ok=True)
            except OSError:
                return None
            key = _read(path)
            if key is None:
                return None
        _secret = (str(path), key)
        return key


def proof(nonce: str) -> str:
    """What this gateway answers a probe's nonce with; ``""`` with no secret
    to answer with, or no nonce."""
    key = secret()
    if key is None or not nonce:
        return ""
    return hmac.new(key, nonce.encode("utf-8"), hashlib.sha256).hexdigest()


def is_proof(nonce: str, answer: Any) -> bool:
    """``answer`` is this gateway's answer to ``nonce``."""
    want = proof(nonce)
    return bool(want) and isinstance(answer, str) and hmac.compare_digest(want, answer)


def answer(info: dict[str, Any], nonce: Optional[str]) -> dict[str, Any]:
    """The gateway's info with its proof for ``nonce`` (the ``self`` query
    parameter), for the route that serves the info: told to anyone, as it
    proves nothing to one without the secret."""
    if nonce and len(nonce) <= NONCE_MAX:
        found = proof(nonce)
        if found:
            return {**info, PARAM: found}
    return info


def ask(info_url: str) -> tuple[str, str]:
    """The URL of the info at ``info_url`` asking whether it is this
    gateway, and the nonce asked with (magpie ``selfAsk``)."""
    nonce = secrets.token_hex(16)
    sep = "&" if urlparse(info_url).query else "?"
    return f"{info_url.rstrip('/')}{sep}{PARAM}={nonce}", nonce


def answers_as_self(status: int, body: Any, nonce: str) -> bool:
    """A reply to :func:`ask` is this gateway's info: 200, named
    ``openprogram``, with this gateway's proof for ``nonce``. Another
    OpenProgram, or one from before the proof, names itself without it."""
    if status != 200:
        return False
    if isinstance(body, (bytes, str)):
        try:
            body = json.loads(body)
        except ValueError:
            return False
    return isinstance(body, dict) and body.get("name") == NAME and is_proof(nonce, body.get(PARAM))


def on_another_machine(base: str) -> bool:
    """``base`` is an http(s) address on a host that isn't this computer."""
    try:
        u = urlparse(base)
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    host = u.hostname
    if host == "localhost":
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not ip.is_loopback and not ip.is_unspecified


def _probe(base: str, path: str) -> bool:
    """``base`` (an address cut off before the gateway's own path ``path``)
    answers as this gateway: ``GET base+path?self=<nonce>``. One on this
    computer is asked as a local app's API is, one elsewhere under the
    outbound policy of a configured provider's address."""
    url, nonce = ask(base.rstrip("/") + path)
    if not on_another_machine(base):
        from .agents import local_api
        try:
            body = local_api.request("GET", url, timeout=3.0)
        except (local_api.NotRunning, local_api.ApiError):
            return False
        return answers_as_self(200, body, nonce)
    try:
        from openprogram.host.security.safe_http import safe_client
        from openprogram.host.security.url_policy import normalize_origin
        with safe_client("provider.configured_api", configured_origin=normalize_origin(base),
                         timeout=3.0, overall_timeout=5.0) as client:
            reply = client.get(url)
        return answers_as_self(reply.status_code, reply.content, nonce)
    except Exception:  # noqa: BLE001 - refused by policy, unreachable or not JSON: not this gateway
        return False


#: Asks ``(base, path)`` whether it is this gateway; tests stand in an answer.
probe: Callable[[str, str], bool] = _probe

_lock = threading.Lock()
_answers: dict[str, tuple[float, bool, bool]] = {}  # base+path -> (at, ok, busy)


def at(base: str, path: str) -> tuple[bool, bool]:
    """Whether ``base`` answers as this gateway, and whether that is known
    yet: the last probe's answer, a new one started in the background when
    it is older than :data:`AGE`, never waited for (magpie ``magpieAt``)."""
    name = base.rstrip("/") + path
    with _lock:
        when, ok, busy = _answers.get(name, (0.0, False, False))
        if not busy and time.monotonic() - when > AGE:
            _answers[name] = (when, ok, True)

            def run() -> None:
                said = probe(base, path)
                with _lock:
                    _answers[name] = (time.monotonic(), said, False)
            threading.Thread(target=run, name="gateway-self-proof", daemon=True).start()
    return ok, when > 0


def asked(base: str, path: str) -> None:
    """:func:`at` waited for, for a write (magpie ``magpieAsked``): ``base``,
    not asked yet, is asked now, so what the write reads after is the
    answer there. One answered before, at any age, is what it goes by."""
    name = base.rstrip("/") + path
    with _lock:
        when = _answers.get(name, (0.0, False, False))[0]
    if when > 0:
        return
    said = probe(base, path)
    with _lock:
        _answers[name] = (time.monotonic(), said, False)


def forget() -> None:
    """Forget every answer (tests)."""
    with _lock:
        _answers.clear()
