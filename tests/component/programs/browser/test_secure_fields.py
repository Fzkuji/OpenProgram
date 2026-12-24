"""The scripts and rules of the protected form's fields, in a real browser without a window."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from types import SimpleNamespace

import pytest

from openprogram.programs.applications.browser import secure_fields
from openprogram.programs.applications.browser.secure_fields import FieldRefused, Kept
from tests.support import headless_page

pytestmark = pytest.mark.skipif(not headless_page.program(), reason="no Chrome or Edge on this computer")

PASSWORD = "correct horse 7"
PAGES = {
    "/login": """<title>Sign in</title><form action="/done"><label id=l>User <input name=user></label>
        <label>Password <input type=password name=pass></label><input name=fixed readonly value=x>
        <button type=button>Show</button><div id=both><input><input></div></form>""",
    "/code": "<title>Code</title><div>" + "".join(
        f'<input maxlength=1 inputmode=numeric aria-label="Digit {n}" oninput="this.nextElementSibling?.focus()">'
        for n in range(1, 7)) + "</div>",
    "/once": """<title>Once</title><input autocomplete=one-time-code aria-label=Code maxlength=6
        oninput="if (this.value.length === 6) location.href = '/other?code=' + this.value">""",
    "/pin": "<title>PIN</title><input type=password inputmode=numeric placeholder='Card PIN'>",
    "/plain": """<title>Plain</title><input name=login_otp><input name=user aria-label='User name'>
        <input aria-label='Your password'><input autocomplete=current-password placeholder=Word>
        <input type=email placeholder='Email for the password reset'><textarea placeholder='Public comment'></textarea>""",
    "/other": "<title>Other</title><h1>Another page</h1>",
}


@pytest.fixture(scope="module")
def site():
    class Pages(BaseHTTPRequestHandler):
        def do_GET(self):
            body = PAGES.get(self.path.split("?")[0], "").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    with headless_page.opened(tmp_path_factory.mktemp("browser")) as opened:
        yield opened


def form_of(page, **fields: str):
    """The form for ``key=selector``."""
    return secure_fields.open_fields(SimpleNamespace(id="t1"), page, 1,
                                     [(key, "", page.element(selector), selector) for key, selector in fields.items()])


def test_a_sign_in_names_its_site_and_fills_both_fields(page, site):
    page.go(f"{site}/login?next=/secret-path#top")
    form = form_of(page, f1="#l", f2="[name=pass]")
    assert form.shown == {
        "site": site.removeprefix("http://"), "address": f"{site}/login", "title": "Sign in", "insecure": False, "local": True,
        "fields": [{"name": "f1", "label": "User", "kind": "text"}, {"name": "f2", "label": "Password", "kind": "password"}],
    }
    kept = Kept()
    assert not secure_fields.held(kept, "t1")
    secure_fields.fill(form, kept, page, 1, {"f1": "ann@example.org", "f2": PASSWORD})
    password = page.element("[name=pass]")
    assert password.evaluate("(e) => e.value") == PASSWORD
    assert page.element("[name=user]").evaluate("(e) => e.value") == "ann@example.org"
    # Still dots when the page shows the password, so a screenshot has none of it.
    assert password.evaluate("(e) => { e.type = 'text'; return getComputedStyle(e).webkitTextSecurity; }") == "disc"
    assert secure_fields.held(kept, "t1") and not secure_fields.held(kept, "t2")
    read = {"page": page.outline_line("[name=pass]"), "found": ["ann@example.org is signed in"], "_images": [b"\x89PNG"]}
    assert secure_fields.redacted(kept, read) == {
        "page": '- textbox "Field" [ref=e1]: [redacted]', "found": ["[redacted] is signed in"], "_images": [b"\x89PNG"]}

    page.go(f"{site}/other")
    assert not secure_fields.held(kept, "t1")
    assert secure_fields.moved_on(form, page, 2) == "the page went to another address"


def test_a_code_split_over_single_character_fields(page, site):
    page.go(f"{site}/code")
    form, kept = form_of(page, f1="input"), Kept()
    with pytest.raises(FieldRefused, match="6 places") as refused:
        secure_fields.fill(form, kept, page, 1, {"f1": "1234567"})
    assert not refused.value.closes
    secure_fields.fill(form, kept, page, 1, {"f1": "123987"})
    assert page.evaluate("[...document.querySelectorAll('input')].map((e) => e.value).join('')") == "123987"
    outline = page.outline_line("input") + '\n- textbox "Note" [ref=e9]: hello\n- text: Try 4711'
    assert secure_fields.redacted(kept, outline).splitlines() == [
        '- textbox "Field" [ref=e1]: [redacted]', '- textbox "Note" [ref=e9]: hello', "- text: Try 4711"]


def test_a_page_that_goes_on_by_itself_once_the_code_is_full(page, site):
    page.go(f"{site}/once")
    form, kept = form_of(page, f1="input"), Kept()
    assert form.shown["fields"] == [{"name": "f1", "label": "Code", "kind": "code", "max_length": 6}]
    with pytest.raises(FieldRefused, match="at most 6"):
        secure_fields.fill(form, kept, page, 1, {"f1": "1234567"})
    secure_fields.fill(form, kept, page, 1, {"f1": "824613"})
    deadline = time.monotonic() + 10
    while "/other" not in page.url and time.monotonic() < deadline:
        time.sleep(0.05)
    assert page.url.endswith("/other?code=824613")
    assert secure_fields.redacted(kept, {"url": page.url})["url"].endswith("code=[redacted]")


def test_a_pin_of_two_digits_is_only_taken_out_of_fields(page, site):
    page.go(f"{site}/pin")
    form, kept = form_of(page, f1="input"), Kept()
    assert form.shown["fields"] == [{"name": "f1", "label": "Card PIN", "kind": "pin"}]
    secure_fields.fill(form, kept, page, 1, {"f1": "42"})
    text = page.outline_line("input") + "\n- text: 42 messages"
    assert secure_fields.redacted(kept, text) == '- textbox "Field" [ref=e1]: [redacted]\n- text: 42 messages'


def test_nothing_is_typed_into_another_page_or_a_replaced_field(page, site):
    page.go(f"{site}/login")
    form = form_of(page, f1="[name=pass]")
    assert secure_fields.moved_on(form, page, 1) == ""
    page.evaluate("document.querySelector('[name=pass]').replaceWith(document.querySelector('[name=pass]').cloneNode())")
    assert "does not have this field" in secure_fields.moved_on(form, page, 1)
    form, kept = form_of(page, f1="[name=pass]"), Kept()
    page.go(f"{site}/login?again")
    with pytest.raises(FieldRefused) as refused:
        secure_fields.fill(form, kept, page, 1, {"f1": PASSWORD})
    assert refused.value.closes and refused.value.code == "secure_input_moved_on" and PASSWORD not in str(refused.value)
    assert page.evaluate("document.querySelector('[name=pass]').value") == "" and not kept.values


def test_the_pages_own_label_goes_before_the_agents_and_secrets_in_plain_fields_are_hidden(page, site):
    page.go(f"{site}/plain")
    asked = [(f"f{number}", "Your bank password", page.element(selector), selector) for number, selector in enumerate(
        ["[name=login_otp]", "[name=user]", "[aria-label='Your password']", "[placeholder=Word]", "[type=email]", "textarea"])]
    rows = secure_fields.open_fields(SimpleNamespace(id="t1"), page, 1, asked[1:]).shown["fields"]
    assert [(row["label"], row["kind"]) for row in rows] == [
        ("User name", "text"), ("Your password", "password"), ("Word", "password"), ("Email for the password reset", "text"),
        ("Public comment", "text")]
    asked[0] = (*asked[0][:1], "", *asked[0][2:])
    assert secure_fields.open_fields(SimpleNamespace(id="t1"), page, 1, asked[:1]).shown["fields"] == [
        {"name": "f0", "label": "login_otp", "kind": "code"}]


def test_a_field_in_a_frame_names_the_frames_site_and_the_page_around_it(page, site, monkeypatch, tmp_path):
    page.go(f"{site}/login?next=1")
    frame = SimpleNamespace(url="https://ann:pw@sign-in.example.org/box?state=1", parent_frame=None)
    monkeypatch.setattr(headless_page.Handle, "owner_frame", lambda _handle: frame)
    shown = form_of(page, f1="[name=pass]").shown
    assert shown["site"] == "sign-in.example.org" and shown["address"] == "https://sign-in.example.org/box"
    assert shown["embedded_in"] == f"{site}/login" and "local" not in shown and shown["insecure"] is False
    frame.url = "http://sign-in.example.org/box"
    assert form_of(page, f1="[name=pass]").shown["insecure"] is True
    monkeypatch.undo()

    local = tmp_path / "login.html"
    local.write_text("<input type=password>", encoding="utf-8")
    page.go(local.as_uri())
    with pytest.raises(FieldRefused, match="not a website"):
        form_of(page, f1="input")


def test_a_value_is_also_hidden_as_an_address_spells_it_and_refs_stay():
    kept = Kept(values=[("a b&c/ü", time.monotonic() + 60), ("1234", time.monotonic() + 60)])
    read = {"url": "https://x.org/?p=a+b%26c%2F%C3%BC&q=a%20b%26c%2F%C3%BC", "page": '- button "1234" [ref=e1234]'}
    assert secure_fields.redacted(kept, read) == {
        "url": "https://x.org/?p=[redacted]&q=[redacted]", "page": '- button "[redacted]" [ref=e1234]'}


@pytest.mark.parametrize("fields, words", [
    ({"f1": "button"}, "not a text field"), ({"f1": "[name=fixed]"}, "read-only"), ({"f1": "#both"}, "not a text field"),
    ({"f1": "[name=user]", "f2": "#l"}, "named twice"),
])
def test_only_text_fields_that_can_be_typed_into(page, site, fields, words):
    page.go(f"{site}/login")
    with pytest.raises(FieldRefused, match=words):
        form_of(page, **fields)


def test_a_failure_says_nothing_of_the_value(page, site, caplog):
    page.go(f"{site}/login")
    form = form_of(page, f1="[name=pass]", f2="[name=user]")

    def broken(text):
        raise RuntimeError(f'fill("{text}") failed')
    form.elements["f1"].fill = broken
    with pytest.raises(FieldRefused) as refused:
        secure_fields.fill(form, Kept(), page, 1, {"f1": PASSWORD, "f2": "ann"})
    assert refused.value.closes and refused.value.__suppress_context__
    assert PASSWORD not in json.dumps([str(refused.value), caplog.text])
