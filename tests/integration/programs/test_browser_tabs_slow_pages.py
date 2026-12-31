"""The tab driver on pages that do not answer: what it sends, what it reports and how long it takes."""
import time

import pytest

from openprogram.programs.applications.browser import tabs

pytestmark = pytest.mark.browser
_PAGES = {
    "/covered": "<button onclick='done.textContent=1'>Go</button><p id=done></p><div style='position:fixed;inset:0'>veil</div>",
    "/moving": "<style>@keyframes m{to{left:300px}}button{position:absolute;animation:m 1s infinite alternate}</style>"
               "<button onclick='done.textContent=&quot;hit&quot;'>Go</button><p id=done></p>",
    "/away": "<button onclick='location.href=&quot;/never&quot;'>Go</button>",
    "/frame": "<button>Go</button><iframe src='/never'></iframe>",
}


@pytest.fixture
def driven(monkeypatch):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    driver, never = tabs.Driver(), []

    def answer(route):
        page = _PAGES.get(route.request.url.removeprefix("https://x.test"))
        if page is None:
            never.append(route)  # its server never answers
        else:
            route.fulfill(content_type="text/html", body=page)

    def start():
        driver._playwright = sync_playwright().start()
        driver._own = driver._playwright.chromium.launch()
        driver._own_context = driver._own.new_context()
        driver._own_context.route("**/*", answer)
        driver._own_adopt(driver._own_context.new_page())
    driver._on_owner(start)
    tab = driver._remember(driver._on_owner(driver._own_surfaces)[0])
    monkeypatch.setattr(driver, "_tab", lambda name, session: tab)
    yield lambda action, **args: driver.run(action, args, "s1")
    driver._on_owner(driver._own_stop)
    driver._owner.shutdown()


def test_pages_that_do_not_answer_never_hold_the_driver(driven):
    go = {"role": "button", "name": "Go"}
    driven("navigate", url="https://x.test/covered")
    covered = driven("click", **go)
    assert covered["reason_code"] == "not_actionable" and "intercepts pointer events" in covered["error"]
    driven("navigate", url="https://x.test/moving")
    assert "hit" in str(driven("click", **go))
    driven("navigate", url="https://x.test/frame")
    began = time.monotonic()
    assert driven("click", **go)["ok"] and time.monotonic() - began < 5
    driven("navigate", url="https://x.test/away")
    began = time.monotonic()
    left = driven("click", **go)
    assert left["ok"] and "still loading https://x.test/never" in left["note"]
    assert driven("evaluate", script="1")["reason_code"] == "page_not_ready"
    assert time.monotonic() - began < 9
    assert driven("navigate", url="https://x.test/moving")["ok"]
