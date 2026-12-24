"""Fields of a page the person fills in through the protected form.

The driver (``tabs.Driver``) finds the fields the agent named and keeps their
elements while the form is open. What was typed goes into those elements and
nowhere else, and only while the page is still the document the person was
shown. From then on the driver knows the value, for one purpose: to keep it
out of what the agent reads of a page (:func:`redacted`), for
``KEPT_SECONDS`` and in this process's memory.

Everything here runs on the driver's owner thread. An exception of Playwright
quotes the text it was typing, so none of them is logged or passed on.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import re
import time
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

from .privacy import redact_password_values

_log = logging.getLogger(__name__)

#: How long a value is kept out of what the agent reads.
KEPT_SECONDS = 600.0
#: A shorter value also occurs in ordinary text ("42"), so it is only taken out of fields.
_WHOLE_TEXT_LENGTH = 4
#: A field's line in a page's outline: ``- textbox "Code" [ref=e5]: 4711``.
_FIELD_LINE = re.compile(r"^(\s*- (?:textbox|searchbox|spinbutton|combobox)\b.*?\]): (.+)$", re.MULTILINE)

_REF = re.compile(r"(\[ref=\w+\])")

_NOT_A_FIELD = {
    "not_a_field": "is not a text field",
    "read_only": "cannot be typed into: it is disabled or read-only",
}

# The text field an element is, labels or holds.
_RESOLVE = """(element) => {
    const field = (e) => e instanceof HTMLInputElement || e instanceof HTMLTextAreaElement;
    if (field(element)) return element;
    if (element.control && field(element.control)) return element.control;
    const held = Array.from(element.querySelectorAll('input:not([type=hidden]), textarea'));
    return held.length === 1 ? held[0] : null;
}"""

# What kind of field it is; never its value.
_DESCRIBE = """(e) => {
    const type = e instanceof HTMLTextAreaElement ? 'text' : (e.type || 'text').toLowerCase();
    if (!['text', 'password', 'tel', 'number', 'email', 'search', 'url'].includes(type)) return {why: 'not_a_field'};
    if (e.disabled || e.readOnly) return {why: 'read_only'};
    const text = (value) => (value || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
    const named = (e.getAttribute('aria-labelledby') || '').split(/\\s+/)
        .map((id) => id && document.getElementById(id)).filter(Boolean).map((node) => node.textContent).join(' ');
    const auto = (e.getAttribute('autocomplete') || '').toLowerCase();
    const digits = /numeric|decimal|tel/.test(e.inputMode || '') || type === 'tel' || type === 'number';
    return {
        label: text(e.getAttribute('aria-label')) || text(named) || text(e.labels && e.labels[0] && e.labels[0].textContent)
            || text(e.placeholder),
        name: text(e.name),
        kind: auto.includes('one-time-code') ? 'code' : type === 'password' ? (digits ? 'pin' : 'password')
            : auto.includes('password') ? 'password' : 'text',
        named: auto.includes('username') || type === 'email',
        limit: e.maxLength > 0 ? e.maxLength : 0,
    };
}"""

# A code split over fields of one character each: the ones that follow this one.
_BOXES = """(first) => {
    const boxes = (root) => Array.from(root.querySelectorAll('input'))
        .filter((e) => e.maxLength === 1 && !e.disabled && !e.readOnly && e.type !== 'hidden');
    let root = first.parentElement, found = [first];
    while (root) {
        found = boxes(root);
        if (found.length > 1 || root === first.form || root === document.body) break;
        root = root.parentElement;
    }
    return found.slice(Math.max(0, found.indexOf(first)));
}"""

# Dots instead of the text: also in a screenshot, and when the page offers to show the password.
_COVER = "(e) => { for (const one of [].concat(e)) one.style.setProperty('-webkit-text-security', 'disc', 'important'); }"
_HOLDS = "(e) => e.isConnected && Boolean(e.value)"


class FieldRefused(Exception):
    """``closes``: the page is not the one the person was asked about any more."""

    def __init__(self, code: str, message: str, *, closes: bool = False) -> None:
        super().__init__(message)
        self.code, self.closes = code, closes


@dataclass
class SecureFields:
    """The fields one open form fills in, as they were when it was shown."""

    tab: Any
    page: Any
    url: str
    documents: int
    elements: dict[str, Any]
    #: What the person is shown: ``site``, ``address``, ``title``, ``insecure``, ``local``,
    #: ``embedded_in`` and the fields.
    shown: dict[str, Any]


@dataclass
class Kept:
    """The values typed into the pages of one driver."""

    values: list[tuple[str, float]] = field(default_factory=list)
    #: Fields that may still hold one, with the id of their tab.
    fields: list[tuple[str, Any]] = field(default_factory=list)
    split_until: float = 0.0

    def live(self) -> list[str]:
        now = time.monotonic()
        self.values = [(value, until) for value, until in self.values if until > now]
        return [value for value, _ in self.values]


def without_fragment(url: str) -> str:
    return url.split("#", 1)[0]


def open_fields(tab: Any, page: Any, documents: int, located: list[tuple[str, str, Any, str]]) -> SecureFields:
    """The form for ``located``: ``(name, the agent's label, locator, how the agent named it)``.

    The page's own label goes first: the agent's words must not make one field look like another."""
    from openprogram.runtime.permissions.approvals.secure_input import secret_kind

    elements, rows, frames = {}, [], set()
    for name, label, locator, called in located:
        handle = locator.element_handle()
        element = handle.evaluate_handle(_RESOLVE).as_element() if handle is not None else None
        found = element.evaluate(_DESCRIBE) if element is not None else {"why": "not_a_field"}
        if found.get("why"):
            raise FieldRefused("not_a_field", f"{called} {_NOT_A_FIELD[found['why']]}")
        if any(element.evaluate("(a, b) => a === b", other) for other in elements.values()):
            raise FieldRefused("not_a_field", f"{called} is named twice")
        frame = element.owner_frame()
        while frame is not None and frame.url.startswith("about:") and frame.parent_frame is not None:
            frame = frame.parent_frame  # written by the page around it, and of the same site
        frames.add(frame.url if frame is not None else page.url)
        elements[name] = element
        shown, kind = found["label"] or label or found["name"], found["kind"]
        if kind == "text" and not found["named"]:
            # Pages also ask for codes and shown passwords in plain text fields.
            kind = secret_kind(f"{shown} {found['name'].replace('_', ' ')}") or kind
        rows.append({"name": name, "label": shown, "kind": kind,
                     **({"max_length": found["limit"]} if found["limit"] > 1 else {})})
    sites = {(urlsplit(url).scheme, urlsplit(url).netloc) for url in frames}
    if len(sites) != 1:
        raise FieldRefused("several_sites", "these fields belong to different websites; ask for each on its own")
    site = sites.pop()
    if site[0] not in ("http", "https") or not site[1]:
        raise FieldRefused("no_site", "this page is not a website, so the person cannot tell who would get what they "
                           "type; ask them to type it in the page themselves")
    whole = urlsplit(page.url)
    embedded = (whole.scheme, whole.netloc) != site
    return SecureFields(tab, page, without_fragment(page.url), documents, elements, {
        "site": site[1].rsplit("@", 1)[-1], "title": " ".join((page.title() or "").split())[:200],
        "address": _address(min(frames) if embedded else page.url),
        # Who changes the page around a frame can change what is typed there.
        "insecure": any(scheme == "http" and not _on_this_computer(host) for scheme, host in (site, whole[:2])),
        **({"local": True} if _on_this_computer(site[1]) else {}),
        **({"embedded_in": _address(page.url)} if embedded else {}),
        "fields": rows,
    })


def _address(url: str) -> str:
    """``url`` without a name in front of its host, its query and its fragment."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}{parts.path}"[:500]


def _on_this_computer(netloc: str) -> bool:
    try:
        name = (urlsplit(f"//{netloc}").hostname or "").strip("[]")
    except ValueError:
        return False
    return name in ("localhost", "::1", "0.0.0.0") or name.startswith("127.") or name.endswith(".localhost")


def moved_on(form: SecureFields, page: Any, documents: int) -> str:
    """Why the form does not fit the page any more, or an empty string."""
    try:
        if page is not form.page or page.is_closed():
            return "the page was closed or loaded again"
        if documents != form.documents or without_fragment(page.url) != form.url:
            return "the page went to another address"
        if not all(element.evaluate("(e) => e.isConnected") for element in form.elements.values()):
            return "the page does not have this field any more"
    except Exception:  # noqa: BLE001 - its element or its document is gone
        return "the page went to another address"
    return ""


def fill(form: SecureFields, kept: Kept, page: Any, documents: int, values: dict[str, str]) -> None:
    """Put each value into its field, or raise :class:`FieldRefused`."""
    gone = moved_on(form, page, documents)
    if gone:
        raise FieldRefused("secure_input_moved_on", gone, closes=True)
    for row in form.shown["fields"]:
        if row.get("max_length") and len(values[row["name"]]) > row["max_length"]:
            raise FieldRefused("secure_input_too_long",
                               f"{row['label'] or 'the field'} takes at most {row['max_length']} characters")
    until = time.monotonic() + KEPT_SECONDS
    # Known before anything is typed, so no reading of the page comes in between.
    kept.values.extend((value, until) for value in values.values())
    for name, element in form.elements.items():
        value = values[name]
        try:
            _type(form, kept, page, name, element, value, until)
        except FieldRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - its text may contain the value
            if moved_on(form, page, documents) and element is list(form.elements.values())[-1]:
                return  # the page went on by itself once its last field was full
            _log.warning("a field did not take what the person typed: %s", type(exc).__name__)
            raise FieldRefused("secure_input_failed", "the page's field did not take it", closes=True) from None


def _type(form: SecureFields, kept: Kept, page: Any, name: str, element: Any, value: str, until: float) -> None:
    limit = element.evaluate("(e) => e.maxLength")
    if limit == 1 and len(value) > 1:
        boxes = element.evaluate_handle(_BOXES)
        count = boxes.evaluate("(all) => all.length")
        if len(value) > count:
            raise FieldRefused("secure_input_too_long", f"the page has {count} places for this code")
        kept.split_until = until
        fields = [boxes.evaluate_handle("(all, i) => all[i]", index).as_element() for index in range(count)]
        kept.fields.extend((form.tab.id, one) for one in fields)
        boxes.evaluate(_COVER)
        for one, sign in zip(fields, value):
            # Most pages move the focus on by themselves; a filled field stays as it is.
            one.fill(sign)
        return
    kept.fields.append((form.tab.id, element))
    element.evaluate(_COVER)
    element.fill(value)


def held(kept: Kept, tab_id: str) -> bool:
    """Whether a field of the tab still holds what the person typed."""
    left = []
    for owner, element in kept.fields:
        try:
            if element.evaluate(_HOLDS):
                left.append((owner, element))
        except Exception:  # noqa: BLE001 - the field went with its document
            continue
    kept.fields = left
    return any(owner == tab_id for owner, _ in left)


def redacted(kept: Kept, value: Any) -> Any:
    """``value`` without what the person typed through the form."""
    values = kept.live()
    if not values:
        return value
    long = [text for text in values if len(text) >= _WHOLE_TEXT_LENGTH]
    short = {text for text in values if len(text) < _WHOLE_TEXT_LENGTH}
    split = time.monotonic() < kept.split_until

    def in_field(match: re.Match) -> str:
        shown = match.group(2).strip().strip('"')
        return f"{match.group(1)}: [redacted]" if shown in short or (split and len(shown) == 1) else match.group(0)

    def clean(item: Any) -> Any:
        if isinstance(item, str):
            return _FIELD_LINE.sub(in_field, item) if short or split else item
        if isinstance(item, dict):
            return {key: clean(one) for key, one in item.items()}
        if isinstance(item, list):
            return [clean(one) for one in item]
        return item

    return clean(_without(value, long) if long else value)


def _without(value: Any, secrets: list[str]) -> Any:
    """``value`` with ``secrets`` replaced, also as an address spells them. The refs of an outline stay:
    a code of four digits also occurs in ``e1234``."""
    spelled = list(dict.fromkeys(form for text in secrets for form in (
        text, quote(text, safe=""), quote_plus(text), quote(text, safe="!'()*~"))))
    if isinstance(value, str):
        if "[ref=" not in value or any("[ref=" in text for text in secrets):
            return redact_password_values(value, spelled)
        return "".join(part if number % 2 else redact_password_values(part, spelled)
                       for number, part in enumerate(_REF.split(value)))
    if isinstance(value, dict):
        return {key: _without(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_without(item, secrets) for item in value]
    return value


__all__ = ["FieldRefused", "Kept", "SecureFields", "fill", "held", "moved_on", "open_fields", "redacted"]
