"""When this start's first page has what it asked for.

Background warm-up (provider SDK imports, harness scans, update checks)
used to begin a fixed 1.5 s after the Worker was ready, which is when a
window is fetching its files, opening its socket and loading its first
conversation: the warm-up's imports and scans took the interpreter from
those requests. It waits until a page has loaded its conversation list or
a conversation, then a short settle, and starts anyway after
``FALLBACK_SECONDS`` so a Worker nobody opens still warms. The Worker's own
loops wait the same way, for less time, and start before the warm-up.
"""
from __future__ import annotations

import threading
import time

#: The socket actions a page sends while it draws its first screen.
ACTIONS = frozenset({"list_sessions", "load_session"})
#: What a page reads before the services the Worker starts after binding
#: are up (``operations/worker/services_ready``): these are answered at
#: once, every other action waits for them, beside the connection, so that
#: one of those sent first does not hold these (``websocket_dispatch``). None
#: of them starts a turn, claims a Job or asks a provider.
BEFORE_SERVICES = frozenset({
    "framework_interface_register", "set_window_hidden", "list_sessions", "load_session",
    "get_running_sessions", "list_machines", "list_projects", "project_file_tree",
    "git_folder_status", "changes_since", "mark_session_read", "session_worktrees",
    "get_session_glance",
})
#: An action waits this long for those services, then runs anyway.
SERVICES_WAIT_SECONDS = 120.0
#: The Job runner starts this long after the port answers when no page comes.
#: Short: a chat sent meanwhile waits for it.
SERVICES_UNOPENED_SECONDS = 1.5
#: Left before it for the conversation a page opens once its list has arrived.
SERVICES_SETTLE_SECONDS = 0.5
#: Warm-up starts this long after a Worker nobody has opened became ready.
FALLBACK_SECONDS = 20.0
#: The Worker's own loops, which deliver notices and watch files, start this
#: long after a Worker nobody has opened became ready.
UNOPENED_SECONDS = 3.0
#: Left for the page's remaining first reads once its list has arrived.
SETTLE_SECONDS = 2.0
#: The same for warm-up: the Worker's own loops have made their first pass by then.
WARM_SETTLE_SECONDS = 4.0

SERVED_TOPIC = "first_page_served"
_served = threading.Event()


def mark() -> None:
    """A page's first-screen action has been answered."""
    if not _served.is_set():
        from openprogram.host._platform import changes

        _served.set()
        changes.signal(SERVED_TOPIC)


def served() -> bool:
    return _served.is_set()


def reset() -> None:
    """Forget the mark (tests)."""
    _served.clear()


def wait(timeout: float = FALLBACK_SECONDS, settle: float = SETTLE_SECONDS) -> bool:
    """Block until the first page is served and settled, or ``timeout``.

    Returns whether a page was served. For threads; the event loop uses
    :func:`served` with its own sleeps.
    """
    if not _served.wait(timeout):
        return False
    time.sleep(settle)
    return True
