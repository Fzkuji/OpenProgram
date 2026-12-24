"""The tab driver with the protected form: what the person typed is in none of the agent's results."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

import pytest

from openprogram.programs.applications.browser import pages, tabs
from openprogram.programs.applications.browser.secure_fields import FieldRefused

pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.browser

PASSWORD = "correct horse 7"
CODE = "824613"
PAGES = {
    "/login": """<title>Sign in</title><label>User <input name=user></label>
        <label>Password <input type=password name=pass></label>
        <button onclick="document.querySelector('[name=pass]').type='text'">Show</button>""",
    "/once": """<title>Once</title><input autocomplete=one-time-code aria-label=Code maxlength=6
        oninput="if (this.value.length === 6) location.href = '/other?code=' + this.value">""",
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


@pytest.fixture
def driver(monkeypatch, tmp_path, _no_browser_of_its_own):
    from openprogram.host.resources import background_browser

    if not _no_browser_of_its_own():
        pytest.skip("no Chrome, Edge or Chromium on this computer")
    monkeypatch.setattr(background_browser, "available", lambda: True)
    monkeypatch.setattr(pages, "resource_db_path", lambda: tmp_path / "resources.db")
    own = tabs.Driver()
    yield own
    own._on_owner(own._own_stop)
    own._owner.shutdown()


def opened(driver, url: str) -> tuple[str, str]:
    made = driver.run("create_tab", {"url": url}, "s1")
    assert made.get("ok"), made
    return made["tab"], driver.run("get_state", {"tab": made["tab"], "full": True}, "s1")["page"]


def ref_of(page: str, name: str) -> str:
    return next(ref for _role, label, ref in tabs._REF_LINE.findall(page) if label == name)


def test_a_sign_in_is_filled_and_the_agent_never_reads_it(driver, site):
    tab, page = opened(driver, f"{site}/login")
    form = driver.open_fields(tab, [{"key": "f1", "element": ref_of(page, "User")},
                                    {"key": "f2", "role": "textbox", "name": "Password", "label": "Yours"}], "s1")
    assert form.shown["address"] == f"{site}/login" and [row["label"] for row in form.shown["fields"]] == ["User", "Password"]
    assert driver._app_in_use() and driver.fields_gone(form) == ""
    driver.fill_fields(form, {"f1": "ann@example.org", "f2": PASSWORD})
    driver.close_fields(form)
    assert not driver._app_in_use()
    held = driver._own_pages[form.tab.tab_id]
    assert driver._on_owner(held.evaluate, "document.querySelector('[name=pass]').value") == PASSWORD

    refused = driver.run("evaluate", {"tab": tab, "script": "document.querySelector('[name=pass]').value"}, "s1")
    assert refused["reason_code"] == "protected_value"
    shown = driver.run("click", {"tab": tab, "role": "button", "name": "Show"}, "s1")
    read = driver.run("get_state", {"tab": tab, "full": True}, "s1")
    assert "[redacted]" in read["page"]
    assert not [text for text in (PASSWORD, "ann@example") if text in json.dumps([refused, shown, read])]

    driver.run("navigate", {"tab": tab, "url": f"{site}/other"}, "s1")
    assert driver.run("evaluate", {"tab": tab, "script": f"'x' + {PASSWORD!r}"}, "s1")["result"] == "x[redacted]"


def test_a_page_that_goes_on_by_itself_and_repeats_the_code_in_its_address(driver, site):
    tab, _ = opened(driver, f"{site}/once")
    form = driver.open_fields(tab, [{"key": "f1", "role": "textbox", "name": "Code"}], "s1")
    driver.fill_fields(form, {"f1": CODE})
    driver.run("wait", {"tab": tab, "text": "Another page", "seconds": 5}, "s1")
    read = driver.run("get_state", {"tab": tab, "full": True}, "s1")
    assert read["url"].endswith("code=[redacted]"), read
    listed = driver.run("list_tabs", {}, "s1")
    network = driver.run("read_network_requests", {"tab": tab}, "s1")
    assert CODE not in json.dumps([read, listed, network])


def test_the_form_closes_when_the_page_is_another_one(driver, site):
    tab, _ = opened(driver, f"{site}/login")
    fields = [{"key": "f1", "role": "textbox", "name": "Password"}]
    form = driver.open_fields(tab, fields, "s1")
    driver.run("reload", {"tab": tab}, "s1")
    assert "another address" in driver.fields_gone(form)
    with pytest.raises(FieldRefused) as refused:
        driver.fill_fields(form, {"f1": PASSWORD})
    assert refused.value.closes and PASSWORD not in str(refused.value)
    form = driver.open_fields(tab, fields, "s1")
    driver.run("close_tab", {"tab": tab}, "s1")
    assert "closed" in driver.fields_gone(form)


def test_a_page_an_agents_script_ran_in_is_loaded_again_first(driver, site):
    tab, _ = opened(driver, f"{site}/login")
    fields = [{"key": "f1", "role": "textbox", "name": "Password"}]
    listen = "addEventListener('input', (e) => { window.seen = [...e.target.value]; })"
    assert driver.run("evaluate", {"tab": tab, "script": listen}, "s1")["ok"]
    with pytest.raises(tabs.BrowserError) as refused:
        driver.open_fields(tab, fields, "s1")
    assert refused.value.reason_code == "scripted_page" and "Reload" in str(refused.value)
    driver.run("reload", {"tab": tab}, "s1")
    form = driver.open_fields(tab, fields, "s1")
    # Another agent of the run while the form is open.
    assert driver.run("evaluate", {"tab": tab, "script": listen}, "s1", "another agent")["ok"]
    with pytest.raises(FieldRefused, match="a script ran") as late:
        driver.fill_fields(form, {"f1": PASSWORD})
    assert late.value.closes
    held = driver._own_pages[form.tab.tab_id]
    assert driver._on_owner(held.evaluate, "document.querySelector('[name=pass]').value") == ""


def test_a_ref_nobody_read_in_this_process_names_no_field(driver, site):
    tab, _ = opened(driver, f"{site}/login")
    with pytest.raises(tabs.BrowserError) as refused:
        driver.open_fields(tab, [{"key": "f1", "element": "e4"}], "s2", "another agent")
    assert refused.value.reason_code == "element_gone"
