"""Rules per website for the pages computer_use operates: which addresses a call
touches, what a rule decides about them, and the check each step makes where it runs.

Design: docs/reference/design/runtime/security/permission-decision.html
"""
from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from openprogram.programs.tools.computer_use.computer_use import site_access
from openprogram.programs.tools.computer_use.computer_use.contract import Call
from openprogram.programs.tools.computer_use.computer_use.providers.browser import built_in
from openprogram.programs.tools.computer_use.computer_use.routing import dispatch
from openprogram.runtime.permissions import policy, session_facts, site_rules, tool_profiles
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.site_rules import Gate, Site, SiteRules

NAME = "computer_use"


def _rule(host):
    return f"{NAME}(domain:{host})"


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """The setting is off and the conversation holds no rules of its own, unless a test says so."""
    monkeypatch.setattr(site_rules, "asks_on_sensitive_pages", lambda: False)
    monkeypatch.setattr(session_facts, "_facts", session_facts.SessionFacts())


# -- addresses -----------------------------------------------------------------

@pytest.mark.parametrize("url,host", [
    ("https://Shop.Example.com:8443/a?b#c", "shop.example.com"),
    ("example.com/login", "example.com"),
    ("https://evil.test\\@good.test/", "evil.test"),
    ("https://例子.中国/", "xn--fsqu00a.xn--fiqs8s"),
    ("https://faß.de/", "xn--fa-hia.de"), ("https://FAẞ。de/", "xn--fa-hia.de"), ("https://fass.de/", "fass.de"),
    ("https://βόλος.com/", "xn--nxasmm1c.com"), ("https://نامه‌ای.com/", "xn--mgba3gch31f060k.com"),
    ("https:a.test/x", "a.test"), ("HTTPS:/a.test", "a.test"), ("http:///a.test:80/", "a.test"),
    ("https:\\\\a.test", "a.test"), ("ht\ntps:a.te\tst/", "a.test"), ("https://a%2Etest/", "a.test"),
    ("https:user@a.test", "a.test"), ("https.test:80", "https.test"),
    ("about:blank", ""), ("file:///C:/a.html", ""), ("data:text/html,x", ""), ("", ""), (None, ""),
])
def test_the_host_is_the_one_a_browser_opens(url, host):
    assert site_rules.host_of(url) == host


@pytest.mark.parametrize("url,kind", [
    ("https://example.com/login.php", "sign-in"),
    ("https://example.com/users/sign-in?next=/", "sign-in"),
    ("https://accounts.google.com/v3/", "sign-in"),
    ("https://shop.test/#/checkout", "payment"),
    ("https://www.paypal.com/x", "payment"),
    ("https://pay.shop.test/", "payment"),
    ("https://example.com/blog/how-to-login-faster", ""),
    ("https://example.com/", ""),
])
def test_sign_in_and_payment_pages_are_told_by_their_address(url, kind):
    assert site_rules.page_kind(url) == kind


@pytest.mark.parametrize("typed,host", [
    ("https://Example.com/a/b", "example.com"), ("*.example.com", "example.com"), ("localhost:3000", "localhost"),
])
def test_a_typed_website_is_taken_as_its_host(typed, host):
    assert site_rules.rule_host(typed) == host


@pytest.mark.parametrize("typed", ["", "two words", "a.com)", "https://"])
def test_what_is_no_website_is_refused(typed):
    with pytest.raises(ValueError):
        site_rules.rule_host(typed)


# -- which addresses a call touches ---------------------------------------------

class _Tabs:
    family = "browser"

    def __init__(self, **tabs):
        self.tabs = tabs

    def page_address(self, tab, conversation, agent):
        return Site(self.tabs.get(tab or "current", ""))


def _planned(steps, *, subject=None, code=False, **tabs):
    return [site.url for site in site_access.planned(_Tabs(**tabs), subject or {}, steps, code, "s", "s")]


def test_a_step_touches_the_page_it_opens_or_the_one_its_tab_shows():
    assert _planned([("navigate", {"url": "https://b.test/"})], current="https://a.test/") == ["https://b.test/"]
    assert _planned([("get_state", {})], current="https://a.test/") == ["https://a.test/"]
    assert _planned([("get_state", {"tab": "t2"})], t2="https://c.test/") == ["https://c.test/"]
    assert _planned([("list_tabs", {}), ("close_tab", {"tab": "t2"})], t2="https://c.test/") == []


def test_the_page_after_a_click_code_and_an_upload_are_unknown():
    assert _planned([("click", {}), ("click", {})], current="https://a.test/") == ["https://a.test/", ""]
    assert _planned([], code=True, current="https://a.test/") == ["https://a.test/", ""]
    assert _planned([("upload_file", {})], current="https://a.test/") == ["https://a.test/", ""]
    assert _planned([("find", {}), ("click", {})], current="https://a.test/") == ["https://a.test/"] * 2


# -- the decision ------------------------------------------------------------------

@pytest.fixture
def pages(monkeypatch):
    """A page tool whose call lists the addresses it touches."""
    monkeypatch.setitem(tool_profiles._profiles, NAME, tool_profiles.ToolProfile(
        sites=lambda call: tuple(Site(url) for url in call["urls"])))


def _match(rules, *urls, session_id=None):
    return policy.match_rule(rules, NAME, {"urls": urls}, session_id=session_id)[0]


def test_block_and_ask_hold_for_any_address_and_allow_for_all(pages):
    rules = PermissionRules(deny=[_rule("bad.test")], ask=[_rule("ask.test")], allow=[_rule("ok.test")])
    assert _match(rules, "https://www.bad.test/", "https://ok.test/") == "deny"
    assert _match(rules, "https://ok.test/", "https://ask.test/") == "ask"
    assert _match(rules, "https://ok.test/", "https://sub.ok.test/") == "allow"
    assert _match(rules, "https://ok.test/", "") is None
    assert _match(rules, "https://notbad.test/") is None
    assert _match(rules) is None


def test_the_conversations_own_allow_rule_answers_an_ask_rule_but_not_a_block(pages, monkeypatch):
    own = PermissionRules(allow=[_rule("ask.test"), _rule("bad.test")])
    monkeypatch.setattr(session_facts._facts, "session_rules", lambda session_id: own if session_id == "s1" else None)
    rules = PermissionRules(deny=[_rule("bad.test")], ask=[_rule("ask.test")], allow=list(own.allow))
    assert _match(rules, "https://ask.test/", session_id="s1") == "allow"
    assert _match(rules, "https://ask.test/", session_id="s2") == "ask"
    assert _match(rules, "https://bad.test/", session_id="s1") == "deny"


@pytest.mark.parametrize("rule, blocked, other", [
    ("faß.de", "https://www.xn--fa-hia.de/x", "https://fass.de/"),
    ("fass.de", "https://fass.de/", "https://faß.de/"),
])
def test_a_name_with_a_sharp_s_is_the_site_a_browser_opens(rule, blocked, other):
    from openprogram.host.security.url_policy import normalize_url

    rules = SiteRules(NAME, PermissionRules(deny=[_rule(rule)]), None)
    assert rules.verdict(Site(blocked))[0] == "deny" and rules.verdict(Site(other)) == ("", "")
    # What is fetched is the address the rule was asked about.
    assert normalize_url(other).hostname == site_rules.host_of(other)


def test_a_fetch_rule_is_still_matched_against_its_url():
    rules = PermissionRules(deny=["web_fetch(domain:bad.test)"])
    assert policy.match_rule(rules, "web_fetch", {"url": "https://a.bad.test/x"})[0] == "deny"
    assert policy.match_rule(rules, "web_fetch", {"url": "https://ok.test/x"})[0] is None


def test_sign_in_and_payment_pages_ask_only_with_the_setting_and_without_an_allow_rule(pages, monkeypatch):
    call = {"urls": ["https://shop.test/checkout"]}
    assert site_rules.sensitive_question(NAME, call, PermissionRules(), None) == ""
    monkeypatch.setattr(site_rules, "asks_on_sensitive_pages", lambda: True)
    assert site_rules.sensitive_question(NAME, call, PermissionRules(), None) == "payment"
    assert site_rules.sensitive_question(NAME, call, PermissionRules(allow=[_rule("shop.test")]), None) == ""
    assert site_rules.sensitive_question(NAME, {"urls": ["https://shop.test/"]}, PermissionRules(), None) == ""


def test_allow_this_conversation_covers_the_site_the_rule_names():
    assert site_rules.conversation_rule(NAME, "www.ask.test", _rule("ask.test")) == _rule("ask.test")
    assert site_rules.conversation_rule(NAME, "a.test", _rule("*")) == _rule("a.test")
    assert site_rules.conversation_rule(NAME, "a.test", "payment") == _rule("a.test")


def test_the_card_names_the_site_and_why():
    from openprogram.runtime.permissions.approvals.card_text import reasons
    english, chinese = reasons({"tool": NAME, "asked_sites": [("a.test", _rule("a.test")), ("b.test", "payment")]})
    assert english == "Your website rules ask first: a.test (set to ask), b.test (a payment page)."
    assert chinese == "网站规则要求先询问：a.test（设为询问）、b.test（付款页面）。"


# -- where a step runs ---------------------------------------------------------------

class _Driver:
    def __init__(self, before="https://ok.test/", after=None, form=""):
        self.before, self.after, self.form, self.runs = before, after or before, form, []

    def address(self, name, session, agent="", *, forms=False):
        return self.before, self.form if forms else ""

    def run(self, action, args, session, agent=""):
        self.runs.append(action)
        return {"ok": True, "tab": "t1", "url": self.after, "title": "T", "page": "SECRET PAGE"}


def _browser(driver):
    @contextmanager
    def batch():
        yield
    return built_in.BuiltInBrowser(SimpleNamespace(tabs=SimpleNamespace(driver=lambda: driver, batch=batch)))


def _run(driver, steps, *, admitted=(), can_ask=True, **rules):
    gate = Gate(SiteRules(NAME, PermissionRules(**rules), None), frozenset(admitted), can_ask)
    return dispatch.run_steps(_browser(driver), {"tab": "t1"}, steps, Call("s", "a", sites=gate))


def test_a_step_on_a_blocked_page_sends_nothing():
    driver = _Driver("https://bad.test/")
    result = _run(driver, [("click", {"element": "e1"})], deny=[_rule("bad.test")])
    assert result.is_error and result.text.startswith("PERMISSION_MISSING: bad.test is blocked")
    assert driver.runs == []


def test_a_click_that_leads_to_a_blocked_site_shows_nothing_of_it():
    driver = _Driver("https://ok.test/", "https://bad.test/")
    result = _run(driver, [("click", {"element": "e1"})], deny=[_rule("bad.test")])
    assert result.is_error and "SECRET" not in result.text
    assert driver.runs == ["click"]


def test_a_blocked_page_can_be_left_and_closed():
    driver = _Driver("https://bad.test/", "https://ok.test/")
    assert not _run(driver, [("navigate", {"url": "https://ok.test/"})], deny=[_rule("bad.test")]).is_error
    assert not _run(driver, [("close_tab", {})], deny=[_rule("bad.test")]).is_error


def test_an_ask_site_runs_only_when_the_decision_covered_it():
    ask = [_rule("ask.test")]
    driver = _Driver("https://ask.test/")
    refused = _run(driver, [("click", {"element": "e1"})], ask=ask)
    assert refused.is_error and "action call of its own" in refused.text and driver.runs == []
    assert "Settings > Browser > Websites" in _run(driver, [("click", {"element": "e1"})], ask=ask, can_ask=False).text
    assert not _run(driver, [("click", {"element": "e1"})], ask=ask, admitted={"ask.test"}).is_error
    # The rule was asked about: a redirect within the site it names goes on.
    moved = _Driver("https://ask.test/", "https://www.ask.test/")
    assert not _run(moved, [("reload", {})], ask=ask, admitted={"ask.test", _rule("ask.test")}).is_error


def test_a_visible_password_field_counts_as_a_sign_in_page(monkeypatch):
    monkeypatch.setattr(site_rules, "asks_on_sensitive_pages", lambda: True)
    driver = _Driver("https://app.test/home", form="sign-in")
    result = _run(driver, [("click", {"element": "e1"})])
    assert result.is_error and "app.test is a sign-in page" in result.text and driver.runs == []


def test_with_no_rule_there_is_no_gate(monkeypatch):
    from openprogram.runtime.permissions import rule
    monkeypatch.setattr(rule, "load_merged_rules", lambda session_id: PermissionRules(allow=[_rule("ok.test")]))
    assert site_rules.gates(NAME, "s", None)([Site("https://ok.test/")]) is None
    monkeypatch.setattr(rule, "load_merged_rules", lambda session_id: PermissionRules(ask=[_rule("ok.test")]))
    gate = site_rules.gates(NAME, "s", None)([Site("https://ok.test/")])
    # No turn: nobody decided about this call, so nothing is admitted.
    assert gate is not None and not gate.admitted and gate.refusal("https://ok.test/")


def test_a_site_the_decision_did_not_ask_about_is_not_admitted():
    """The tab moved between the decision and the call."""
    rules = PermissionRules(ask=[_rule("ask.test"), _rule("bank.test")])
    request = SimpleNamespace(permission_rules=rules, session_id="s")
    here = [Site("https://bank.test/")]
    with site_rules.decided([("ask.test", _rule("ask.test"))]):
        build = site_rules.gates(NAME, "s", request)
        assert "bank.test is set to ask" in build(here).refusal("https://bank.test/")
        assert build([Site("https://www.ask.test/")]).refusal("https://ask.test/") is None
    with site_rules.decided([]):  # Allowed without a question, on the page the tab showed then.
        assert site_rules.gates(NAME, "s", request)(here).refusal("https://bank.test/")


# -- editing -----------------------------------------------------------------------

def test_the_settings_page_writes_one_website_to_one_list(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import permission_rules as actions
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(server, "_broadcast", lambda payload: None)
    frames = []

    class WS:
        async def send_text(self, text):
            frames.append(json.loads(text)["data"])

    def send(**cmd):
        asyncio.run(actions.handle_set_site_rule(WS(), {"action": "set_site_rule", "request_id": "r", **cmd}))
        return frames[-1]

    both = [_rule("example.com"), "web_fetch(domain:example.com)"]
    assert send(host="https://Example.com/a", behavior="ask")["ask"] == both
    blocked = send(host="example.com", behavior="deny")
    assert blocked["deny"] == both and blocked["ask"] == []
    assert send(host="example.com", behavior="")["deny"] == []
    refused = send(host="not a site", behavior="ask")
    assert refused["status"] == "error" and refused["error"].startswith("Enter a website")
    assert send(host="example.com", behavior="nonsense")["status"] == "error"
