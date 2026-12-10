"""Multi-provider inbound webhook signature verification helpers."""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Mapping

KEY_HEADER = "x-openprogram-key"
GITHUB_SIGNATURE_HEADER = "x-hub-signature-256"


def authorized_key_or_github(key: str, headers: Mapping[str, str], body: bytes) -> bool:
    """Return True when ``X-OpenProgram-Key`` or GitHub ``X-Hub-Signature-256`` matches ``key``."""
    if not key:
        return False
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    given = lowered.get(KEY_HEADER) or ""
    if given and hmac.compare_digest(given.encode(), key.encode()):
        return True
    signature = lowered.get(GITHUB_SIGNATURE_HEADER) or ""
    if signature.startswith("sha256="):
        expected = "sha256=" + hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature.encode(), expected.encode())
    return False


def verify_provider_signature(
    source: str,
    secret: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    now: float | None = None,
    replay_window_s: float = 300.0,
) -> tuple[bool, str | None]:
    """Verify webhook signatures across ``github``, ``github_app``, ``gitlab``, ``slack``, ``linear``, or ``openprogram``."""
    if not secret:
        return False, "missing webhook secret"
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    src = str(source or "openprogram").strip().lower()

    if src == "openprogram":
        ts_raw = lowered.get("x-openprogram-timestamp") or ""
        sig = lowered.get("x-openprogram-signature-256") or ""
        if sig:
            try:
                ts_val = float(ts_raw)
            except ValueError:
                return False, "missing or invalid openprogram timestamp"
            cur = time.time() if now is None else float(now)
            if abs(cur - ts_val) > replay_window_s:
                return False, "openprogram timestamp outside replay window"
            basestring = f"{ts_raw}.".encode("utf-8") + body
            expected = "sha256=" + hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
            if hmac.compare_digest(sig.encode("utf-8"), expected.encode("utf-8")):
                return True, None
            return False, "invalid openprogram signature"
        if authorized_key_or_github(secret, lowered, body):
            return True, None
        return False, "invalid signature"

    if src == "github_app":
        signature = lowered.get(GITHUB_SIGNATURE_HEADER) or ""
        if signature.startswith("sha256="):
            expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            if hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8")):
                return True, None
        return False, "invalid github_app signature"

    if src == "gitlab":
        token = lowered.get("x-gitlab-token") or ""
        if token and hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
            return True, None
        return False, "invalid gitlab token"

    if src in {"github", "generic"}:
        if authorized_key_or_github(secret, lowered, body):
            return True, None
        return False, "invalid signature"

    if src == "slack":
        ts_raw = lowered.get("x-slack-request-timestamp") or ""
        sig = lowered.get("x-slack-signature") or ""
        try:
            ts_val = float(ts_raw)
        except ValueError:
            return False, "missing or invalid slack timestamp"
        cur = time.time() if now is None else float(now)
        if abs(cur - ts_val) > replay_window_s:
            return False, "slack timestamp outside replay window"
        basestring = b"v0:" + ts_raw.encode("utf-8") + b":" + body
        expected = "v0=" + hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig.encode("utf-8"), expected.encode("utf-8")):
            return True, None
        return False, "invalid slack signature"

    if src == "linear":
        sig = lowered.get("linear-signature") or ""
        if sig.startswith("sha256="):
            sig = sig[7:]
        expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        if sig and hmac.compare_digest(sig.lower().encode("utf-8"), expected.lower().encode("utf-8")):
            return True, None
        return False, "invalid linear signature"

    return False, f"unsupported webhook source: {source!r}"


__all__ = [
    "GITHUB_SIGNATURE_HEADER",
    "KEY_HEADER",
    "authorized_key_or_github",
    "verify_provider_signature",
]
