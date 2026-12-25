"""The interaction scenarios: what a person does, and what each step costs.

A *flow* is one browser page walked through a fixed sequence of steps
against the replayed backend; each measured step is a scenario with its
own budget. A flow runs once per scale (N and 10N) in its own browser.

Per scenario the page reports:

    renders.<Part>     commits in which a component of that shell part rendered
    components.<Part>  component renders inside it (see probe.js)
    api, ws, external  requests sent: /api calls, socket actions, other hosts
    chunks             script chunks fetched
    storage_writes     localStorage.setItem calls; storage_bytes their size
    forced_layouts     layouts run inside script (trace events), forced_styles likewise
    long_tasks         tasks over 50 ms
    dom_nodes          elements in the document after the step settles, but
                       scripts and links: how many of those there are is the bundler's doing
    transcript_nodes   the part of them in the open transcript (the flows about its length)
    list_nodes         the part of them in the sidebar's conversation list (the flows about its length)
    js_calls           function calls the page made (the flows about long lists): work that
                       renders nothing and shows on no other count
    transcript_added   elements put into it during the step; a text drawn again counts whole
    restyled           elements whose style was worked out again, each time it was
    render_passes      surfaces the compositor drew (the step that waits): one a frame, one
                       more for every mask, blend and rounded clip around what moves
    wall_ms            from the action to the next painted frame after it is visible
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .replay import ORIGIN, Backend
from .world import SCALES, World

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CPU_THROTTLE = 4
VIEWPORT = {"width": 1512, "height": 900}
CHROMIUM_ARGS = ["--disable-features=LocalNetworkAccessChecks,BlockInsecurePrivateNetworkRequests,"
                 "PrivateNetworkAccessSendPreflights", "--js-flags=--expose-gc"]
SETTINGS_TABS = ["general", "permissions", "features", "appearance", "providers", "usage", "memory", "machines", "versions",
                 "browser", "channels", "harnesses", "import", "keyboard", "search", "voice", "backup", "hooks", "storage",
                 "shares"]
# Shell routes opened by the route scenarios; Settings and the chat have their own.
PAGE_ROUTES = ["agents", "applications", "chats", "functions", "history", "knowledge", "mcp", "memory", "pending",
               "plugins", "programs", "projects", "research", "scheduler", "skills", "tasks"]
MEMORY_SWITCHES = 50
# Turns that arrive in the open conversation, as a multiple of the scale's
# own: at N the history window is already full, at 10N it turned over ten times.
GROWTH = 5
# Tool steps of the long reply, likewise.
REPLY_STEPS = 2
# Changes that reach a list of conversations while a scenario watches it.
LIST_UPDATES = 40
# Steps of a run that reach Activity while it shows, and the time between two.
RUN_UPDATES = 10
RUN_UPDATE_MS = 1200
# Text frames of the long text, likewise.
REPLY_DELTAS = 10
# How long the step that waits for a reply's first word looks on.
WAIT_MS = 2000
JS_EVENTS = {"FunctionCall", "EvaluateScript", "TimerFire", "FireAnimationFrame", "EventDispatch",
             "FireIdleCallback", "v8.callFunction", "RunMicrotasks", "v8.evaluateModule"}


EMPTY = {"parts": {}, "commits": 0, "storage": {"writes": 0, "bytes": 0}, "longTasks": 0}


def title(index: int) -> str:
    return f"Synthetic conversation {index:04d}"


@dataclass
class Scenario:
    name: str
    flow: str
    routes: tuple[str, ...] = ()


def declared() -> list[Scenario]:
    """Every scenario, in run order, with the shell routes each one opens."""
    items = [
        Scenario("cold_start", "chat", ("/chat",)),
        Scenario("type_in_composer", "chat"),
        Scenario("scroll_transcript", "chat"),
        Scenario("stream_reply", "chat"),
        Scenario("switch_chat", "chat"),
        Scenario("open_file_tree", "chat"),
        Scenario("expand_file_tree", "chat"),
        Scenario("open_settings", "settings", ("/settings",)),
    ]
    items += [Scenario(f"settings_{tab}", "settings", (f"/settings/{tab}",)) for tab in SETTINGS_TABS]
    items.append(Scenario("back_to_chat", "settings"))
    items += [Scenario(f"route_{route}", "routes", (f"/{route}",)) for route in PAGE_ROUTES]
    items.append(Scenario("switch_chat_x50", "memory"))
    items += [Scenario("new_turns_in_grown_chat", "growth"), Scenario("wait_in_grown_chat", "growth"),
              Scenario("stream_in_grown_chat", "growth"), Scenario("read_back_in_grown_chat", "growth"),
              Scenario("stream_in_long_reply", "reply"), Scenario("new_steps_in_long_reply", "reply"),
              Scenario("finish_long_reply", "reply"),
              Scenario("session_updates_by_date", "lists"), Scenario("session_updates_by_project", "lists"),
              Scenario("run_updates_in_activity", "activity")]
    return items


@dataclass
class Page:
    """One browser page over the replayed backend, with the measuring helpers."""
    page: object
    cdp: object
    backend: Backend
    world: World
    results: dict = field(default_factory=dict)
    # Per step: the requests, socket actions and storage keys behind its counts.
    details: dict = field(default_factory=dict)
    trace: list = field(default_factory=list)

    # -- page state -------------------------------------------------------
    def snapshot(self) -> dict:
        return self.page.evaluate("""() => {
          const p = window.__opPerf || {};
          return {parts: JSON.parse(JSON.stringify(p.parts || {})), commits: p.commits || 0,
                  storage: Object.assign({}, p.storage || {writes: 0, bytes: 0}),
                  longTasks: (p.longTasks || []).length}
        }""")

    def frames(self, count: int = 2) -> None:
        self.page.evaluate(
            "n => new Promise(r => { const f = k => k ? requestAnimationFrame(() => f(k - 1)) : r(); f(n); })", count)

    def settle(self, quiet_ms: int = 600, limit_ms: int = 8000) -> None:
        """Wait until no request, commit or storage write happened for ``quiet_ms``."""
        deadline = time.monotonic() + limit_ms / 1000
        last, since = None, time.monotonic()
        while time.monotonic() < deadline:
            state = self.page.evaluate("() => [window.__opPerf.commits, window.__opPerf.storage.writes]")
            state = (*state, len(self.backend.http_log), len(self.backend.ws_log))
            if state != last:
                last, since = state, time.monotonic()
            elif (time.monotonic() - since) * 1000 >= quiet_ms:
                return
            self.page.wait_for_timeout(100)

    # -- tracing (forced layouts) -----------------------------------------
    def trace_start(self, categories: tuple[str, ...] = ()) -> None:
        self.trace = []
        self._trace_done = False
        self.cdp.send("Tracing.start", {"traceConfig": {"includedCategories": ["devtools.timeline", *categories],
                                                        "recordMode": "recordAsMuchAsPossible"},
                                        "transferMode": "ReportEvents"})

    def trace_stop(self) -> dict[str, int]:
        self.cdp.send("Tracing.end")
        deadline = time.monotonic() + 20
        while not self._trace_done and time.monotonic() < deadline:
            self.page.wait_for_timeout(50)
        return forced_counts(self.trace)

    # -- one measured step ----------------------------------------------------
    def measure(self, name: str, action: Callable[[], None], ready: Callable[[], None],
                load: bool = False, trace: tuple[str, ...] = ()) -> dict:
        """``load``: the action opens a new document, measured from its navigation start.
        ``trace``: trace categories the step needs besides the timeline."""
        before = EMPTY if load else self.snapshot()
        keys_before = 0 if load else self.page.evaluate("() => (window.__opPerf.storageKeys || []).length")
        started = time.monotonic()
        self.trace_start(trace)
        if not load:
            self.page.evaluate("() => { window.__opPerf.t0 = performance.now(); }")
        action()
        ready()
        self.frames(2)
        wall = self.page.evaluate("() => performance.now() - (window.__opPerf.t0 || 0)")
        self.settle()
        forced = self.trace_stop()
        after = self.snapshot()
        record = metrics(before, after, self.backend.counts_since(started))
        record.update(forced)
        record["dom_nodes"] = self.page.evaluate("() => document.querySelectorAll('*:not(script, link)').length")
        record["wall_ms"] = round(wall)
        self.results[name] = record
        self.details[name] = dict(self.backend.requests_since(started), storage=self.page.evaluate(
            "n => (window.__opPerf.storageKeys || []).slice(n)", keys_before))
        return record

    # -- actions -----------------------------------------------------------------
    def row(self, index: int):
        return self.page.locator("[role=button]", has_text=title(index)).first

    def wait_text(self, text: str, timeout: int = 30000) -> None:
        self.page.get_by_text(text, exact=False).filter(visible=True).first.wait_for(state="visible", timeout=timeout)

    def wait_path(self, path: str) -> None:
        self.page.wait_for_function("p => location.pathname === p", arg=path, timeout=30000)

    def started(self) -> None:
        """Startup is over once the chat's file tree has mounted: it waits on
        the project list, the last startup read."""
        self.page.wait_for_function("() => (window.__opPerf.parts.FileTree || {}).commits > 0", timeout=30000)
        # The transcript widens its overscan 180 ms after any scroll comes to
        # rest; whether startup scrolls depends on timing, so every run ends
        # in the widened state (the state after a person's first scroll).
        self.page.evaluate("() => document.getElementById('chatArea')?.dispatchEvent(new Event('scroll'))")

    def wait_idle_prefetch(self) -> None:
        """Wait for the once-per-start idle page prefetch to finish before measuring
        navigations or follow-up actions, so its 3 s requestIdleCallback timer does
        not fire inside a measured step."""
        self.page.wait_for_function("() => Boolean(window.__opPerf && window.__opPerf.idlePrefetchDone)", timeout=30000)

    def navigate(self, path: str) -> None:
        self.page.evaluate("p => window.__opPerf.navigate(p)", path)


def forced_counts(events: list[dict]) -> dict[str, int]:
    """Layouts and style recalculations that ran inside script on the same thread."""
    spans: dict[tuple, list[tuple[float, float]]] = {}
    layouts: list[tuple[tuple, float, str]] = []
    open_begin: dict[tuple, list[tuple[str, float]]] = {}
    for event in events:
        name, phase = event.get("name"), event.get("ph")
        key = (event.get("pid"), event.get("tid"))
        ts = float(event.get("ts", 0))
        if name in JS_EVENTS:
            if phase == "X":
                spans.setdefault(key, []).append((ts, ts + float(event.get("dur", 0))))
            elif phase == "B":
                open_begin.setdefault(key, []).append((name, ts))
            elif phase == "E" and open_begin.get(key):
                _, begin = open_begin[key].pop()
                spans.setdefault(key, []).append((begin, ts))
        elif name in ("Layout", "UpdateLayoutTree") and phase in ("X", "B"):
            layouts.append((key, ts, name))
    counts = {"forced_layouts": 0, "forced_styles": 0}
    for key, ts, name in layouts:
        if any(start <= ts <= end for start, end in spans.get(key, ())):
            counts["forced_layouts" if name == "Layout" else "forced_styles"] += 1
    return counts


def metrics(before: dict, after: dict, requests: dict[str, int]) -> dict:
    record: dict = {}
    parts = set(before["parts"]) | set(after["parts"])
    for part in sorted(parts):
        old = before["parts"].get(part, {"commits": 0, "components": 0})
        new = after["parts"].get(part, {"commits": 0, "components": 0})
        record[f"renders.{part}"] = new["commits"] - old["commits"]
        record[f"components.{part}"] = new["components"] - old["components"]
    record["commits"] = after["commits"] - before["commits"]
    record.update(requests)
    record["storage_writes"] = after["storage"]["writes"] - before["storage"]["writes"]
    record["storage_bytes"] = after["storage"]["bytes"] - before["storage"]["bytes"]
    record["long_tasks"] = after["longTasks"] - before["longTasks"]
    return record


# -- flows --------------------------------------------------------------------
def flow_chat(p: Page) -> None:
    world, page = p.world, p.page
    last = world.turn_count(world.long_session) - 1
    p.measure("cold_start", lambda: page.goto(ORIGIN + "/chat"),
              lambda: (p.wait_text(f"Question {last}:"), p.row(1).wait_for(state="visible"), p.started()),
              load=True)
    p.wait_idle_prefetch()
    editor = page.locator(".cm-content[id^=composer-chat-input]")
    text = "Check why the sidebar renders on every keystroke"
    editor.click()
    p.settle()
    p.measure("type_in_composer", lambda: page.keyboard.type(text),
              lambda: page.wait_for_function("t => document.querySelector('.cm-content[id^=composer-chat-input]').textContent.includes(t)", arg=text))
    page.keyboard.press("Meta+A")
    page.keyboard.press("Backspace")
    p.settle()

    def scroll_up() -> None:
        for _ in range(12):
            page.evaluate("() => { const s = document.getElementById('chatArea'); s.scrollTop = Math.max(0, s.scrollTop - 1500); }")
            p.frames(3)
    p.measure("scroll_transcript", scroll_up, lambda: None)
    # Back to the live end the way a person does: the "Jump to latest" button
    # once older pages replaced the newest ones, else scrolling down.
    latest = page.get_by_label("Jump to latest").filter(visible=True)
    newest = page.get_by_text(f"Question {last}:").filter(visible=True)
    for _ in range(6):
        if latest.count():
            latest.first.click()
        else:
            page.evaluate("() => { const s = document.getElementById('chatArea'); s.scrollTop = s.scrollHeight; }")
        p.settle()
        if newest.count() and not latest.count():
            break
    p.wait_text(f"Question {last}:")

    frames = world.stream_frames(world.long_session, 300)

    def stream() -> None:
        for start in range(0, len(frames), 5):
            p.backend.push(frames[start:start + 5])
            p.frames(1)
    p.measure("stream_reply", stream, lambda: p.wait_text("Stream a long answer."))
    p.measure("switch_chat", lambda: p.row(1).click(), lambda: p.wait_text(f"Question {world.turn_count(world.session_ids()[1]) - 1}:"))
    files = page.locator('[role=button][data-view="files"]')
    path = ""
    first = world.deep_path(1)[0]
    p.measure("open_file_tree", lambda: files.click(), lambda: tree_item(page, f"{first}/").wait_for(state="visible"))

    def expand() -> None:
        nonlocal path
        names = world.deep_path(world.scale.tree_depth)
        for depth, name in enumerate(names):
            path += f"{name}/"
            node = tree_item(page, path)
            # The row's own click: deep rows are truncated and shift as the
            # list grows, so a pointer click can land on the row below.
            node.wait_for(state="attached", timeout=30000)
            # At the top of the (virtualized) list, so the rows it opens are drawn.
            node.evaluate("element => { element.scrollIntoView({block: 'start'}); element.click(); }")
            if depth + 1 < len(names):
                tree_item(page, f"{path}{names[depth + 1]}/").wait_for(state="attached", timeout=30000)
    p.measure("expand_file_tree", expand, lambda: None)


def tree_item(page, path: str):
    """A row of the project file tree (a shadow-root list; its names are not text nodes)."""
    return page.locator(f'[role=treeitem][data-item-path="{path}"]').first


def flow_settings(p: Page) -> None:
    page = p.page
    page.goto(ORIGIN + "/chat")
    p.wait_text(title(1))
    p.wait_idle_prefetch()
    p.settle()
    p.measure("open_settings", lambda: page.keyboard.press("Meta+Comma"),
              lambda: page.locator("[data-settings-view]").first.wait_for(state="visible"))
    for tab in SETTINGS_TABS:
        p.measure(f"settings_{tab}", lambda tab=tab: page.locator(f"a[href='/settings/{tab}']").first.click(),
                  lambda tab=tab: p.wait_path(f"/settings/{tab}"))
    p.measure("back_to_chat", lambda: p.row(0).click(),
              lambda: page.wait_for_function("() => location.pathname.startsWith('/s/')", timeout=30000))


def flow_routes(p: Page) -> None:
    page = p.page
    page.goto(ORIGIN + "/chat")
    p.wait_text(title(1))
    p.wait_idle_prefetch()
    p.settle()
    for route in PAGE_ROUTES:
        p.measure(f"route_{route}", lambda route=route: p.navigate(f"/{route}"), lambda route=route: p.wait_path(f"/{route}"))


def flow_memory(p: Page) -> None:
    page = p.page
    page.goto(ORIGIN + "/chat")
    p.wait_text(title(1))
    p.started()
    p.wait_idle_prefetch()
    p.settle()

    def switches() -> None:
        for step in range(MEMORY_SWITCHES):
            index = 1 + step % 5
            p.row(index).click()
            p.wait_text(f"Question {p.world.turn_count(p.world.session_ids()[index]) - 1}:")
            p.frames(1)
    record = p.measure("switch_chat_x50", switches, lambda: None)
    p.cdp.send("HeapProfiler.enable")
    for _ in range(3):
        p.cdp.send("HeapProfiler.collectGarbage")
    usage = p.cdp.send("Runtime.getHeapUsage")
    record["heap_mb"] = round(usage["usedSize"] / 1_048_576, 1)


def open_latest(p: Page) -> None:
    """The long conversation, open at its newest turn and at rest."""
    p.page.goto(ORIGIN + "/chat")
    p.wait_text(f"Question {p.world.turn_count(p.world.long_session) - 1}:")
    p.started()
    p.wait_idle_prefetch()
    p.settle()


def push_paced(p: Page, frames: list[dict], per_frame: int = 1) -> None:
    for start in range(0, len(frames), per_frame):
        p.backend.push(frames[start:start + per_frame])
        p.frames(1)


def measure_transcript(p: Page, name: str, action: Callable[[], None], ready: Callable[[], None],
                       trace: tuple[str, ...] = ()) -> dict:
    p.page.evaluate("""() => {
      window.__opPerf.added = 0;
      window.__opPerf.adding = new MutationObserver((changes) => {
        for (const change of changes) for (const node of change.addedNodes) {
          if (node.nodeType === 1) window.__opPerf.added += 1 + node.getElementsByTagName('*').length;
        }
      });
      window.__opPerf.adding.observe(document.getElementById('chatMessages'), {childList: true, subtree: true});
    }""")
    record = p.measure(name, action, ready, trace=trace)
    record["transcript_nodes"], record["transcript_added"] = p.page.evaluate("""() => {
      window.__opPerf.adding.disconnect();
      return [document.getElementById('chatMessages').getElementsByTagName('*').length, window.__opPerf.added];
    }""")
    record["restyled"] = sum(event.get("args", {}).get("elementCount", 0) for event in p.trace
                             if event.get("name") == "UpdateLayoutTree")
    return record


def flow_growth(p: Page) -> None:
    """A conversation left open while it grows: every turn arrives live."""
    world, session = p.world, p.world.long_session
    open_latest(p)
    left = world.scale.turns * GROWTH
    while left > 0:
        push_paced(p, [world.arriving_turns(session, min(10, left))])
        left -= 10
    p.settle()

    def newest() -> None:
        p.wait_text(f"Question {world.turn_count(session) - 1}:")
    measure_transcript(p, "new_turns_in_grown_chat",
                       lambda: push_paced(p, [world.arriving_turns(session, 1) for _ in range(20)]), newest)
    frames = world.stream_frames(session, 100)
    push_paced(p, frames[:3])
    p.settle()
    # Only the mark of a reply at work moves: nothing arrives, nothing is done,
    # and what the last step set moving in time (the scroll thumb fading) has
    # ended. Animations bound to a scroll position stand still meanwhile.
    p.page.wait_for_function("""() => document.getAnimations().every(a => a.playState !== "running"
      || a.timeline !== document.timeline || a.effect?.getComputedTiming().iterations === Infinity)""")
    waited = measure_transcript(p, "wait_in_grown_chat", lambda: p.page.wait_for_timeout(WAIT_MS), lambda: None,
                                trace=("viz",))
    waited["render_passes"] = sum(event.get("name") == "DirectRenderer::DrawRenderPass" for event in p.trace)
    measure_transcript(p, "stream_in_grown_chat", lambda: push_paced(p, frames[3:-3]), lambda: None)
    push_paced(p, frames[-3:])
    p.settle()

    def read_back() -> None:
        for _ in range(8):
            p.page.evaluate("() => { document.getElementById('chatArea').scrollTop -= 1500; }")
            p.frames(3)
    measure_transcript(p, "read_back_in_grown_chat", read_back, lambda: None)


def count_calls(p: Page, name: str, action: Callable[[], None]) -> dict:
    """Measure a step with every function call of the page counted. Start-up
    work still running would be counted with it, so the page comes to rest first."""
    def calls() -> int:
        scripts = p.cdp.send("Profiler.takePreciseCoverage")["result"]
        return sum(function["ranges"][0]["count"] for script in scripts
                   if script["url"].startswith(ORIGIN) for function in script["functions"])

    p.cdp.send("Profiler.enable")
    p.cdp.send("Profiler.startPreciseCoverage", {"callCount": True, "detailed": False})
    calls()
    for _ in range(40):
        p.page.wait_for_timeout(1000)
        if calls() < 2000:
            break
    record = p.measure(name, action, lambda: None)
    record["js_calls"] = calls()
    p.cdp.send("Profiler.stopPreciseCoverage")
    return record


def flow_lists(p: Page) -> None:
    """Conversations change one at a time while the sidebar lists all of them:
    some gain a mark where they are, some gain activity and move to the top."""
    for grouped, name in (("none", "session_updates_by_date"), ("project", "session_updates_by_project")):
        p.page.goto(ORIGIN + "/chat")
        p.page.evaluate("by => localStorage.setItem('recents_view', JSON.stringify({groupBy: by}))", grouped)
        open_latest(p)
        step = p.world.scale.conversations // LIST_UPDATES
        frames = [p.world.session_update(index * step, moves=index % 2 == 1) for index in range(LIST_UPDATES)]
        record = count_calls(p, name, lambda frames=frames: push_paced(p, frames))
        record["list_nodes"] = p.page.evaluate("() => document.getElementById('convList').getElementsByTagName('*').length")


def flow_activity(p: Page) -> None:
    """The newest run of a conversation with many moves on while Activity shows."""
    open_latest(p)
    p.page.locator('#rightSidebar [role=button][data-view=running]').click()
    p.wait_text("Run the tests")
    p.wait_text(p.world.activity.newest_topic)
    p.settle()

    def moves() -> None:
        for _ in range(RUN_UPDATES):
            p.backend.push([p.world.activity.moved()])
            p.page.wait_for_timeout(RUN_UPDATE_MS)

    count_calls(p, "run_updates_in_activity", moves)


def flow_reply(p: Page) -> None:
    """One reply that has been running for a long time, and goes on."""
    open_latest(p)
    opening, frames = p.world.long_reply_frames(p.world.long_session, p.world.scale.turns * REPLY_STEPS, 100)
    p.backend.push([opening])
    p.wait_text("Work through every step.")
    p.settle()
    measure_transcript(p, "stream_in_long_reply", lambda: push_paced(p, frames), lambda: None)
    steps, end = p.world.long_reply_end(p.world.long_session, opening, frames, 10)
    measure_transcript(p, "new_steps_in_long_reply", lambda: push_paced(p, steps), lambda: None)
    p.backend.push([end])
    p.settle()
    # A reply of one long text, whose end brings the whole text once more.
    written = p.world.stream_frames(p.world.long_session, p.world.scale.turns * REPLY_DELTAS)
    push_paced(p, written[:-3], 50)
    p.settle()
    measure_transcript(p, "finish_long_reply", lambda: push_paced(p, written[-3:]), lambda: None)


FLOWS = {"chat": flow_chat, "settings": flow_settings, "routes": flow_routes, "memory": flow_memory,
         "growth": flow_growth, "reply": flow_reply, "lists": flow_lists,
         "activity": flow_activity}


def run_flow(flow: str, scale: str, out: Path, headless: bool = True) -> dict:
    """Run one flow at one scale in a fresh browser; returns {scenario: metrics}."""
    from playwright.sync_api import sync_playwright

    world = World(SCALES[scale])
    backend = Backend(out, world)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=CHROMIUM_ARGS)
        context = browser.new_context(viewport=VIEWPORT, device_scale_factor=1, locale="en-US",
                                      timezone_id="UTC", color_scheme="light")
        backend.install(context)
        context.add_init_script(path=str(HERE / "probe.js"))
        tabs = json.dumps(json.dumps(world.center_tabs()))
        context.add_init_script(
            "try { if (!localStorage.getItem('centerTabs')) localStorage.setItem('centerTabs', " + tabs + "); } catch {}")
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)[:300]))
        cdp = context.new_cdp_session(page)
        state = Page(page, cdp, backend, world)

        def collected(event: dict) -> None:
            state.trace.extend(event.get("value", []))

        def complete(_event: dict) -> None:
            state._trace_done = True

        cdp.on("Tracing.dataCollected", collected)
        cdp.on("Tracing.tracingComplete", complete)
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": CPU_THROTTLE})
        try:
            FLOWS[flow](state)
        except Exception:
            shot = os.environ.get("OPENPROGRAM_PERF_SCREENSHOT")
            if shot:
                page.screenshot(path=f"{shot}-{flow}-{scale}.png")
            raise
        finally:
            browser.close()
    return {"results": state.results, "details": state.details, "page_errors": errors,
            "unhandled": sorted(backend.unhandled)}
