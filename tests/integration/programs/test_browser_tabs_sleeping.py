"""Integration tests for listing and waking sleeping built-in browser tabs (Work Order B6)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.programs.applications.browser import pages, tabs
from openprogram.programs.tools.computer_use.computer_use import errors as cu_errors
from openprogram.programs.tools.computer_use.computer_use.providers.browser import built_in
from openprogram.runtime.conversation import surface_context

LIVE_PAGE_CAP = 8


class _FakeChannel:
    def __init__(self, page: "_FakePage") -> None:
        self._page = page

    def send(self, method: str, _timeout: float, params: dict) -> str:
        assert method == "ariaSnapshot"
        return self._page.snapshot_text


class _FakeFrame:
    def __init__(self, page: "_FakePage") -> None:
        self._channel = _FakeChannel(page)
        self._timeout = 1000.0


class _FakeImpl:
    def __init__(self, page: "_FakePage") -> None:
        self._main_frame = _FakeFrame(page)

    def aria_snapshot(self, *, mode: str = "default") -> str:  # noqa: ARG002
        return ""


class _FakeLocator:
    def __init__(self, page: "_FakePage", selector: str) -> None:
        self._page = page
        self._selector = selector

    def count(self) -> int:
        return 1

    def click(self, **_kwargs) -> None:
        self._page.clicks.append(self._selector)

    def fill(self, text: str) -> None:
        self._page.fills.append((self._selector, text))

    def scroll_into_view_if_needed(self, **_kwargs) -> None:
        pass

    def bounding_box(self, **_kwargs) -> dict:
        return {"x": 10.0, "y": 20.0, "width": 80.0, "height": 30.0}

    def evaluate(self, _script: str, *_args):
        return "text"


class _FakeMouse:
    def __init__(self, page: "_FakePage") -> None:
        self._page = page

    def click(self, x: float, y: float, **_kwargs) -> None:
        self._page.mouse_clicks.append((x, y))


class _FakePage:
    def __init__(self, url: str, title: str, snapshot_text: str) -> None:
        self.url = url
        self._title = title
        self.snapshot_text = snapshot_text
        self._closed = False
        self._impl_obj = _FakeImpl(self)
        self.clicks: list[str] = []
        self.fills: list[tuple[str, str]] = []
        self.mouse_clicks: list[tuple[float, float]] = []
        self.mouse = _FakeMouse(self)
        self.context = SimpleNamespace(new_cdp_session=lambda _p: SimpleNamespace(send=lambda *_a, **_k: {}, detach=lambda: None))

    def is_closed(self) -> bool:
        return self._closed

    def set_default_timeout(self, _ms: int) -> None:
        pass

    def on(self, _event: str, _handler) -> None:
        pass

    def remove_listener(self, _event: str, _handler) -> None:
        pass

    def _sync(self, value):
        return value

    def title(self) -> str:
        return self._title

    def wait_for_load_state(self, _state: str, timeout: int = 1000) -> None:
        pass

    def wait_for_timeout(self, _ms: int) -> None:
        pass

    def goto(self, url: str, **_kwargs) -> None:
        self.url = url
        self._title = f"Navigated {url}"
        self.snapshot_text = f'- heading "{self._title}" [ref=e1]'

    def evaluate(self, script: str, *_args):
        if "window.innerWidth" in script and "scrollX" in script:
            return [1280, 0, 0]
        if "window.innerWidth" in script:
            return {"width": 1280, "height": 720}
        if "input[type=password]" in script:
            return []
        return f"eval:{script}"

    def evaluate_handle(self, script: str):
        return SimpleNamespace(dispose=lambda: None, evaluate=lambda *_args: False)

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def get_by_role(self, role: str, name: str = "", exact: bool = True) -> _FakeLocator:
        return _FakeLocator(self, f"{role}:{name}")


class _SimulatedApp:
    """In-memory Electron-like App with LIVE_PAGE_CAP=8 sleeping eviction."""

    def __init__(self, driver: tabs.Driver, tab_specs: list[tuple[str, str, str, bool]], *, cap: int = LIVE_PAGE_CAP) -> None:
        self.driver = driver
        self.cap = cap
        self.wake_calls: list[str] = []
        self.generation = 0
        self.tabs: dict[str, dict] = {}
        self.live_order: list[str] = []
        self.visible_by_session: dict[str, set[str]] = {}
        for tab_id, title, url, asleep in tab_specs:
            self.tabs[tab_id] = {
                "tab_id": tab_id,
                "title": title,
                "url": url,
                "asleep": asleep,
                "target_id": "" if asleep else self._make_target(tab_id, url, title),
            }
            if not asleep:
                self.live_order.append(tab_id)

    def _make_target(self, tab_id: str, url: str, title: str) -> str:
        self.generation += 1
        target_id = f"T-{tab_id}-{self.generation}"
        page = _FakePage(url, title, f'- button "Submit {title}" [ref=e1]')
        self.driver._pages[target_id] = page
        return target_id

    def put_to_sleep(self, tab_id: str) -> None:
        info = self.tabs[tab_id]
        old_target = info["target_id"]
        if old_target and old_target in self.driver._pages:
            self.driver._pages[old_target]._closed = True
            self.driver._pages.pop(old_target, None)
        info["asleep"] = True
        info["target_id"] = ""
        if tab_id in self.live_order:
            self.live_order.remove(tab_id)

    def wake_one(self, tab_id: str) -> None:
        self.wake_calls.append(tab_id)
        info = self.tabs.get(tab_id)
        if not info or not info["asleep"]:
            return
        while len(self.live_order) >= self.cap:
            evicted = self.live_order.pop(0)
            self.put_to_sleep(evicted)
        info["asleep"] = False
        info["target_id"] = self._make_target(tab_id, info["url"], info["title"])
        self.live_order.append(tab_id)

    def capture(self, _context=None, *, wait: bool = True, wake_tab_id: str = "") -> dict:  # noqa: ARG002
        if wake_tab_id:
            self.wake_one(wake_tab_id)
        session = (tabs._VIEWER.get() or tabs._conversation()).split("/", 1)[0]
        allowed = self.visible_by_session.get(session)
        surfaces = []
        sleeping_pages = []
        for info in self.tabs.values():
            if allowed is not None and info["tab_id"] not in allowed:
                continue
            if info["asleep"]:
                sleeping_pages.append({
                    "window_id": "main",
                    "tab_id": info["tab_id"],
                    "title": info["title"],
                    "origin": info["url"],
                    "opener_tab_id": "",
                })
            else:
                surfaces.append({
                    "window_id": "main",
                    "tab_id": info["tab_id"],
                    "target_id": info["target_id"],
                    "binding_id": f"bind-{info['target_id']}",
                    "title": info["title"],
                    "origin": info["url"],
                    "visible": False,
                    "focused": False,
                })
        return {
            "window_id": "main",
            "surfaces": surfaces,
            "sleeping_pages": sleeping_pages,
        }


def _make_driver(monkeypatch, tmp_path, specs, *, cap: int = LIVE_PAGE_CAP):
    drv = tabs.Driver()
    app = _SimulatedApp(drv, specs, cap=cap)
    monkeypatch.setattr(pages, "resource_db_path", lambda: tmp_path / "resources.db")
    monkeypatch.setattr(surface_context, "current", lambda: None)
    monkeypatch.setattr(surface_context, "capture_pages_for_listing", app.capture)
    monkeypatch.setattr(drv, "_app_may_come_back", lambda: True)
    monkeypatch.setattr(drv, "_connect", lambda: None)
    monkeypatch.setattr(drv, "_disconnect", lambda: None)
    monkeypatch.setattr(drv, "_scan", lambda target_id: drv._pages.get(target_id))
    return drv, app


def test_list_tabs_includes_sleeping_tabs_without_waking_and_renders_asleep(monkeypatch, tmp_path):
    specs = [
        ("w:awake", "Awake Page", "https://awake.test", False),
        ("w:sleep1", "Sleep One", "https://sleep1.test", True),
        ("w:sleep2", "Sleep Two", "https://sleep2.test", True),
    ]
    drv, app = _make_driver(monkeypatch, tmp_path, specs)
    try:
        listed = drv.run("list_tabs", {"all": True}, "s1")
        assert listed["ok"] is True
        assert app.wake_calls == [], "list_tabs must never wake sleeping tabs"
        by_title = {row["title"]: row for row in listed["tabs"]}
        assert set(by_title) == {"Awake Page", "Sleep One", "Sleep Two"}
        assert by_title["Awake Page"].get("asleep") is not True
        assert by_title["Sleep One"]["asleep"] is True
        assert by_title["Sleep Two"]["asleep"] is True

        rendered = built_in.render(listed)
        assert "(asleep)" in rendered
        for line in rendered.splitlines():
            if "Sleep One" in line or "Sleep Two" in line:
                assert "(asleep)" in line
            if "Awake Page" in line:
                assert "(asleep)" not in line
    finally:
        drv._owner.shutdown()


def test_get_state_wakes_only_target_sleeping_tab_and_includes_reload_notice(monkeypatch, tmp_path):
    from openprogram.programs.tools.computer_use.computer_use import trace
    from openprogram.runtime.agent.tool_execution import ToolReturn

    specs = [
        ("w:sleep1", "Sleep One", "https://sleep1.test", True),
        ("w:sleep2", "Sleep Two", "https://sleep2.test", True),
    ]
    drv, app = _make_driver(monkeypatch, tmp_path, specs)
    try:
        list_trace = trace.Trace(form="action", family="browser", target="built_in")
        with trace.using(list_trace):
            listed = drv.run("list_tabs", {"all": True}, "s1")
        assert "recovered" not in list_trace.payload(ToolReturn(text="ok"))
        sleep1_id = next(row["tab"] for row in listed["tabs"] if row["title"] == "Sleep One")

        wake_trace = trace.Trace(form="action", family="browser", target="built_in")
        with trace.using(wake_trace):
            state = drv.run("get_state", {"tab": sleep1_id}, "s1")
        assert state["ok"] is True
        assert app.wake_calls == ["w:sleep1"], "must wake only the requested sleeping tab"
        assert app.tabs["w:sleep2"]["asleep"] is True
        assert "Submit Sleep One" in state["page"]
        assert "note" in state and "asleep" in state["note"].lower() and "reloaded" in state["note"].lower()
        assert wake_trace.payload(ToolReturn(text="ok"))["recovered"] == "wake_page"

        awake_trace = trace.Trace(form="action", family="browser", target="built_in")
        with trace.using(awake_trace):
            again = drv.run("get_state", {"tab": sleep1_id}, "s1")
        assert again["ok"] is True
        assert "recovered" not in awake_trace.payload(ToolReturn(text="ok"))
    finally:
        drv._owner.shutdown()


def test_navigate_and_evaluate_proceed_after_wake_with_reload_notice(monkeypatch, tmp_path):
    specs = [
        ("w:nav", "Nav Sleep", "https://nav.test", True),
        ("w:eval", "Eval Sleep", "https://eval.test", True),
    ]
    drv, app = _make_driver(monkeypatch, tmp_path, specs)
    try:
        listed = drv.run("list_tabs", {"all": True}, "s1")
        nav_id = next(row["tab"] for row in listed["tabs"] if row["title"] == "Nav Sleep")
        eval_id = next(row["tab"] for row in listed["tabs"] if row["title"] == "Eval Sleep")

        nav = drv.run("navigate", {"tab": nav_id, "url": "https://dest.test"}, "s1")
        assert nav["ok"] is True
        assert nav["url"] == "https://dest.test"
        assert "asleep" in nav.get("note", "").lower()

        ev = drv.run("evaluate", {"tab": eval_id, "script": "1 + 1"}, "s1")
        assert ev["ok"] is True
        assert "asleep" in ev.get("note", "").lower()
        assert app.wake_calls == ["w:nav", "w:eval"]
    finally:
        drv._owner.shutdown()


def test_click_by_element_or_coords_on_sleeping_tab_returns_element_gone_without_clicking(monkeypatch, tmp_path):
    specs = [
        ("w:btn", "Button Page", "https://btn.test", True),
        ("w:xy", "Coord Page", "https://xy.test", True),
    ]
    drv, app = _make_driver(monkeypatch, tmp_path, specs)
    try:
        listed = drv.run("list_tabs", {"all": True}, "s1")
        btn_id = next(row["tab"] for row in listed["tabs"] if row["title"] == "Button Page")
        xy_id = next(row["tab"] for row in listed["tabs"] if row["title"] == "Coord Page")

        click_el = drv.run("click", {"tab": btn_id, "element": "e1"}, "s1")
        assert click_el["ok"] is False
        assert click_el["reason_code"] == "element_gone"
        assert isinstance(built_in.failure(click_el, built_in.render), cu_errors.ElementGone)
        assert "page" in click_el and "Submit Button Page" in click_el["page"]
        woken_btn_page = drv._pages[app.tabs["w:btn"]["target_id"]]
        assert woken_btn_page.clicks == [], "must not click after waking from sleep"

        click_xy = drv.run("click", {"tab": xy_id, "x": 50, "y": 50}, "s1")
        assert click_xy["ok"] is False
        assert click_xy["reason_code"] == "element_gone"
        assert isinstance(built_in.failure(click_xy, built_in.render), cu_errors.ElementGone)
        woken_xy_page = drv._pages[app.tabs["w:xy"]["target_id"]]
        assert woken_xy_page.mouse_clicks == [], "must not click coordinates after waking from sleep"
    finally:
        drv._owner.shutdown()


def test_tab_going_to_sleep_mid_session_recovers_on_get_state_and_rejects_stale_click(monkeypatch, tmp_path):
    specs = [("w:mid", "Mid Page", "https://mid.test", False)]
    drv, app = _make_driver(monkeypatch, tmp_path, specs)
    try:
        first = drv.run("get_state", {}, "s1")
        assert first["ok"] is True
        tab_id = first["tab"]

        # Tab goes to sleep while idle between calls.
        app.put_to_sleep("w:mid")

        # Stale element click must refresh -> wake -> return ELEMENT_GONE without clicking.
        stale = drv.run("click", {"tab": tab_id, "element": "e1"}, "s1")
        assert stale["ok"] is False
        assert stale["reason_code"] == "element_gone"
        woken_page = drv._pages[app.tabs["w:mid"]["target_id"]]
        assert woken_page.clicks == []

        # Put to sleep again; get_state recovers automatically with reload notice.
        app.put_to_sleep("w:mid")
        recovered = drv.run("get_state", {"tab": tab_id}, "s1")
        assert recovered["ok"] is True
        assert "asleep" in recovered.get("note", "").lower()
    finally:
        drv._owner.shutdown()


def test_only_tabs_visible_to_this_conversation_can_be_woken(monkeypatch, tmp_path):
    specs = [
        ("w:mine", "Mine", "https://mine.test", True),
        ("w:private", "Private", "https://private.test", True),
    ]
    drv, app = _make_driver(monkeypatch, tmp_path, specs)
    app.visible_by_session = {
        "s-owner": {"w:mine", "w:private"},
        "s-other": {"w:mine"},
    }
    try:
        # Owner lists both tabs so both exist in Driver._tabs.
        owner_list = drv.run("list_tabs", {"all": True}, "s-owner")
        private_id = next(row["tab"] for row in owner_list["tabs"] if row["title"] == "Private")

        # Other conversation tries to access Private by its tab id or an arbitrary id.
        for bad_target in (private_id, "t9999", "w:private"):
            res = drv.run("get_state", {"tab": bad_target}, "s-other")
            assert res["ok"] is False
            assert res["reason_code"] == "tab_not_found"
        assert app.wake_calls == [], "unauthorized or unknown tab ids must never trigger wake"
    finally:
        drv._owner.shutdown()


def test_ten_tabs_with_live_cap_eight_lists_all_and_reads_each_sequentially(monkeypatch, tmp_path):
    specs = [
        (f"w:tab-{i}", f"Tab {i}", f"https://tab{i}.test", i >= LIVE_PAGE_CAP)
        for i in range(10)
    ]
    drv, app = _make_driver(monkeypatch, tmp_path, specs, cap=LIVE_PAGE_CAP)
    try:
        listed = drv.run("list_tabs", {"all": True}, "s1")
        assert len(listed["tabs"]) == 10
        assert app.wake_calls == []

        for row in listed["tabs"]:
            state = drv.run("get_state", {"tab": row["tab"]}, "s1")
            assert state["ok"] is True
            assert f"Submit {row['title']}" in state["page"]
            assert len(app.live_order) <= LIVE_PAGE_CAP

        listed_after = drv.run("list_tabs", {"all": True}, "s1")
        assert len(listed_after["tabs"]) == 10
    finally:
        drv._owner.shutdown()
