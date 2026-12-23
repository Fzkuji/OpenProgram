"""What each page loads up to its first screen, in bytes as another computer gets them.

Every file counts, also the shell a page imports after its HTML named its
scripts: the page is opened in a browser over the production export
(``apps/web/out``) with replayed replies, and each file it asks for counts as
the Worker sends it: its Brotli file, the page itself with gzip, any other file
as it is. What a page loads later,
when the browser is idle, is left out. ``first_screen`` in the budgets holds
the largest size of each page.

    python -m scripts.testing.perf first-screen
"""
from __future__ import annotations

import gzip
import json
import time
from pathlib import Path
from urllib.parse import urlparse

from . import budgets
from .replay import ORIGIN, Backend
from .scenarios import CHROMIUM_ARGS, VIEWPORT
from .world import SCALES, World

PHONE = {"viewport": {"width": 390, "height": 844}, "has_touch": True, "is_mobile": True}
#: name: (address, the browser)
PAGES = {
    "chat": ("/chat", {"viewport": VIEWPORT}),
    "history": ("/history", {"viewport": VIEWPORT}),
    "settings": ("/settings/general", {"viewport": VIEWPORT}),
    "agents": ("/agents", {"viewport": VIEWPORT}),
    "chat_on_phone": ("/chat", PHONE),
}
QUIET_SECONDS = 1.5
LIMIT_SECONDS = 60.0


class _Files(Backend):
    """The replayed backend, noting which files were asked for."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.asked: dict[Path, int] = {}
        self.last = time.monotonic()

    def _file(self, path: Path) -> tuple[bytes, str] | None:
        found = super()._file(path)
        if found and path not in self.asked:
            stored = path.with_name(path.name + ".br")
            if path.suffix == ".html":
                self.asked[path] = len(gzip.compress(found[0], 1))
            else:
                self.asked[path] = stored.stat().st_size if stored.is_file() else len(found[0])
            self.last = time.monotonic()
        return found


def _open(playwright, out: Path, address: str, options: dict) -> dict[Path, int]:
    backend = _Files(out, World(SCALES["N"]))
    browser = playwright.chromium.launch(headless=True, args=CHROMIUM_ARGS)
    try:
        context = browser.new_context(locale="en-US", timezone_id="UTC", color_scheme="light", **options)
        backend.install(context)
        # What waits for an idle browser comes after the first screen.
        context.add_init_script("window.requestIdleCallback = () => 0;")
        page = context.new_page()
        page.goto(ORIGIN + address)
        page.wait_for_function("() => document.body.innerText.trim().length > 0", timeout=30000)
        deadline = time.monotonic() + LIMIT_SECONDS
        while time.monotonic() - backend.last < QUIET_SECONDS and time.monotonic() < deadline:
            page.wait_for_timeout(100)
        assert urlparse(page.url).path != "/404", page.url
    finally:
        browser.close()
    return backend.asked


def measure(out: Path) -> dict[str, dict[str, int]]:
    from playwright.sync_api import sync_playwright

    sizes = {}
    with sync_playwright() as playwright:
        for name, (address, options) in PAGES.items():
            asked = _open(playwright, out, address, options)
            sizes[name] = {"files": len(asked), "bytes": sum(asked.values()), "code": sum(
                size for path, size in asked.items() if path.suffix in (".js", ".css", ".html"))}
    return sizes


def check(out: Path) -> tuple[bool, str]:
    """Whether every page keeps its limit, and one line that says so."""
    if not any((out / "_next" / "static").rglob("*.br")):
        return False, f"{out} has no compressed files; run npm run build"
    limits = budgets.load()["first_screen"]["bytes"]
    sizes = measure(out)
    over = [f"{name} loads {found['bytes']} bytes, limit {limits.get(name)}"
            for name, found in sizes.items() if found["bytes"] > limits.get(name, 0)]
    return not over, "; ".join(over) if over else json.dumps(sizes)
