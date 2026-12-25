"""The ``browser`` service: everything of the built-in browser the core reaches.

The application's ``setup`` provides one :class:`BrowserService` as the
service ``browser``. The core never imports the application; it looks the
service up (``openprogram.programs._host.services.lookup("browser")``) and runs
without a browser when the lookup returns ``None``.

Members:

- ``pages``: the page-resource module (``BrowserResourceStore``, the
  per-conversation projections, resource control, human page input).
- ``tabs``: the tab driver behind ``computer_use(type="browser")``
  (``ACTIONS``, ``driver()``, ``batch()``).
- ``open_tab(url)``: open a web tab for the running conversation.
- ``authorized_page(arguments, window_id)``: the App tab an interface
  command names, checked against the App, for a native presentation command.
- ``open_fields(tab, fields, agent)``: the fields of a tab the person fills in
  through the protected form (``approvals/secure_input.py``).
- ``extension``: the user's own browsers, behind
  ``computer_use(type="browser", app=...)`` (``connect``,
  ``installed_browsers``, ``status``, ``label``, ``engine``, ``Unavailable``,
  ``Lost``).
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Mapping

from . import extension, pages, tabs


def _session() -> str:
    from openprogram.runtime.execution.run_control import get_current_session_id
    return get_current_session_id() or ""


def _site_refusal(*urls: Any) -> str:
    """Why the owner's rules per website keep these addresses from the running conversation, or an empty string."""
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions import site_rules
    gate = site_rules.gates("computer_use", _session(), get_turn_request())(())
    return next(filter(None, (gate.refusal(url) for url in urls)), "") if gate is not None else ""


def open_tab(url: str) -> dict[str, Any]:
    """Open ``url`` in a background tab of the App, as ``create_tab`` of the browser target does."""
    from openprogram.host.resources.providers.builtin import _require_tool

    _require_tool("computer_use")
    refused = _site_refusal(url)
    if refused:
        return {"ok": False, "reason_code": "site_rule", "error": refused}
    return tabs.driver().run("create_tab", {"url": url}, _session())


@contextmanager
def authorized_page(arguments: Mapping[str, Any], window_id: str):
    """The App tab an interface command acts on, as the App knows it now.

    ``arguments.tab`` names it by its id from the browser target's ``list_tabs``
    (omitted: the tab this conversation used last); the command's first
    argument is that tab and is sent as the App's own tab id.
    """
    from openprogram.host.processes import current_owner
    from openprogram.host.resources import desktop_link
    from openprogram.host.resources.providers.builtin import _require_tool

    # Acting on a web tab is the screen tool's; a turn that may not use it may not do it this way either.
    _require_tool("computer_use")
    try:
        tab = tabs.driver().tab(arguments.get("tab"), _session())
    except tabs.BrowserError as exc:
        raise ValueError(str(exc)) from exc
    descriptor = desktop_link.binding_page_descriptor(tab.binding_id) if tab.binding_id else {}
    args = arguments.get("arguments") or []
    if not args or args[0] not in (tab.id, tab.tab_id):
        raise ValueError("the command's first argument is the tab: its id from computer_use's list_tabs")
    if (descriptor.get("tab_id") != tab.tab_id or (window_id and descriptor.get("window_id") != window_id)
            or not desktop_link.request_bound_tab(tab.binding_id).get("ok")):
        raise ValueError("page_context_stale")
    refused = _site_refusal(tabs.driver().address(tab.id, _session())[0],
                            *(value for value in args[1:] if isinstance(value, str) and "://" in value))
    if refused:
        raise ValueError(refused)
    session_id, _, _ = current_owner()
    yield {**descriptor, "session_id": session_id}


def open_fields(tab: Any, fields: list[dict[str, str]], agent: str):
    """The text fields of an App tab the person fills in through the protected form
    (``secure_fields.py``); ``ValueError`` when the running turn may not use that page."""
    from openprogram.host.resources.providers.builtin import _require_tool

    # Which page the person is asked about is an act on it, as for the screen tool.
    _require_tool("computer_use")
    try:
        form = tabs.driver().open_fields(tab, fields, _session(), agent)
    except tabs.BrowserError as exc:
        from openprogram.programs.tools.computer_use.computer_use.providers.browser.built_in import render
        raise ValueError(render(exc.result())) from None
    refused = _site_refusal(form.url)
    if refused:
        tabs.driver().close_fields(form)
        raise ValueError(refused)
    return form


class BrowserService:
    """The built-in browser, as the core reaches it."""

    pages = pages
    tabs = tabs
    extension = extension

    open_tab = staticmethod(open_tab)
    open_fields = staticmethod(open_fields)
    authorized_page = staticmethod(authorized_page)


def get() -> BrowserService | None:
    """The provided ``browser`` service, or ``None`` while the browser is not enabled."""
    from openprogram.programs._host import services as _services
    return _services.lookup("browser")


#: What a caller reports when the browser application is not loaded.
NOT_ENABLED = "the browser is not enabled"
