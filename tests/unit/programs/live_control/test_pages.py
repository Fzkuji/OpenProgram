"""Live Control's steps in OpenProgram's own browser: the lines, the calls they become and the questions asked."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram.programs.applications.live_control.commands import Rejected, parse_line
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.pages import MAX_TEXT, Pages
from tests.support.screen_targets import user_browsers


def _tab(window_id, tab_id):
    return SimpleNamespace(window_id=window_id, tab_id=tab_id, title="", origin="https://a.test")


@pytest.fixture
def browser(monkeypatch):
    """The browser application as the tool finds it, with a driver that notes what it is asked."""
    from contextlib import contextmanager, nullcontext

    from openprogram.host.resources import desktop_link
    from openprogram.programs.tools.computer_use.computer_use.providers.browser import built_in
    from openprogram.runtime.conversation import surface_context

    state = SimpleNamespace(
        calls=[], shown=[], agents=[], forgotten=[], windows=["main"], opened_in=[],
        rows=[{"tab": "t1", "shown": "visible", "focused": True}],
        known={"t1": _tab("main", "w1")}, answers={},
        answer={"ok": True, "tab": "t1", "url": "https://a.test/", "page": '- button "Send" [ref=e3]'})

    class Driver:
        def run(self, action, args, session, agent=""):
            state.calls.append((action, args, session))
            if action == "create_tab":
                state.opened_in.append((surface_context.current() or {}).get("origin_window_id"))
            if action == "list_tabs":
                return {"ok": True, "tabs": list(state.rows)}
            return dict(state.answers.get(action, state.answer))

        def known(self, name):
            return state.known.get(name)

        def current_tab(self, *_args):
            return ""

        def seen_address(self, *_args):
            return "https://a.test/", ""

    @contextmanager
    def apart(agent):
        state.agents.append(agent)
        yield

    service = SimpleNamespace(tabs=SimpleNamespace(driver=Driver, batch=nullcontext, apart=apart, forget=state.forgotten.append),
                              extension=user_browsers())
    monkeypatch.setattr(built_in, "service", lambda: service)
    monkeypatch.setattr(desktop_link, "registered_desktop_windows", lambda: [(object(), name, 1) for name in state.windows])
    monkeypatch.setattr(surface_context, "show_page",
                        lambda *args: state.shown.append(args) or {"ok": True})
    return state


def said(browser, *lines, pages=None):
    """What the lines answer, one after another in one session, and the calls after the first listing."""
    pages = pages or Pages("conv")
    return [pages.run(parse_line(line)) for line in lines], [call for call in browser.calls if call[0] != "list_tabs"]


@pytest.mark.parametrize(("line", "action", "wanted"), [
    ("page tabs", "list_tabs", {"all": True}),
    ('page open "https://a.test"', "create_tab", {"url": "https://a.test"}),
    ('page go "https://a.test"', "navigate", {"url": "https://a.test"}),
    ("page read", "get_state", {"include": "tree", "full": True}),
    ("page read t7", "get_state", {"tab": "t7"}),
    ('page find "price"', "find", {"text": "price"}),
    ("page click e12", "click", {"element": "e12"}),
    ('page type e3 "Ada" submit', "type_text", {"element": "e3", "text": "Ada", "submit": True}),
    ("page press cmd+a", "press_key", {"key": "super+a"}),
    ("page scroll down", "scroll", {"direction": "down"}),
    ("page back", "back", {}),
    ("page forward", "forward", {}),
    ("page reload", "reload", {}),
    ("page close t7", "close_tab", {"tab": "t7"}),
])
def test_each_line_becomes_one_call_the_browser_takes(browser, line, action, wanted):
    done = Pages("conv").run(parse_line(line))
    assert done.ok, done.text
    called, args, session = browser.calls[-1]
    assert (called, session) == (action, "conv") and wanted.items() <= args.items()


@pytest.mark.parametrize("line", ["page", "page open", "page click", "page click 10 20", 'page type e3', "page scroll",
                                  "page scroll sideways", "page tabs now", "page more 2", "page fly"])
def test_a_line_that_is_none_is_explained(line):
    assert isinstance(parse_line(line), Rejected)


def test_the_model_gets_the_page_and_an_error_says_what_went_wrong_first(browser):
    executor = LiveExecutor(mode="background")
    executor.pages = Pages("conv")
    done = asyncio.run(executor.execute(parse_line("page read"), None))
    assert done.ok and done.via == "page" and "[ref=e3]" in done.observed["page"]
    browser.answer = {"ok": False, "reason_code": "element_gone", "error": "e9 is not there", "page": "- text"}
    failed = asyncio.run(executor.execute(parse_line("page click e9"), None))
    assert not failed.ok and "e9 is not there" in failed.error and "\n" not in failed.error


def test_a_page_is_neither_read_nor_operated_in_guide_mode(browser):
    executor = LiveExecutor(mode="dry-run")
    executor.pages = Pages("conv")
    assert asyncio.run(executor.execute(parse_line("page click e3"), None)).via == "dry-run" and browser.calls == []


def test_the_first_step_takes_the_page_in_front_and_the_session_stays_on_its_tab(browser):
    browser.rows = [{"tab": "t1", "shown": "background", "current": True},
                    {"tab": "t5", "shown": "visible", "focused": True},
                    {"tab": "t6", "shown": "visible", "focused": True}]
    browser.known = {"t5": _tab("other", "w5"), "t6": _tab("main", "w6")}
    browser.answer["tab"] = "t6"
    _, calls = said(browser, "page read", "page click e3", pages=Pages("conv", "main"))
    assert [args["tab"] for _, args, _ in calls] == ["t6", "t6"]
    assert [call[0] for call in browser.calls].count("list_tabs") == 1
    # Beside the conversation's own turns, not as them.
    assert set(browser.agents) == {"conv\nlive-control"}


def test_a_closed_tab_is_left_for_the_page_in_front(browser):
    pages = Pages("conv")
    browser.answers["close_tab"] = {"ok": True, "tab": "t1", "done": "closed the tab"}
    said(browser, "page read", "page close t1", pages=pages)
    browser.rows, browser.answer["tab"] = [{"tab": "t2", "shown": "visible"}], "t2"
    browser.known = {"t2": _tab("main", "w2")}
    said(browser, "page read", pages=pages)
    assert browser.calls[-1][1]["tab"] == "t2"
    # Closed by the user meanwhile: the step fails and the next one is on the page in front.
    browser.known, browser.rows = {}, [{"tab": "t3", "shown": "visible"}]
    browser.answers["back"] = {"ok": False, "reason_code": "tab_not_found", "error": "there is no tab t2"}
    (gone, read), _ = said(browser, "page back", "page read", pages=pages)
    assert not gone.ok and read.ok and browser.calls[-1][1]["tab"] == "t3"


def test_a_page_opens_in_the_window_of_the_session_and_is_shown(browser):
    browser.windows = ["second", "main"]
    said(browser, 'page open "https://a.test"')
    said(browser, 'page open "https://a.test"', pages=Pages("conv", "second"))
    said(browser, 'page open "https://a.test"', pages=Pages("conv", "closed"))
    assert browser.opened_in == ["main", "second", "main"]
    assert browser.shown == [("main", "w1", "conv")] * 3
    browser.windows = []
    said(browser, 'page open "https://a.test"')
    assert browser.opened_in[-1] is None


def test_a_click_that_opens_a_tab_goes_to_it(browser):
    browser.known["t2"] = _tab("main", "w2")
    browser.answers["click"] = {"ok": True, "tab": "t1", "url": "https://a.test/", "opened": [{"tab": "t2", "title": "B"}]}
    browser.answer = {"ok": True, "tab": "t2", "url": "https://b.test/", "page": '- heading "B"'}
    (clicked, _), calls = said(browser, "page click e3", "page find B")
    assert "opened a new tab" in clicked.text and 'heading "B"' in clicked.text
    assert [(name, args["tab"]) for name, args, _ in calls] == [("click", "t1"), ("get_state", "t2"), ("find", "t2")]
    assert browser.shown == [("main", "w2", "conv")]
    # Several: the model chooses, in the words of these lines.
    browser.answers["click"]["opened"] = [{"tab": "t2"}, {"tab": "t3"}]
    (clicked,), _ = said(browser, "page click e3")
    assert "page read t3" in clicked.text and "title=" not in clicked.text


def test_a_long_page_is_read_in_parts(browser):
    lines = [f'- text "line {number}"' for number in range(2000)]
    browser.answer = {"ok": True, "tab": "t1", "page": "\n".join(lines)}
    pages = Pages("conv")
    (first,), _ = said(browser, "page read", pages=pages)
    parts, asked = [first], len(browser.calls)
    while "page more" in parts[-1].text:
        parts.append(pages.run(parse_line("page more")))
    assert len(parts) > 2 and all(part.ok and len(part.text) < MAX_TEXT + 100 for part in parts)
    assert [line for part in parts for line in part.text.splitlines() if line.startswith("- text")] == lines
    assert len(browser.calls) == asked
    done = pages.run(parse_line("page more"))
    assert not done.ok and "page read" in done.text


def test_the_end_of_a_session_forgets_its_tab(browser):
    Pages("conv").close()
    assert browser.forgotten == ["conv\nlive-control"]
