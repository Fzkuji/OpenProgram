"""The owner's rules per website, applied to a browser target's steps.

The rules and what they mean are the permission layer's
(``openprogram.runtime.permissions.site_rules``). This module says which
addresses a call touches (``planned``), for the decision made before the
call runs, and checks the page each step finds (``before``, ``after``),
where a click, a redirect or the user may have moved the tab since.

With no rule set, ``Call.sites`` is None and nothing here runs.

Design: docs/reference/design/integrations/computer-use/machines-and-targets.html
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from openprogram.runtime.permissions.site_rules import Gate, Site

from . import errors
from .actions import vocabulary
from .contract import Provider, Steps

# Steps that touch no page: the list of tabs, closing one, recording a pane.
NO_PAGE = frozenset({"list_tabs", "close_tab", "list_panes", "start_video_recording", "stop_video_recording"})
# Steps whose page is the one their ``url`` names, whatever the tab shows before.
OPENS = frozenset({"create_tab", "navigate"})
# Steps that leave the page the tab shows for one that is known only afterwards.
_LEAVES = frozenset({"back", "forward"})
_WITHHELD = "nothing of the page is shown"


def planned(provider: Provider, subject: dict, steps: Steps, code: bool, conversation: str,
            agent: str) -> tuple[Site, ...]:
    """The addresses a call opens, reads or acts on, as far as they are known before it runs.

    A step after a click may be on another page, code decides as it runs and
    an upload is approved alone: each adds an empty address, so an allow rule
    for one site never covers them.
    """
    if provider.family != "browser":
        return ()
    default = str(subject.get("tab") or "").strip()
    shown: dict[str, Site] = {}
    found: list[Site] = []

    def page(tab: str) -> Site:
        if tab not in shown:
            shown[tab] = provider.page_address(tab, conversation, agent)
        return shown[tab]

    for action, step in steps:
        if action in NO_PAGE:
            continue
        tab = str(step.get("tab") or default).strip()
        if action in OPENS:
            tab = default if action == "create_tab" else tab
            site = after_step = Site(str(step.get("url") or ""))
        else:
            site = page(tab)
            after_step = site if action in vocabulary.READS else Site("")
        found.append(site)
        if action == "upload_file":
            found.append(Site(""))
        shown[tab] = shown[""] = after_step
    if code:
        found += [page(default), Site("")]
    return tuple(found)


def before(gate: Gate, action: str, args: dict, page: Callable[[bool], tuple[str, str]]) -> None:
    """Refuse a step whose page the rules keep it from; nothing of it was sent.

    ``page`` gives the address and the kind of form the tab shows now; it is
    asked only for a step that works on that page.
    """
    if action in NO_PAGE or action in _LEAVES:
        return
    url, form = (str(args.get("url") or ""), "") if action in OPENS else page(gate.reads_forms)
    refusal = gate.refusal(url, form)
    if refusal:
        raise errors.PermissionMissing(f"{refusal}. Nothing was sent.")


def after(gate: Gate, action: str, url: Any) -> None:
    """Withhold a result whose page the rules keep the agent from: the step led there."""
    if action in NO_PAGE or not url:
        return
    refusal = gate.refusal(url)
    if refusal:
        error = errors.PermissionMissing(f"{action} was done and the tab is now on another site; {_WITHHELD}: {refusal}.")
        error.sent = action not in vocabulary.READS
        raise error


__all__ = ["NO_PAGE", "OPENS", "after", "before", "planned"]
