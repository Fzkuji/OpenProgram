"""The tab driver lets go of the App and ends Playwright's process when no action comes, and connects again."""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from openprogram.host._platform.processes import process_alive
from openprogram.host.resources import background_browser
from openprogram.programs.applications.browser import app_endpoint, pages, tabs, video
from openprogram.runtime.conversation import surface_context

pytestmark = pytest.mark.browser

PAGE = ("data:text/html,<title>Form</title><button onclick=\"document.title='Sent'\">Send</button>"
        "<button>Other</button><input type=file aria-label=Up>")


def _browser_program() -> str | None:
    from playwright.sync_api import sync_playwright

    with background_browser.driver_environment(), sync_playwright() as playwright:
        chromium = playwright.chromium.executable_path
    installed = [shutil.which(name) for name in ("google-chrome", "google-chrome-stable", "chrome")]
    return next((each for each in (chromium, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", *installed)
                 if each and Path(each).exists()), None)


@pytest.fixture
def app(tmp_path):
    """A browser that listens for CDP, as the desktop App does; its endpoint."""
    pytest.importorskip("playwright.sync_api")
    program = _browser_program()
    if program is None:
        pytest.skip("no Chrome or Chromium on this computer")
    process = subprocess.Popen(
        [str(program), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={tmp_path / 'profile'}",
         "--no-first-run", "--no-default-browser-check", "--use-mock-keychain", PAGE],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    told = tmp_path / "profile" / "DevToolsActivePort"
    deadline = time.monotonic() + 30
    while not told.exists() or not told.read_text().strip():
        assert process.poll() is None and time.monotonic() < deadline, "the browser did not start"
        time.sleep(0.05)
    port, path = told.read_text().split()
    yield port, f"ws://127.0.0.1:{port}{path}"
    process.terminate()
    process.wait(10)


@pytest.fixture
def driver(app, monkeypatch, tmp_path):
    port, endpoint = app
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=5) as reply:
        [target] = [each["id"] for each in json.load(reply) if each["type"] == "page"]
    listed = {"surfaces": [{"window_id": "main", "tab_id": "a", "target_id": target, "binding_id": "b", "title": "Form",
                            "origin": "data:", "visible": True, "focused": True}]}
    value = tabs.Driver()
    monkeypatch.setattr(app_endpoint, "desktop_app_ws_url", lambda timeout=0.6: endpoint)
    monkeypatch.setattr(pages, "resource_db_path", lambda: tmp_path / "resources.db")
    monkeypatch.setattr(surface_context, "current", lambda: None)
    monkeypatch.setattr(surface_context, "capture_pages_for_listing", lambda _context=None, wait=True: listed)
    monkeypatch.setattr(value, "_app_may_come_back", lambda: True)
    for report in ("_publish", "_report_operation", "_report_look"):
        monkeypatch.setattr(value, report, lambda *_a, **_k: {})
    yield value
    value._on_owner(value._disconnect)
    value._owner.shutdown()


def process_of(driver):
    return driver._playwright._impl_obj._connection._transport._proc.pid


def ends(pid, seconds=10.0):
    deadline = time.monotonic() + seconds
    while process_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def ref_of(result, name):
    return next(ref for role, label, ref in tabs._REF_LINE.findall(result["page"]) if label == name)


def test_the_process_ends_after_the_last_action_and_a_later_action_works_again(driver, monkeypatch):
    monkeypatch.setattr(tabs, "APP_IDLE_SECONDS", 0.5)
    seen = driver.run("get_state", {}, "s1")
    assert seen["ok"], seen
    send = ref_of(seen, "Send")
    assert ends(process_of(driver)) and driver._playwright is None and driver._app_timer is None

    # The ref is of the connection that ended: its element is found by role and name.
    clicked = driver.run("click", {"element": send}, "s1")
    assert clicked["ok"] and clicked["title"] == "Sent" and "Other" in clicked["page"], clicked
    assert driver._playwright is not None


def test_a_ref_of_an_earlier_connection_never_names_another_element(driver):
    seen = driver.run("get_state", {}, "s1", agent="one")
    other = ref_of(seen, "Other")
    driver._on_owner(driver._disconnect)
    # Another agent looks first, so the refs are given out anew, and the element is gone by then.
    driver.run("evaluate", {"script": "document.querySelectorAll('button')[1].remove()"}, "s1", agent="two")
    driver.run("get_state", {}, "s1", agent="two")
    refused = driver.run("click", {"element": other}, "s1", agent="one")
    assert refused["ok"] is False and refused["reason_code"] == "element_gone" and "Send" in refused["page"]
    # Two connections later the ref cannot be told apart at all, and it says so.
    driver.run("get_state", {}, "s1", agent="three")
    for _ in range(2):
        driver._on_owner(driver._disconnect)
        driver.run("get_state", {}, "s1", agent="two")
    refused = driver.run("click", {"element": "e2"}, "s1", agent="three")
    assert refused["reason_code"] == "element_gone" and "earlier look" in refused["error"]


def test_a_held_tab_a_chooser_a_recording_and_a_script_each_keep_the_connection(driver, monkeypatch):
    monkeypatch.setattr(tabs, "APP_IDLE_SECONDS", 0.3)
    monkeypatch.setattr(tabs, "DRIVER_LOOK_SECONDS", 0.1)
    assert driver.run("get_state", {}, "s1")["ok"]
    pid = process_of(driver)

    with tabs.batch():
        driver.run("get_state", {}, "s1")
        assert not ends(pid, 1.0)

    opened = driver.run("click", {"role": "button", "name": "Up"}, "s1")
    assert opened.get("file_chooser"), opened
    assert not ends(pid, 1.0)
    driver._find(opened["tab"]).chooser = None

    monkeypatch.setattr(video, "run", lambda *_a: {"ok": True, "max_duration": 1.5})
    driver.run("start_video_recording", {}, "s1")
    assert not ends(pid, 1.0)

    answers = []
    script = threading.Thread(target=lambda: answers.append(driver.run(
        "evaluate", {"script": "new Promise(done => setTimeout(() => done('late'), 1200))"}, "s1")))
    script.start()
    assert not ends(pid, 1.0)
    script.join(20)
    assert answers[0]["ok"] and "late" in str(answers[0])
    assert ends(pid)


def test_a_process_that_grew_too_large_is_replaced_after_an_action(driver, monkeypatch):
    monkeypatch.setattr(tabs, "DRIVER_LOOK_SECONDS", 0.0)
    assert driver.run("get_state", {}, "s1")["ok"]
    pid = process_of(driver)
    assert not ends(pid, 0.5)
    assert driver._on_owner(driver._driver_bytes) > 10 << 20
    monkeypatch.setattr(tabs, "DRIVER_MEMORY_LIMIT", 1 << 20)
    assert driver.run("get_state", {}, "s1")["ok"]
    assert ends(pid)
