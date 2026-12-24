"""``openprogram chat-link``: print a link that prepares a new conversation.

Opening the link writes the message into a new conversation's message box,
with its project and model chosen; the user reads and sends it. The page
applies the same limit and never sends or attaches anything for a link
(``apps/web/lib/chat/chat-link/new-chat-link.ts``).
"""
from __future__ import annotations

import sys
from urllib.parse import quote, urlencode

#: The longest message a link prepares, in characters, as the page has it (MAX_LINK_MESSAGE).
MAX_MESSAGE = 10_000
#: Windows browsers hand a program a longer address cut or not at all.
LONG_LINK = 2000


def chat_link(message: str = "", project: str = "", model: str = "", *, base: str = "openprogram://new") -> str:
    """The link; ``base`` is the App's address, or a page's for a browser."""
    asked = [(name, value) for name, value in (("message", message), ("project", project), ("model", model)) if value]
    if base.startswith("http"):
        asked.insert(0, ("new", "1"))
    return f"{base}?{urlencode(asked, quote_via=quote)}" if asked else base


def run(args) -> int:
    message = " ".join(args.message)
    if message == "-":
        message = sys.stdin.read()
    message = message.strip()
    if len(message) > MAX_MESSAGE:
        print(f"The message has {len(message):,} characters; a link prepares at most {MAX_MESSAGE:,}.", file=sys.stderr)
        return 2
    from openprogram.state.paths import get_active_profile
    # The development App has a scheme of its own.
    base = "openprogram-dev://new" if get_active_profile() == "dev" else "openprogram://new"
    if args.web:
        from openprogram.operations.worker.lifecycle import read_worker_port, resolve_worker_port
        base = f"http://127.0.0.1:{read_worker_port() or resolve_worker_port()}/chat"
    link = chat_link(message, args.project or "", args.model or "", base=base)
    print(link)
    if not args.web and len(link) > LONG_LINK:
        print(f"This link has {len(link):,} characters. On Windows a browser opens an App link only up to about "
              f"{LONG_LINK:,}; shorten the message, or use --web.", file=sys.stderr)
    return 0


__all__ = ["MAX_MESSAGE", "chat_link", "run"]
