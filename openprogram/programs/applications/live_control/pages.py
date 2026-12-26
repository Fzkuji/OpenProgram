"""Steps in OpenProgram's own browser: ``page open "URL"``, ``page click e12`` and the like.

They go to the page itself and not through the screen, so the page may lie
behind other windows or in a tab nobody looks at. Each line becomes one
``computer_use(type="browser")`` call of the conversation Live Control was
started in: its tabs, its Page access setting and the owner's rules per
website hold here as they do for the Agent. The tab it is on is its own, so
it and the conversation's Agent never move each other to another page. A page
it opens is shown to the user, in the App's window behind the bar.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import logging
import re
from typing import Any

from .commands import Command

_log = logging.getLogger(__name__)

# What the model reads of a page at a time; ``page more`` gives the next part of a longer one.
MAX_TEXT = 12_000
# The browser's hint for a tab a step opened, in the words of the tool and not of these lines.
_TITLE_HINT = re.compile(r'pass title="([^"\n]+)" to use it')
_KEYS = {"cmd": "super", "opt": "alt", "return": "Return", "escape": "Escape", "tab": "Tab",
         "page_up": "Page_Up", "page_down": "Page_Down", "backspace": "BackSpace", "delete": "Delete",
         "up": "Up", "down": "Down", "left": "Left", "right": "Right", "home": "Home", "end": "End"}


@dataclass(frozen=True)
class PageResult:
    ok: bool
    text: str


def step(args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The browser action and its arguments for a parsed ``page`` line."""
    op = args["op"]
    if op == "tabs":
        return "list_tabs", {"all": True}
    if op == "open":
        return "create_tab", {"url": args["url"], "visible": True}
    if op == "go":
        return "navigate", {"url": args["url"]}
    if op == "read":
        return "get_state", {"include": "tree", "full": True, **({"tab": args["tab"]} if args.get("tab") else {})}
    if op == "find":
        return "find", {"text": args["text"]}
    if op == "click":
        return "click", {"element": args["element"]}
    if op == "type":
        return "type_text", {"element": args["element"], "text": args["text"], "clear": True,
                             "submit": bool(args.get("submit"))}
    if op == "press":
        return "press_key", {"key": "+".join(_KEYS.get(key, key) for key in args["keys"])}
    if op == "scroll":
        return "scroll", {"direction": args["direction"]}
    if op == "close":
        return "close_tab", {"tab": args["tab"]}
    return op, {}  # back, forward, reload


class Pages:
    """The pages one Live Control session operates, as the conversation it was started in.

    ``window_id`` is the App window it was started from: a page opens there."""

    def __init__(self, conversation: str, window_id: str = "") -> None:
        self.conversation = conversation or "live-control"
        self.window_id = window_id
        # Who acts, for the browser: beside the conversation's own turns, with its own current tab.
        self._agent = f"{self.conversation}\nlive-control"
        self._tab = ""
        self._text, self._read = "", 0

    def run(self, cmd: Command) -> PageResult:
        """Carry out one line and give what the page answers. Not for the event loop."""
        if cmd.args["op"] == "more":
            if self._read >= len(self._text):
                return PageResult(False, "nothing more to read; page read reads the page again")
            return PageResult(True, self._part())
        action, args = step(cmd.args)
        remembered = ""
        if action not in ("list_tabs", "create_tab") and not args.get("tab"):
            remembered = self._tab = self._tab or self._front()
            if remembered:
                args["tab"] = remembered
        ok, text, data = self._call(action, args)
        if not ok:
            if remembered and self._known(remembered) is None:
                self._tab = ""  # it was closed: the next line takes the page in front
            return PageResult(False, self._begin(text))
        tab = str(data.get("tab") or "")
        if action == "close_tab":
            if tab == self._tab:
                self._tab = ""
        elif tab:
            self._tab = tab
        opened = [str(row.get("tab") or "") for row in data.get("opened") or []]
        if len(opened) == 1 and opened[0]:
            read, page, _ = self._call("get_state", {"include": "tree", "full": True, "tab": opened[0]})
            if read:
                self._tab = opened[0]
                text = f"this opened a new tab; you are on it now\n{page}"
                self._show(self._tab)
        elif action == "create_tab" and tab:
            self._show(tab)
        return PageResult(True, self._begin(_TITLE_HINT.sub(r"page read \1 goes to it", text)))

    def close(self) -> None:
        """The session is over: the browser forgets which tab it was on."""
        browser = _browser()
        if browser is not None:
            browser.tabs.forget(self._agent)

    # -- reading a long page in parts -------------------------------------------

    def _begin(self, text: str) -> str:
        self._text, self._read = text, 0
        return self._part()

    def _part(self) -> str:
        """The next part of what was read last, cut after a line where there is one."""
        start, end = self._read, self._read + MAX_TEXT
        if end >= len(self._text):
            self._read = len(self._text)
            return self._text[start:]
        end = self._text.rfind("\n", start + 1, end) + 1 or end
        self._read = end
        return self._text[start:end].rstrip("\n") + '\n(it goes on: page more reads the next part, page find "text" looks for a text)'

    # -- the browser ------------------------------------------------------------

    def _call(self, action: str, args: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        """One call of the tool as the conversation: whether it worked, its text and its data."""
        from openprogram.programs.tools.computer_use.computer_use import tool
        from openprogram.runtime.conversation import surface_context
        from openprogram.runtime.execution.run_control import reset_current_session_id, set_current_session_id

        browser = _browser()
        window = self._window() if action == "create_tab" else ""
        placed = surface_context.bind(surface_context.window_context(window)) if window else None
        token = set_current_session_id(self.conversation)
        try:
            with browser.tabs.apart(self._agent) if browser is not None else nullcontext():
                result = tool.run({"type": "browser", "action": action, "args": args}, self.conversation)
        finally:
            reset_current_session_id(token)
            if placed is not None:
                surface_context.reset(placed)
        data = result.json_data
        if isinstance(data, list):
            data = data[-1] if data else None
        return not result.is_error, str(result.text or ""), data if isinstance(data, dict) else {}

    def _front(self) -> str:
        """The page the user has in front, in the window Live Control was started from where it has one."""
        ok, _, data = self._call("list_tabs", {"all": True})
        rows = data.get("tabs") or [] if ok else []
        shown = [row for row in rows if row.get("focused")] or [row for row in rows if row.get("shown") == "visible"]
        here = [row for row in shown if getattr(self._known(row["tab"]), "window_id", "") == self.window_id]
        return next((str(row["tab"]) for row in here or shown), "")

    def _known(self, tab: str) -> Any:
        browser = _browser()
        return browser.tabs.driver().known(tab) if browser is not None and tab else None

    def _window(self) -> str:
        """The App window a page opens in: the one Live Control was started from, else the one of the page it is
        on, else the first; none while no App window is open."""
        from openprogram.host.resources import desktop_link

        there = [window for _, window, _ in desktop_link.registered_desktop_windows()]
        wanted = (self.window_id, getattr(self._known(self._tab), "window_id", ""), "main", *there)
        return next((window for window in wanted if window in there), "")

    def _show(self, tab: str) -> None:
        """Show the user a page that was opened; the step holds whether or not that works."""
        from openprogram.runtime.conversation import surface_context

        known = self._known(tab)
        if known is None:
            return
        try:
            shown = surface_context.show_page(known.window_id, known.tab_id, self.conversation)
            if not shown.get("ok"):
                _log.info("the page was opened but not shown: %s", shown.get("error") or shown.get("reason_code"))
        except Exception:  # noqa: BLE001 - the page is open and can be operated
            _log.warning("the page was opened but could not be shown", exc_info=True)


def _browser() -> Any:
    from openprogram.programs.tools.computer_use.computer_use.providers.browser import built_in
    return built_in.service()


__all__ = ["MAX_TEXT", "PageResult", "Pages", "step"]
