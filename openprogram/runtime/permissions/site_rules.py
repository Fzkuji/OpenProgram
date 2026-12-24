"""The owner's rules per website: allow, ask or block.

A rule per website is an ordinary permission rule with a ``domain:`` pattern:
``computer_use(domain:example.com)`` in the ``allow``, ``ask`` or ``deny``
list covers that host and its subdomains, as ``web_fetch(domain:...)`` does.
What a call of a page tool touches is not in its arguments alone (a click
acts on the page a tab shows), so the tool's profile names the addresses
(``tool_profiles.ToolProfile.sites``) and a ``domain:`` rule is matched
against them:

- block and ask hold when any address of the call is on the site;
- allow holds when every address is. An address the tool cannot know before
  the call runs (an empty :class:`Site`) is on no site, so it is never allowed
  by one.

``computer_use.ask_on_sensitive_pages`` adds one more question: a sign-in or
payment page asks unless a rule allows its site. With no rule and the setting
off, which is how OpenProgram ships, nothing here decides anything.

"Allow this conversation" on the question of a site is an allow rule for that
site in the conversation's own layer. It answers the ask rules of the other
layers for this conversation; a block rule still wins.

The decision runs before the call and sees the address a tab last had. Where
the call runs, :class:`Gate` checks the address the page has then, so a click
that leads to a blocked site shows nothing of it and the next step there does
not run.

Design: docs/reference/design/runtime/security/permission-decision.html
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import re
from typing import Any
import urllib.parse

from openprogram.runtime.permissions import tool_profiles

_log = logging.getLogger(__name__)

SENSITIVE_SETTING = "computer_use.ask_on_sensitive_pages"
#: Where the owner edits the rules, in the words the settings use.
SETTINGS_PLACE = "Settings > Browser > Websites"
_PREFIX = "domain:"
SIGN_IN, PAYMENT = "sign-in", "payment"


@dataclass(frozen=True)
class Site:
    """One address a call opens, reads or acts on.

    ``url`` is empty for a page that cannot be known before the call runs.
    ``form`` is ``"sign-in"`` or ``"payment"`` when the page was seen to show
    such a form.
    """

    url: str
    form: str = ""


# -- addresses -----------------------------------------------------------------

_NO_HOST = re.compile(r"^(?:about|blob|chrome[\w-]*|data|devtools|edge|file|javascript|vbscript|view-source):", re.I)


#: The scheme of a web address and any number of slashes after it: a browser opens ``https:a.com`` and
#: ``https:///a.com`` as ``https://a.com``.
_WEB_SCHEME = re.compile(r"(https?):/*", re.I)


def host_of(url: Any) -> str:
    """The host of a web address in its ASCII form, or an empty string for an address without one."""
    from openprogram.runtime.permissions.rule import ascii_host

    # A browser reads a backslash as a slash, so ``https://a\\@b`` is host a, and passes over
    # line breaks and tabs.
    text = re.sub(r"[\t\r\n]", "", str(url or "")).strip().replace("\\", "/")
    if not text or _NO_HOST.match(text):
        return ""
    if written := _WEB_SCHEME.match(text):
        text = f"{written[1]}://{text[written.end():]}"
    elif "://" not in text:
        text = "https://" + text.lstrip("/")
    try:
        parts = urllib.parse.urlsplit(text)
        return ascii_host(urllib.parse.unquote(parts.hostname or "")) if parts.scheme.lower() in ("http", "https") else ""
    except ValueError:
        return ""


_SIGN_IN_HOSTS = ("accounts.google.com", "login.microsoftonline.com", "login.live.com", "appleid.apple.com",
                  "idmsa.apple.com", "okta.com", "auth0.com", "onelogin.com", "duosecurity.com")
_PAYMENT_HOSTS = ("paypal.com", "checkout.stripe.com", "buy.stripe.com", "pay.google.com", "alipay.com",
                  "pay.weixin.qq.com", "adyen.com", "checkout.shopify.com")
_SIGN_IN_LABELS = frozenset({"login", "signin", "sso", "auth", "accounts", "passport", "idp"})
_PAYMENT_LABELS = frozenset({"pay", "payment", "payments", "checkout", "cashier", "billing"})
_SIGN_IN_WORDS = frozenset({"login", "logon", "signin", "signup", "sso", "oauth", "oauth2", "authorize",
                            "password", "2fa", "mfa", "otp"})
_PAYMENT_WORDS = frozenset({"pay", "payment", "payments", "checkout", "cashier", "billing", "placeorder"})


def page_kind(url: Any) -> str:
    """``"sign-in"`` or ``"payment"`` when the address names such a page, else an empty string.

    It reads whole path segments of the address (``/login``, ``/sign-in.php``,
    ``#/checkout``) and the first label of the host (``login.example.com``).
    """
    host = host_of(url)
    if not host:
        return ""

    def on(known: Iterable[str]) -> bool:
        return any(host == name or host.endswith("." + name) for name in known)

    label = host.split(".", 1)[0]
    parts = urllib.parse.urlsplit("//" + str(url).strip().replace("\\", "/").split("://", 1)[-1].lstrip("/"))
    words = {re.sub(r"[-_]", "", segment.partition(".")[0].lower())
             for segment in f"{parts.path}/{parts.fragment.partition('?')[0]}".split("/")}
    if on(_PAYMENT_HOSTS) or label in _PAYMENT_LABELS or words & _PAYMENT_WORDS:
        return PAYMENT
    if on(_SIGN_IN_HOSTS) or label in _SIGN_IN_LABELS or words & _SIGN_IN_WORDS:
        return SIGN_IN
    return ""


# -- rules ---------------------------------------------------------------------

def is_domain(pattern: str | None) -> bool:
    return pattern is not None and pattern[:len(_PREFIX)].lower() == _PREFIX


def rule_for(tool_name: str, host: str) -> str:
    """The rule text for ``host`` and its subdomains."""
    return f"{tool_name}({_PREFIX}{host})"


def _one_site(why: str) -> str:
    """The pattern of an ask rule that names one site, else an empty string (a wildcard, a kind of page)."""
    from openprogram.runtime.permissions.rule import parse_rule
    pattern = parse_rule(why).pattern or ""
    return pattern if is_domain(pattern) and "." in pattern and not any(ch in pattern for ch in "*?[") else ""


def conversation_rule(tool_name: str, host: str, why: str) -> str:
    """The rule "Allow this conversation" writes: for the site the ask rule names, so a redirect from
    ``example.com`` to ``www.example.com`` is not asked about again, else for the host."""
    return f"{tool_name}({_one_site(why)})" if _one_site(why) else rule_for(tool_name, host)


def _covers(pattern: str, host: str) -> bool:
    from openprogram.runtime.permissions.rule import _domain_matches
    return bool(host) and _domain_matches(pattern, f"https://{host}/")


def sites_of(tool_name: str, args: Any) -> tuple[Site, ...] | None:
    """The addresses a call touches, or ``None`` for a tool that operates no pages."""
    found = tool_profiles.profile(tool_name)
    if found is None or found.sites is None:
        return None
    try:
        return tuple(found.sites(args if isinstance(args, Mapping) else {}))
    except Exception:  # noqa: BLE001 - an address that cannot be told is on no allowed site
        _log.warning("the addresses of a %s call are unknown", tool_name, exc_info=True)
        return (Site(""),)


def matches(pattern: str, sites: Iterable[Site], *, every: bool, except_for: Iterable[str] = ()) -> bool:
    """Whether ``pattern`` covers one of ``sites`` (``every``: all of them), leaving out those ``except_for`` covers."""
    hosts = [host_of(site.url) for site in sites]
    if every:
        return bool(hosts) and all(_covers(pattern, host) for host in hosts)
    answered = tuple(except_for)
    return any(_covers(pattern, host) and not any(_covers(item, host) for item in answered) for host in hosts)


def allowed_in_conversation(session_id: str | None, tool_name: str) -> tuple[str, ...]:
    """The ``domain:`` patterns this conversation's own layer allows for ``tool_name``."""
    from openprogram.runtime.permissions.session_facts import facts
    if not session_id:
        return ()
    try:
        rules = facts().session_rules(session_id)
    except Exception:  # noqa: BLE001 - without them the site is asked about again
        _log.debug("conversation rules unavailable", exc_info=True)
        return ()
    return tuple(_patterns(getattr(rules, "allow", None) or (), tool_name).values())


def _patterns(rules: Iterable[str], tool_name: str) -> dict[str, str]:
    """The ``domain:`` rules for ``tool_name``: rule text -> pattern."""
    from openprogram.runtime.permissions.policy import _tool_name_matches
    from openprogram.runtime.permissions.rule import parse_rule
    found = {}
    for raw in rules:
        value = parse_rule(raw)
        if is_domain(value.pattern) and _tool_name_matches(value.tool_name, tool_name):
            found[raw] = value.pattern or ""
    return found


def asks_on_sensitive_pages() -> bool:
    try:
        from openprogram.state.settings import setting_value
        return setting_value(SENSITIVE_SETTING) is True
    except Exception:  # noqa: BLE001 - settings unreadable: the default
        return False


class SiteRules:
    """What the owner's rules say about one address, for one tool in one conversation."""

    def __init__(self, tool_name: str, rules: Any, session_id: str | None) -> None:
        self.tool_name = tool_name
        self._deny = _patterns(getattr(rules, "deny", None) or (), tool_name)
        self._ask = _patterns(getattr(rules, "ask", None) or (), tool_name)
        self._allow = _patterns(getattr(rules, "allow", None) or (), tool_name)
        self.sensitive = asks_on_sensitive_pages()
        self._session_id = session_id
        self._answered: tuple[str, ...] | None = None

    @property
    def active(self) -> bool:
        """Whether an address can be blocked or asked about at all."""
        return bool(self._deny or self._ask or self.sensitive)

    def answered(self) -> tuple[str, ...]:
        if self._answered is None:
            self._answered = allowed_in_conversation(self._session_id, self.tool_name)
        return self._answered

    def verdict(self, site: Site) -> tuple[str, str]:
        """``("deny" | "ask" | "", why)``: the rule's text, or the kind of page the setting asks about."""
        host = host_of(site.url)
        if not host:
            return "", ""
        for raw, pattern in self._deny.items():
            if _covers(pattern, host):
                return "deny", raw
        for raw, pattern in self._ask.items():
            if _covers(pattern, host):
                return ("", "") if any(_covers(item, host) for item in self.answered()) else ("ask", raw)
        kind = (site.form or page_kind(site.url)) if self.sensitive else ""
        if kind and not any(_covers(pattern, host) for pattern in (*self._allow.values(), *self.answered())):
            return "ask", kind
        return "", ""

    def asked(self, sites: Iterable[Site]) -> list[tuple[str, str]]:
        """The hosts among ``sites`` the user is asked about, each once, with why."""
        found: dict[str, str] = {}
        for site in sites:
            verdict, why = self.verdict(site)
            if verdict == "ask":
                found.setdefault(host_of(site.url), why)
        return list(found.items())


def questions(tool_name: str, args: Any, rules: Any, session_id: str | None) -> list[tuple[str, str]]:
    """The hosts a call is asked about, with why: the text of an ask rule, or ``sign-in`` / ``payment``."""
    found = tool_profiles.profile(tool_name)
    if found is None or found.sites is None:
        return []
    owner = SiteRules(tool_name, rules, session_id)
    return owner.asked(sites_of(tool_name, args) or ()) if owner.active else []


def asks_about_site(tool_name: str, rule: str | None) -> bool:
    """Whether the ask rule that decided a call of a page tool names a website."""
    from openprogram.runtime.permissions.rule import parse_rule
    found = tool_profiles.profile(tool_name)
    return bool(rule) and found is not None and found.sites is not None and is_domain(parse_rule(rule).pattern)


def sensitive_question(tool_name: str, args: Any, rules: Any, session_id: str | None) -> str:
    """``"sign-in"`` or ``"payment"`` when a call touches such a page and the setting asks about it."""
    if not asks_on_sensitive_pages():
        return ""
    return next((why for _, why in questions(tool_name, args, rules, session_id) if why in (SIGN_IN, PAYMENT)), "")


def card_text(asked: Iterable[tuple[str, str]]) -> str:
    """What the approval card says above the call: which site asks, and why."""
    kinds = {SIGN_IN: ("a sign-in page", "登录页面"), PAYMENT: ("a payment page", "付款页面")}
    english, chinese = [], []
    for host, why in asked:
        en, zh = kinds.get(why, ("set to ask", "设为询问"))
        english.append(f"{host} ({en})")
        chinese.append(f"{host}（{zh}）")
    if not english:
        return ""
    return (f"Your website rules ask first: {', '.join(english)}.\n"
            f"网站规则要求先询问：{'、'.join(chinese)}。")


def answered_by(asked: Iterable[tuple[str, str]]) -> frozenset[str]:
    """What a yes to the questions ``asked`` covers: their hosts, and the rules that name one site."""
    return frozenset(name for host, why in asked for name in ((host, why) if _one_site(why) else (host,)))


def not_answered(asked: Iterable[tuple[str, str]], answers: frozenset[str]) -> list[tuple[str, str]]:
    return [(host, why) for host, why in asked if host not in answers and why not in answers]


# -- where a call runs -----------------------------------------------------------

#: What the user was asked about and allowed for the call that runs (:func:`answered_by`); None where nothing
#: decided about it.
_answers: ContextVar[frozenset[str] | None] = ContextVar("site_answers", default=None)


@contextlib.contextmanager
def decided(asked: Iterable[tuple[str, str]]) -> Iterator[None]:
    """Run a call whose permission decision asked the user about ``asked`` and nothing else."""
    token = _answers.set(answered_by(asked))
    try:
        yield
    finally:
        _answers.reset(token)


@dataclass
class Gate:
    """The check a page tool makes on the address a page has when a step runs.

    ``admitted`` holds what the permission decision of this call already
    settled: hosts, and the ask rules it asked about. ``can_ask`` says whether a call of its own would reach the user.
    """

    rules: SiteRules
    admitted: frozenset[str] = frozenset()
    can_ask: bool = False

    @property
    def reads_forms(self) -> bool:
        """Whether a step looks for a password or card field on the page first."""
        return self.rules.sensitive

    def refusal(self, url: Any, form: str = "") -> str | None:
        """Why a step may not touch the page at ``url``, or ``None`` when it may."""
        verdict, why = self.rules.verdict(Site(str(url or ""), form))
        host = host_of(url)
        if verdict == "deny":
            return (f"{host} is blocked by the user's website rules ({why}); do not open it another way. "
                    f"The user changes this in {SETTINGS_PLACE}")
        if verdict == "ask" and host not in self.admitted and why not in self.admitted:
            what = f"{host} is a {why} page, which the user is asked about" if why in (SIGN_IN, PAYMENT) else (
                f"{host} is set to ask the user first ({why})")
            return (f"{what}: repeat this step as an action call of its own, and they are asked" if self.can_ask else
                    f"{what}, and nobody can be asked from here; the user can allow the site in {SETTINGS_PLACE}")
        return None


def gates(tool_name: str, session_id: str, request: Any) -> Callable[[Iterable[Site]], Gate | None]:
    """How the running call builds its gate: from the addresses its decision settled.

    ``request`` is the turn of the call (``get_turn_request()``, read on its
    thread), or None. Without a turn (a client of the gateway, a paired device) no decision was made here,
    so nothing is admitted. The result builds ``None`` when no rule is set.

    A tab can have moved since the decision. A site found now that asks the user, and was not among
    those they were asked about, is not admitted.
    """
    from openprogram.runtime.permissions.rule import load_merged_rules

    if request is None:
        rules, can_ask = load_merged_rules(session_id), False
    else:
        from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request
        from openprogram.runtime.permissions.policy import can_approve
        try:
            current = current_permission_request(request)
        except Exception:  # noqa: BLE001 - its settings are unreadable now: the rules it was admitted with
            _log.debug("current permission settings unavailable", exc_info=True)
            current = request
        rules, can_ask = getattr(current, "permission_rules", None), can_approve(current)
        session_id = getattr(current, "session_id", None) or session_id
    owner = SiteRules(tool_name, rules, session_id)
    answers = _answers.get()

    def build(settled: Iterable[Site]) -> Gate | None:
        if not owner.active:
            return None
        admitted: set[str] = set()
        if request is not None:
            sites = tuple(settled)
            asked = owner.asked(sites)
            new = [] if answers is None else not_answered(asked, answers)
            admitted = {host_of(site.url) for site in sites} - {"", *(host for host, _ in new)}
            admitted |= answered_by(item for item in asked if item not in new)
        return Gate(owner, frozenset(admitted), can_ask)
    return build


# -- editing -------------------------------------------------------------------

#: The tools one row of the settings page writes a rule for: the browsers of
#: ``computer_use`` and the tool that fetches a page without a browser.
TOOLS = ("computer_use", "web_fetch")
_HOST_RE = re.compile(r"^(?:\*\.)?(?:[^\s/:@?#()\[\]*,]+)$")


def rule_host(text: Any) -> str:
    """The host a person typed, from a full address or a plain name; ``ValueError`` when there is none."""
    typed = str(text or "").strip().lower().replace("\\", "/")
    if "://" in typed or "/" in typed or re.search(r":\d+$", typed):
        try:
            typed = urllib.parse.urlsplit(typed if "://" in typed else "https://" + typed).hostname or ""
        except ValueError:
            typed = ""
    typed = typed.rstrip(".").removeprefix("*.")
    if not typed or len(typed) > 253 or not _HOST_RE.match(typed):
        raise ValueError("Enter a website such as example.com")
    return typed


def with_site(rules: Mapping[str, Iterable[str]], host: str, behavior: str | None) -> dict[str, list[str]]:
    """``rules`` with ``host`` in the list ``behavior`` names and in no other; ``None`` only takes it out."""
    out = {key: list(rules.get(key) or ()) for key in ("allow", "deny", "ask")}
    if behavior is not None and behavior not in out:
        raise ValueError("Invalid permission rule")
    texts = [rule_for(tool, host) for tool in TOOLS]
    for key, entries in out.items():
        out[key] = [rule for rule in entries if rule not in texts]
    if behavior is not None:
        out[behavior] += texts
    return out


__all__ = [
    "Gate", "PAYMENT", "SENSITIVE_SETTING", "SETTINGS_PLACE", "SIGN_IN", "Site", "SiteRules", "TOOLS",
    "allowed_in_conversation", "answered_by", "asks_about_site", "asks_on_sensitive_pages", "card_text",
    "conversation_rule", "decided", "gates", "host_of", "is_domain", "matches", "not_answered",
    "page_kind", "questions", "rule_for", "rule_host", "sensitive_question", "sites_of", "with_site",
]
