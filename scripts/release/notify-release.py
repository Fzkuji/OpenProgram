#!/usr/bin/env python3
"""Deliver a release notification through the running local OpenProgram Worker.

Posts to ``POST /api/desktop/notices`` using the challenge-verified local owner
endpoint so OpenProgram's desktop App displays a native OpenProgram notification
instead of spawning Script Editor via ``osascript``. When the local Worker is
not running or unreachable, logs a single line and exits cleanly without
falling back to ``osascript``.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_TIMEOUT_SECONDS = 3.0


def _localized(en: str, zh: str) -> str | dict[str, str]:
    en_text = en.strip()
    zh_text = zh.strip()
    if zh_text and zh_text != en_text:
        return {"en": en_text or zh_text, "zh": zh_text}
    return en_text or zh_text


def send_release_notice(
    *,
    title: str,
    body: str,
    title_zh: str = "",
    body_zh: str = "",
    kind: str = "report",
    key: str = "",
    urgent: bool = True,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """Send a desktop notice via the running local OpenProgram Worker.

    Returns ``(delivered, detail)``. Never falls back to ``osascript``.
    """
    from openprogram.host.security.backend_endpoint import (
        OwnerAuthError,
        resolve_backend_endpoint,
    )
    from openprogram.interfaces.cli import worker_client

    payload = {
        "title": _localized(title, title_zh),
        "body": _localized(body, body_zh),
        "kind": kind,
        "key": key,
        "session_id": "",
        "urgent": urgent,
        "allow_script_fallback": False,
    }
    try:
        endpoint = resolve_backend_endpoint()
    except OwnerAuthError as exc:
        return False, f"local OpenProgram Worker unreachable ({exc}); logged only"
    except Exception as exc:  # noqa: BLE001 - release notification must never break release scripts
        return False, f"could not locate local OpenProgram Worker ({type(exc).__name__}: {exc}); logged only"

    try:
        status, reply = worker_client.request(
            endpoint,
            "POST",
            "/api/desktop/notices",
            payload,
            direct=True,
            exit_if_unreachable=False,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"failed posting notice to local OpenProgram Worker ({type(exc).__name__}: {exc}); logged only"

    if status != 200:
        detail = worker_client.problem(reply, f"HTTP {status}" if status else "connection failed")
        return False, f"local OpenProgram Worker refused notice ({detail}); logged only"
    if isinstance(reply, dict) and reply.get("desktop_connected") is False:
        return True, "posted to local OpenProgram Worker (desktop App not connected; no Script Editor fallback)"
    return True, "delivered via local OpenProgram Worker"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send a release notification via the local OpenProgram Worker.")
    parser.add_argument("--title", default="OpenProgram", help="Notification title (English or neutral).")
    parser.add_argument("--title-zh", default="", help="Optional Chinese title.")
    parser.add_argument("--body", required=True, help="Notification body (English or neutral).")
    parser.add_argument("--body-zh", default="", help="Optional Chinese body.")
    parser.add_argument(
        "--kind",
        default="report",
        choices=("attention", "replies", "failures", "report", "reminder"),
        help="Notice category.",
    )
    parser.add_argument("--key", default="", help="Optional deduplication key.")
    parser.add_argument("--non-urgent", action="store_true", help="Allow focused App windows to suppress the banner.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="HTTP request timeout in seconds.")
    args = parser.parse_args(argv)

    ok, detail = send_release_notice(
        title=args.title,
        title_zh=args.title_zh,
        body=args.body,
        body_zh=args.body_zh,
        kind=args.kind,
        key=args.key,
        urgent=not args.non_urgent,
        timeout=args.timeout,
    )
    if not ok:
        print(f"release notice skipped: {detail}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
