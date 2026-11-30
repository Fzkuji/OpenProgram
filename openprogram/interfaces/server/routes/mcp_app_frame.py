"""The page an MCP App view runs in (``extensions/mcp/apps.py``).

A tool's ``ui://`` view is a whole HTML document from an outside MCP server.
The Web chat (``apps/web/lib/chat/mcp-apps``) mounts this page in an iframe
sandboxed without ``allow-same-origin``, so its origin is opaque: it cannot
read the App, its cookies or its storage, and it cannot navigate the App's
window. This page is the spec's sandbox proxy: it takes the view's HTML from
the chat, draws it in an inner ``srcdoc`` iframe, also sandboxed, and passes
JSON-RPC messages between the view and the chat, nothing else.

The view inherits this response's policy. It allows inline code and, beyond
that, only the origins the resource declared in ``_meta.ui.csp``, passed here
as ``?csp=`` and checked again (``apps.content_security_policy``): no network
request otherwise, no plugins, no forms.
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import Request
from fastapi.responses import Response

from openprogram.extensions.mcp.apps import content_security_policy

#: Nothing a view may ask the browser for: no camera, microphone, location,
#: screen, payment or USB device, no clipboard reads.
PERMISSIONS_POLICY = (
    "camera=(), microphone=(), geolocation=(), display-capture=(), "
    "payment=(), usb=(), clipboard-read=(), clipboard-write=()"
)

_PAGE = Path(__file__).with_name("mcp-app-frame.html")
_MAX_QUERY = 8192


def declared_csp(raw: str | None) -> dict:
    """The ``?csp=`` parameter as the domain lists it names; anything else is ignored."""
    if not raw or len(raw) > _MAX_QUERY:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def register(app) -> None:
    @app.get("/mcp-app-frame")
    async def mcp_app_frame(request: Request):
        policy = content_security_policy(declared_csp(request.query_params.get("csp")))
        return Response(
            _PAGE.read_bytes(),
            media_type="text/html",
            headers={
                "Content-Security-Policy": policy,
                "Permissions-Policy": PERMISSIONS_POLICY,
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "no-store",
            },
        )
