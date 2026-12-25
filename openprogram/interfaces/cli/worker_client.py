"""JSON requests from CLI commands to the running worker."""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from typing import Any, Optional

from openprogram.host._platform.language import current, said, tr


def require_backend_endpoint():
    """Resolve the challenge-verified backend endpoint, or exit.

    The endpoint carries the owner token, so it is only produced after the
    listener proves, through the nonce/HMAC challenge, that it belongs to
    this profile (see ``backend_endpoint.resolve_backend_endpoint``).
    """
    from openprogram.host.security.backend_endpoint import (
        OwnerAuthError,
        resolve_backend_endpoint,
    )

    try:
        return resolve_backend_endpoint()
    except OwnerAuthError as exc:
        from openprogram.interfaces.cli import terminal

        terminal.say("failed", tr("OpenProgram is not running.", "OpenProgram 未运行。"), detail=said(exc), hint="openprogram restart", stream=sys.stderr)
        sys.exit(1)


def problem(payload: Any, fallback: str = "") -> str:
    """What a refusal of the Worker says, in this command's language where the answer has it."""
    if not isinstance(payload, dict):
        return str(payload or fallback)
    nested = payload.get("error")
    told = {**payload, **nested} if isinstance(nested, dict) else payload
    chinese = (told.get("message_zh") or told.get("error_zh")) if current() == "zh" else ""
    english = told.get("message") if isinstance(nested, dict) else nested or told.get("detail") or told.get("message")
    return str(chinese or english or fallback)


def request(endpoint, method: str, path: str,
            body: Optional[dict] = None, *, exit_if_unreachable: bool = True,
            timeout: float = 120.0, direct: bool = False) -> tuple[int, Any]:
    """Send one JSON request to ``endpoint``; return ``(status, payload)``.

    An HTTP error answers with its status and body; an unreachable
    worker exits with a message, or answers ``(0, None)`` when
    ``exit_if_unreachable`` is false (a command that can do without it).
    ``direct`` leaves out the header a proxy adds: a route for this computer
    alone refuses a request that carries one.
    """
    url = endpoint.base_url + path
    data: Optional[bytes] = None
    headers = {
        "Accept": "application/json",
        # What the Worker says to a person comes back in this command's language.
        "Accept-Language": current(),
        "Authorization": endpoint.authorization_header,
        "Host": endpoint.host,
    }
    if not direct:
        headers["X-Forwarded-Proto"] = endpoint.scheme
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "ndjson" in ctype or "text/plain" in ctype or "text/csv" in ctype:
                return resp.status, text
            if not text:
                return resp.status, None
            try:
                return resp.status, json.loads(text)
            except json.JSONDecodeError:
                return resp.status, text
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(text)
        except Exception:
            payload = {"detail": text}
        return e.code, payload
    except urllib.error.URLError as e:
        if not exit_if_unreachable:
            return 0, None
        print(tr(f"Error contacting worker at {url}: {e}", f"无法连接 {url} 上的 Worker：{e}"), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError):
        # A timeout or an unreadable answer; callers that must have the
        # worker keep seeing it as before.
        if not exit_if_unreachable:
            return 0, None
        raise
