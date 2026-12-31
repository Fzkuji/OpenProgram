"""Record the tour video's app footage from a Worker of the profile ``dev``.

Every shot is a frame sequence in fx/<dir>/NNNN.jpg (30 fps), captured in a
headless Chromium signed in to that Worker on port 18200, which holds none of
the usual profile's conversations.
Nothing opens on screen and no existing conversation is touched: each shot
works in fresh conversations inside its sample projects
(~/.openprogram-dev/samples), and ``cleanup`` deletes what the recording made.

Usage (from the repo root, with the project venv):

    python website/tour-video/record.py run          # d1 and the live agent run -> fx/_raw/run
    python website/tour-video/record.py lapse run d2 4.6 12 370 27 30  # d2 from the run (see below)
    python website/tour-video/record.py desk         # d3, d4, d5 (in the run's conversation)
    python website/tour-video/record.py kyoto        # the Kyoto trip's Topics, written into its memory
    python website/tour-video/record.py memory       # m_memory
    python website/tour-video/record.py tasks        # m_tasks
    python website/tour-video/record.py agents       # h_pick, and Codex's turn -> fx/_raw/agents
    python website/tour-video/record.py lapse agents h_switch 9.8 13.5 25.6 30 39
    python website/tour-video/record.py agentgraph   # h_graph
    python website/tour-video/record.py budget       # desk_spending.jpg, p2
    python website/tour-video/record.py butler       # p1
    python website/tour-video/record.py drop SID...  # delete a failed take's conversation now
    python website/tour-video/record.py cleanup      # delete everything recorded

d2 and h_switch are time-lapses of a live turn: from its first answer frame at
about real speed, then sped up to its end. Pick the seconds from the new
capture's frames when it is re-recorded; `cut NAME A B N` resamples a plain
window of the run instead.

Memory: `kyoto` writes the Kyoto trip's Topics; `cleanup` deletes them
through the Memory API and moves what Codex or Claude Code kept of a
recorded turn to the Trash.

Desktop shots are 1280x800 CSS pixels at 2x, phone shots 390x844 at 3x.
The browser only sees the sample projects: the WebSocket is filtered so the
sidebar and project lists show sample work, never the owner's own chats.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
FX = HERE / "fx"
RAW = FX / "_raw"
STATE = RAW / "created.json"  # what the recording made, for cleanup
BASE = "http://127.0.0.1:18200"
OPENPROGRAM = os.environ.get("OPENPROGRAM_BIN") or str(Path(sys.executable).with_name("openprogram"))
SAMPLE_PROJECTS = {"Coffee shop sales", "Kyoto trip", "Personal site", "Weather widget",
                   "Poster studio", "Reading notes", "Household budget"}
DESK = {"viewport": {"width": 1280, "height": 800}, "device_scale_factor": 2}
PHONE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 3,
         "is_mobile": True, "has_touch": True}

RUN_PROMPT = ("Use two sub-agents in parallel: one finds the best and worst months in sales_2026.csv, "
              "the other compares the three stores. Then build report.html with a chart for each "
              "and open it in the browser.")
BUDGET_PROMPT = ("Which months went over the monthly plan? Run report.py, list the overages by category "
                 "and attach the chart.")
BUTLER_PROMPT = "Watch flights to Kyoto for April 10–14 and tell me if one drops below $650."
MODEL = ("DeepSeek", "deepseek-flash")  # provider row, then model row in the model menu


# ---------------------------------------------------------------- state

def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {"sessions": [], "files": []}


SAMPLES = Path.home() / ".openprogram-dev/samples"
SAMPLE_FILES = {"coffee-shop-sales": {".openprogram", "README.md", "revenue.png", "sales_2026.csv", "skills"}}


def mark_start() -> None:
    """Remember when recording began: cleanup removes only sample files made after it."""
    st = load_state()
    st.setdefault("started", time.time() - 60)
    RAW.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, indent=1))


def remember(kind: str, value: str) -> None:
    st = load_state()
    if value not in st.setdefault(kind, []):
        st[kind].append(value)
    RAW.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, indent=1))


# ---------------------------------------------------------------- browser

CJK = re.compile(r"[　-鿿가-힯]")


class Filter:
    """Shows the browser only the sample projects and the recording's own chats."""

    def __init__(self) -> None:
        self.hidden: set[str] = set()
        self.titles: dict[str, str] = {}  # title -> id of the sessions shown

    def frame(self, payload):
        if not isinstance(payload, str) or not payload.startswith("{"):
            return payload
        try:
            msg = json.loads(payload)
        except ValueError:
            return payload
        kind, data = msg.get("type"), msg.get("data")
        if kind == "sessions_list" and isinstance(data, list):
            keep = []
            for s in data:
                if s.get("project") in SAMPLE_PROJECTS and not CJK.search(s.get("title") or ""):
                    keep.append(s)
                    self.titles[s.get("title") or ""] = s.get("id")
                else:
                    self.hidden.add(s.get("id"))
            msg["data"] = keep
            return json.dumps(msg)
        if kind in ("projects_list", "projects_changed") and isinstance(data, dict) and isinstance(data.get("projects"), list):
            data["projects"] = [p for p in data["projects"] if p.get("name") in SAMPLE_PROJECTS and not p.get("hidden")]
            return json.dumps(msg)
        if self.hidden and any(h and h in payload for h in self.hidden):
            return None
        return payload


async def open_app(p, device: dict, theme: str = "light"):
    url = subprocess.check_output([OPENPROGRAM, "--profile", "dev", "web", "auth-url", "--base-url", BASE],
                                  text=True).strip()
    browser = await p.chromium.launch(args=["--force-color-profile=srgb"])
    ctx = await browser.new_context(color_scheme=theme, **device)
    flt = Filter()

    async def route(ws):
        server = ws.connect_to_server()

        def down(m):
            out = flt.frame(m)
            if out is not None:
                ws.send(out)
        ws.on_message(lambda m: server.send(m))
        server.on_message(down)
    await ctx.route_web_socket(re.compile(r".*"), route)
    page = await ctx.new_page()
    page.tour_filter = flt
    await page.goto(url)
    await page.wait_for_timeout(3500)
    return browser, page


class Reel:
    """Writes numbered frames of one shot."""

    def __init__(self, page, name: str, quality: int = 90):
        self.page, self.dir, self.n, self.q = page, FX / name, 0, quality
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)

    async def shot(self, times: int = 1):
        path = self.dir / f"{self.n + 1:04d}.jpg"
        await self.page.screenshot(path=str(path), type="jpeg", quality=self.q)
        self.n += 1
        for _ in range(times - 1):  # hold: repeat the frame
            self.n += 1
            shutil.copyfile(path, self.dir / f"{self.n:04d}.jpg")

    async def hold(self, frames: int):
        await self.shot(frames)

    async def type(self, text: str, frames: int, hold: int = 0):
        per = max(1, -(-len(text) // frames))
        for i in range(0, len(text), per):
            await self.page.keyboard.type(text[i:i + per])
            await self.page.wait_for_timeout(15)
            await self.shot()
        if hold:
            await self.hold(hold)

    async def scroll(self, selector_or_xy, dy: float, frames: int, ease=True):
        """Scroll the element under a point by dy CSS px over `frames` frames."""
        x, y = selector_or_xy
        await self.page.mouse.move(x, y)
        done = 0.0
        for k in range(1, frames + 1):
            u = k / frames
            e = (1 - (1 - u) ** 3) if ease else u
            step = dy * e - done
            done += step
            await self.page.mouse.wheel(0, step)
            await self.page.wait_for_timeout(40)
            await self.shot()

    async def move(self, x0, y0, x1, y1, frames: int):
        """Move the pointer, one frame per step (the pointer is drawn by CURSOR_JS)."""
        for k in range(1, frames + 1):
            u = k / frames
            e = u * u * (3 - 2 * u)
            await self.page.mouse.move(x0 + (x1 - x0) * e, y0 + (y1 - y0) * e)
            await self.shot()


# A visible pointer: headless pages draw none. Pages get it with add_cursor().
CURSOR_JS = """
(() => {
  if (window.__tourCursor) return;
  const c = document.createElement('div'); window.__tourCursor = c;
  c.style.cssText = 'position:fixed;left:0;top:0;width:22px;height:22px;z-index:2147483647;pointer-events:none;transform:translate(-3px,-2px);transition:none';
  c.innerHTML = '<svg width="22" height="22" viewBox="0 0 24 24"><path d="M4 2.5l15 9.2-6.6 1.5 3.8 7.3-2.6 1.3-3.8-7.3L4.9 19z" fill="#111" stroke="#fff" stroke-width="1.4" stroke-linejoin="round"/></svg>';
  document.documentElement.appendChild(c);
  addEventListener('mousemove', e => { c.style.left = e.clientX + 'px'; c.style.top = e.clientY + 'px'; }, true);
  addEventListener('mousedown', () => { c.firstChild.style.transform = 'scale(.85)'; }, true);
  addEventListener('mouseup', () => { c.firstChild.style.transform = ''; }, true);
})();
"""


async def add_cursor(page, x=-50, y=-50):
    await page.evaluate(CURSOR_JS)
    await show_cursor(page, True)
    await page.mouse.move(x, y)


async def show_cursor(page, on: bool):
    await page.evaluate(f"window.__tourCursor && (window.__tourCursor.style.display = '{'block' if on else 'none'}')")


async def new_chat(page, project: str, phone: bool = False):
    if phone:
        await page.goto(BASE + "/chat")
        await page.wait_for_timeout(2500)
    await page.get_by_text("New chat", exact=True).first.click()
    await page.wait_for_timeout(1500)
    # the project chip sits left of the "add folder" button above the composer
    await page.get_by_text("Project", exact=True).last.click()
    await page.wait_for_timeout(700)
    await page.get_by_text(project, exact=True).last.click()
    await page.wait_for_timeout(900)


async def pick_model(page):
    """Choose DeepSeek V4 Flash in the composer's model menu."""
    await page.locator("#chatAgentBadge").click()
    await page.wait_for_timeout(700)
    await page.get_by_text(MODEL[0], exact=True).last.hover()
    await page.wait_for_timeout(700)
    await page.get_by_text(MODEL[1], exact=True).last.click()
    await page.wait_for_timeout(900)
    await page.mouse.click(5, 790)  # close any menu left open
    await page.wait_for_timeout(300)


def session_id(page) -> str | None:
    m = re.search(r"(local_[0-9a-f-]+)", page.url)
    return m.group(1) if m else None


async def wait_session(page, timeout=20) -> str:
    for _ in range(timeout * 4):
        sid = session_id(page)
        if sid:
            return sid
        await page.wait_for_timeout(250)
    raise RuntimeError("no session id in the URL")


async def idle(page) -> bool:
    """True once the turn is over: the composer shows its idle placeholder again."""
    ph = page.locator("[class*=chatPlaceholder]").first
    return await ph.count() > 0 and (await ph.inner_text()).startswith("create / run")


# ---------------------------------------------------------------- shots

async def shot_run(p):
    """d1 (typing) and the live run, captured raw with timestamps for `cut`."""
    mark_start()
    browser, page = await open_app(p, DESK)
    await new_chat(page, "Coffee shop sales")
    await pick_model(page)
    await add_cursor(page, 860, 520)
    reel = Reel(page, "d1")
    await reel.hold(2)
    await reel.move(860, 520, 640, 722, 9)
    await page.mouse.down()
    await reel.shot()
    await page.mouse.up()
    await page.locator("#composer-chat-input").focus()
    await show_cursor(page, False)
    await reel.type(RUN_PROMPT, 40, hold=8)
    await page.keyboard.press("Enter")
    sid = await wait_session(page)
    remember("sessions", sid)
    raw = RAW / "run"
    shutil.rmtree(raw, ignore_errors=True)
    raw.mkdir(parents=True)
    t0, i, stamps = time.time(), 0, []
    while time.time() - t0 < 900:
        i += 1
        await page.screenshot(path=str(raw / f"{i:05d}.jpg"), type="jpeg", quality=88)
        stamps.append(round(time.time() - t0, 2))
        await page.wait_for_timeout(60)
        if i > 20 and i % 5 == 0 and await idle(page):
            break
    for _ in range(10):
        i += 1
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(raw / f"{i:05d}.jpg"), type="jpeg", quality=88)
        stamps.append(round(time.time() - t0, 2))
    (raw / "stamps.json").write_text(json.dumps({"session": sid, "t": stamps}))
    print("run", sid, i, "frames", stamps[-1], "s")
    await browser.close()


def cut(src: Path, name: str, a: float, b: float, n: int) -> None:
    """Resample raw frames between seconds a and b into n frames of fx/<name>."""
    _resample(src, name, [a + (b - a) * k / max(1, n - 1) for k in range(n)])


def lapse(src: Path, name: str, a: float, m: float, b: float, n_real: int, n_fast: int) -> None:
    """Seconds a..m at about real speed in n_real frames, then m..b sped up (easing in) in n_fast."""
    times = [a + (m - a) * k / max(1, n_real - 1) for k in range(n_real)]
    times += [m + (b - m) * ((k + 1) / n_fast) ** 1.3 for k in range(n_fast)]
    _resample(src, name, times)


def _resample(src: Path, name: str, times: list[float]) -> None:
    st = json.loads((src / "stamps.json").read_text())["t"]
    out = FX / name
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    for k, t in enumerate(times):
        j = min(range(len(st)), key=lambda q: abs(st[q] - t))
        shutil.copyfile(src / f"{j + 1:05d}.jpg", out / f"{k + 1:04d}.jpg")


async def drop(sids: list[str]) -> None:
    """Delete some recorded conversations now (a failed take), keeping the rest for cleanup."""
    os.environ["OPENPROGRAM_PROFILE"] = "dev"
    from openprogram.interfaces.sdk import AsyncOpenProgram
    async with AsyncOpenProgram(start=False) as op:
        for sid in sids:
            await op._connection.send({"action": "delete_session", "session_id": sid})
        await asyncio.sleep(2.0)
        left = {s.id if hasattr(s, "id") else s.get("id") for s in await op.sessions()}
    st = load_state()
    for sid in sids:
        print("deleted session" if sid not in left else "STILL THERE", sid)
        if sid not in left and sid in st.get("sessions", []):
            st["sessions"].remove(sid)
    STATE.write_text(json.dumps(st, indent=1))


def harness_records(since: float) -> list[Path]:
    """What an outside agent kept of a recorded turn in its own folders: Codex's session
    files and Claude Code's project folder for a sample project, made since `since`."""
    found = []
    for path in (Path.home() / ".codex/sessions").rglob("rollout-*.jsonl"):
        if path.stat().st_mtime >= since:
            with path.open(errors="replace") as fh:
                if str(SAMPLES) in fh.read(4000):
                    found.append(path)
    for path in (Path.home() / ".claude/projects").glob("*openprogram-dev-samples-*"):
        if path.stat().st_ctime >= since:
            found.append(path)
    return found


async def cleanup():
    os.environ["OPENPROGRAM_PROFILE"] = "dev"
    from openprogram.interfaces.sdk import AsyncOpenProgram
    st = load_state()
    async with AsyncOpenProgram(start=False) as op:
        for sid in st.get("sessions", []):
            await op._connection.send({"action": "delete_session", "session_id": sid})
        await asyncio.sleep(2.0)
        left = {s.id if hasattr(s, "id") else s.get("id") for s in await op.sessions()}
        for sid in st.get("sessions", []):
            print("deleted session" if sid not in left else "STILL THERE", sid)
    if st.get("started"):
        await delete_written_topics(st["started"])
        for path in harness_records(st["started"]):  # to the Trash, not deleted outright
            shutil.move(str(path), str(Path.home() / ".Trash" / path.name))
            print("moved to the Trash", path)
    for f in st.get("files", []):
        path = Path(f)
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink()
        print("removed", f)
    started = st.get("started")
    for sample, keep in SAMPLE_FILES.items():  # what the agent wrote into the sample project
        for entry in (SAMPLES / sample).iterdir():
            if entry.name not in keep and started and entry.stat().st_mtime >= started:
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
                print("removed", entry)
    for d in sorted(st.get("dirs", []), key=len, reverse=True):
        try:
            Path(d).rmdir()  # only when empty
            print("removed", d)
        except OSError:
            pass
    STATE.write_text(json.dumps({"sessions": [], "files": [], "dirs": []}))
    print("note: the sample projects' memory folders the Memory page initialised stay; they are empty")


# ---------------------------------------------------------------- memory
# `kyoto` puts the Kyoto trip's Topics into the project's memory, citing the
# project's two sample chats. The Worker's own writer would take hours to get
# to a recorded conversation, and on this instance the main agent runs with
# memory off, so memory may not cite one either; the Topics are therefore
# written as files, which the Memory page marks "Written outside OpenProgram".
# The recording hides that one badge, since a Topic memory wrote itself has
# none. `cleanup` deletes the Topics through the Memory API.

KYOTO_PROJECT_ID = "7675d710-c292-447a-8441-226cb752cd6a"
KYOTO_MEMORY = Path.home() / ".openprogram-dev/projects" / KYOTO_PROJECT_ID / "memory"


# the sample chats' answers the Topics cite: the trip plan, and the packing list
KYOTO_CHATS = ("local_ea3a1002-6d59-4c0e-bbf8-07189d50d406#9e9f940d_reply",
               "local_5d5ec153-2975-45df-b8f8-af5b5fad1cf9#3ef7d4a2_reply")


def _src(label: str, k: int = 0) -> str:
    return f"[{label}](/s/{KYOTO_CHATS[k]})"


KYOTO_TOPICS = {
    "trip/overview.md": f"""Four days in Kyoto in April for two people: arrive at Kansai Airport on Thursday at 14:30 and leave on Monday at 18:00. The hotel near Shijo-Karasuma is already booked; see [[stay|the hotel]] and the [[budget|budget]].[^e-1] ^a1c0de01

[^e-1]: Time: `2026-11`; Sources: {_src("Trip plan")}

The days follow [[day-1-arrival|Arrival]], [[day-2-fushimi-inari|Fushimi Inari]], [[day-3-arashiyama|Arashiyama]] and [[day-4-nara|Nara]]. One traveller likes temples and gardens, the other food markets and coffee, so each day mixes both ([[travelers|who likes what]]).[^e-2] ^a1c0de02

[^e-2]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}

Keep every day under about 15,000 steps and avoid long queues ([[pace|pace]]). Pack for mild days and cool mornings ([[packing|packing list]]).[^e-3] ^a1c0de03

[^e-3]: Time: `2026-11`; Sources: {_src("Packing list", 1)}
""",
    "trip/itinerary/day-1-arrival.md": f"""Land at Kansai Airport at 14:30, take the Haruka express to Kyoto Station and check in near Shijo-Karasuma. Evening walk through Nishiki Market for dinner while the stalls are still open.[^e-4] ^b2c0de01

[^e-4]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}
""",
    "trip/itinerary/day-2-fushimi-inari.md": f"""Start at Fushimi Inari before 7:00 to walk the torii gates ahead of the crowds, turning back at the Yotsutsuji viewpoint to stay inside the [[pace|pace]] limit.[^e-5] ^c3c0de01

[^e-5]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}

Afternoon: tea ceremony near Gion, then the Philosopher's Path if the cherry blossoms are still out; the scheduled task checks the forecast on March 19.[^e-6] ^c3c0de02

[^e-6]: Time: `2026-11`; Sources: {_src("Trip plan")}

Lunch: inari sushi and kitsune udon at the shops by the shrine gate; the coffee lover gets a stop at a roastery near Fushimi-Momoyama on the way back. Total walking stays near 13,000 steps.[^e-15] ^c3c0de03

[^e-15]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}

If it rains, swap with [[day-3-arashiyama|Arashiyama]], whose temple gardens are better under cloud, and keep the tea ceremony booking as it is.[^e-16] ^c3c0de04

[^e-16]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}
""",
    "trip/itinerary/day-3-arashiyama.md": f"""Arashiyama bamboo grove at opening time, Tenryu-ji garden, then coffee by the river. Back by train in the afternoon for a quiet evening.[^e-7] ^d4c0de01

[^e-7]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}
""",
    "trip/itinerary/day-4-nara.md": f"""Optional day trip to Nara: Todai-ji and the deer park in the morning, back in Kyoto by 15:00. Drop it if the first three days run long.[^e-8] ^e5c0de01

[^e-8]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}
""",
    "trip/budget.md": f"""About ¥120,000 for both travellers, flights excluded: roughly ¥18,000 a day for food, ¥6,000 for transport, the rest for entry fees, the tea ceremony and one nice dinner.[^e-9] ^f6c0de01

[^e-9]: Time: `2026-11`; Sources: {_src("Trip plan")}
""",
    "trip/stay.md": f"""Hotel near Shijo-Karasuma, booked: two subway stops from Kyoto Station and a short walk to Nishiki Market.[^e-10] ^a7c0de01

[^e-10]: Time: `2026-11`; Sources: {_src("Trip plan")}
""",
    "trip/flights.md": f"""Flights are not booked yet. The Butler watches prices for April 10–14 and reports when a fare drops below $650.[^e-11] ^b8c0de01

[^e-11]: Time: `2026-11`; Sources: {_src("Trip plan")}
""",
    "trip/packing.md": f"""Kyoto in April is mild by day (18–22°C) and cool in the morning (7–12°C), with rain possible: light layers, a rain jacket and comfortable walking shoes. Passports and ICOCA cards are packed.[^e-12] ^c9c0de01

[^e-12]: Time: `2026-11`; Sources: {_src("Packing list", 1)}
""",
    "preferences/travelers.md": f"""Two travellers: one prefers temples and gardens, the other food markets and coffee. Plans should give each a highlight every day.[^e-13] ^d0c0de01

[^e-13]: Time: `2026-11`; Sources: {_src("Trip plan")}
""",
    "preferences/pace.md": f"""No more than about 15,000 steps a day and no long queues: go early to popular sights and leave room to rest in the afternoon.[^e-14] ^e1c0de01

[^e-14]: Time: `2026-11`; Sources: {_src("Trip plan")}

Popular places are planned for opening time: Fushimi Inari before 7:00, the bamboo grove at 8:00, Nishiki Market on a weekday evening. Anything with a wait longer than 20 minutes is skipped.[^e-17] ^e1c0de02

[^e-17]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}

Afternoons keep a two-hour gap near the hotel, and transfers use the subway or a taxi rather than buses, which are slow and crowded in April.[^e-18] ^e1c0de03

[^e-18]: Time: `2026-11`; Sources: {_src("Day-by-day plan")}
""",
}


def written_topics(since: float) -> list[str]:
    """Topic files in the Kyoto memory written since `since`, deepest first."""
    topics = KYOTO_MEMORY / "topics"
    found = [p for p in topics.rglob("*.md") if p.stat().st_mtime >= since] if topics.exists() else []
    return sorted((p.relative_to(topics).as_posix() for p in found), key=lambda r: (-r.count("/"), r))


async def delete_written_topics(since: float) -> None:
    async with async_playwright() as p:
        browser, page = await open_app(p, DESK)
        for _ in range(3):  # a Topic another one still links to goes on a later pass
            left = written_topics(since)
            for rel in left:
                res = await page.evaluate(
                    "async ([rel, pid]) => { const r = await fetch(`/api/memory/topics/${rel}?project=${pid}`, {method: 'DELETE'});"
                    " return [r.status, await r.text()]; }", [rel, KYOTO_PROJECT_ID])
                print("memory topic", rel, res[0])
        print("Topics left from the recording:", written_topics(since))
        await browser.close()


async def center(page, locator):
    box = await locator.bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


async def click_to(reel, locator, frm, frames=12, settle=10, until: str | None = None):
    """Move the pointer to an element, click it, and film it settling.

    With `until`, nothing is filmed between the click and that text showing,
    so a loading state never reaches the footage."""
    x, y = await center(reel.page, locator)
    await reel.move(frm[0], frm[1], x, y, frames)
    await reel.page.mouse.down()
    await reel.shot()
    await reel.page.mouse.up()
    if until:
        await reel.page.get_by_text(until, exact=False).first.wait_for(timeout=20000)
        await reel.page.wait_for_timeout(400)
    for _ in range(settle):
        await reel.page.wait_for_timeout(60)
        await reel.shot()
    return x, y


async def install_memory(p) -> None:
    """Write the Kyoto Topics into the project's memory (never over one already there)."""
    mark_start()
    topics = KYOTO_MEMORY / "topics"
    for rel, body in KYOTO_TOPICS.items():
        path = topics / rel
        if path.exists() and str(path) not in load_state().get("files", []):
            print("kept, already there:", rel)
            continue  # never overwrite a Topic the recording did not write
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        remember("files", str(path))
    for d in ("trip/itinerary", "trip", "preferences"):
        remember("dirs", str(topics / d))


MEMORY_CLICKS = [  # (what to click, text that shows once it opened)
    ("overview", "Four days in Kyoto"),
    ("a.wikilink[data-target='day-2-fushimi-inari']", "Start at Fushimi Inari"),
    ("a.wikilink[data-target='pace']", "No more than about"),
]


async def shot_memory(p):
    """m_memory: the Kyoto trip's Topics, opened one after another."""
    browser, page = await open_app(p, DESK)
    await page.goto(BASE + "/memory")
    # `kyoto` wrote these Topics as files; a Topic memory wrote has no "Written outside" badge
    await page.add_style_tag(content="[data-origin='outside'] { display: none !important; }")
    await page.wait_for_timeout(2500)
    await page.get_by_text("Kyoto trip", exact=True).first.click()
    await page.wait_for_timeout(1200)
    await page.get_by_text("Memory", exact=True).first.click()
    await page.wait_for_timeout(1500)
    rail = page.get_by_role("button", name="Collapse projects")
    if await rail.count():
        await rail.first.click()
        await page.wait_for_timeout(800)
    first, *rest = MEMORY_CLICKS
    await page.get_by_text(first[0], exact=True).first.click()
    await page.get_by_text(first[1], exact=False).first.wait_for(timeout=20000)
    await page.wait_for_timeout(800)
    await add_cursor(page, 900, 620)
    reel = Reel(page, "m_memory")
    await reel.hold(6)
    pos = (900, 620)
    for target, until in rest:
        pos = await click_to(reel, page.locator(target).first, pos, 14, 14, until)
        await reel.hold(8)
    await reel.hold(4)
    await browser.close()


async def shot_tasks(p):
    browser, page = await open_app(p, DESK)
    await page.goto(BASE + "/tasks")
    await page.wait_for_timeout(3000)
    await add_cursor(page, 760, 470)
    reel = Reel(page, "m_tasks")
    await reel.hold(8)
    cal = page.get_by_text("Calendar", exact=True).first
    x, y = await center(page, cal)
    await reel.move(760, 470, x, y, 16)
    await page.mouse.down()
    await reel.shot()
    await page.mouse.up()
    # film only once the month view has its entries, never the empty frame in between
    await page.get_by_text(re.compile(r"Stand up and stretc")).first.wait_for(timeout=15000)
    await page.wait_for_timeout(900)
    await reel.move(x, y, 900, 560, 20)
    await reel.hold(30)
    await browser.close()


def run_session() -> str:
    """The conversation `run` recorded; d3-d5 and m_harness are filmed in it."""
    return json.loads((RAW / "run" / "stamps.json").read_text())["session"]


async def open_run(p):
    browser, page = await open_app(p, DESK)
    await page.goto(BASE + "/s/" + run_session())
    await page.get_by_text("Build sales report with two sub-agents").first.wait_for(timeout=20000)
    await page.mouse.move(700, 300)
    for _ in range(10):  # the conversation opens at its end; start at the top
        await page.mouse.wheel(0, -3000)
        await page.wait_for_timeout(250)
    await page.wait_for_timeout(1200)
    return browser, page


async def shot_desk(p):
    """d3 (the plan opened to its sub-agents), d4 (the context graph), d5 (the report in the App's browser)."""
    browser, page = await open_run(p)
    await add_cursor(page, 900, 470)
    reel = Reel(page, "d3")
    await reel.hold(5)
    plan = page.get_by_text("Build sales report with two sub-agents").first
    x, y = await click_to(reel, plan, (900, 470), 11, 8, until="Inspect sales_2026.csv")
    step = page.get_by_text("Run two sub-agents in parallel").first
    x, y = await click_to(reel, step, (x, y), 11, 12, until="Sub-agent: Month analyst")
    await reel.move(x, y, x + 60, y + 190, 8)
    await reel.hold(8)

    reel = Reel(page, "d4")
    await reel.hold(3)
    toggle = page.locator("[aria-label^='Current view: conversation']").first
    x, y = await click_to(reel, toggle, (x + 60, y + 190), 12, 0)
    more = page.get_by_text("+25", exact=False).first
    await more.wait_for(timeout=20000)
    await page.wait_for_timeout(1200)
    await reel.hold(6)
    x, y = await click_to(reel, more, (x, y), 12, 0, until="Month analyst")
    await page.wait_for_timeout(300)
    for _ in range(10):
        await page.wait_for_timeout(60)
        await reel.shot()
    await reel.move(x, y, x + 120, y + 150, 8)
    await reel.hold(6)

    # The report, served from its folder, in the App's own browser tab.
    server = subprocess.Popen([sys.executable, "-m", "http.server", "8765", "--bind", "127.0.0.1"],
                              cwd=SAMPLES / "coffee-shop-sales", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        await _browser_shot(page)
    finally:
        server.terminate()
        await browser.close()


async def _browser_shot(page):
    try:
        await page.locator("[aria-label^='Current view: context graph'], [aria-label*='conversation view']").first.click(timeout=3000)
    except Exception:
        pass
    await page.get_by_role("button", name="New tab").first.click()
    await page.get_by_text("Browser", exact=True).first.click()
    bar = page.get_by_placeholder("Search or enter a URL").first
    await bar.wait_for(timeout=15000)
    # The web build shows pages in an iframe with a "page stays blank? open it externally" row
    # above it; the desktop App's own browser view has no such row, so the footage leaves it out.
    await page.add_style_tag(content="[class*='webHint'] { display: none !important; }")
    await page.wait_for_timeout(800)
    reel = Reel(page, "d5")
    await page.mouse.move(980, 300)
    await reel.hold(3)
    x, y = await click_to(reel, bar, (980, 300), 8, 0)
    await reel.type("http://127.0.0.1:8765/report.html", 10)
    await page.keyboard.press("Enter")
    for _ in range(60):  # the page is loaded once its frame has its title
        titles = [await fr.title() for fr in page.frames if fr.url.endswith("/report.html")]
        if any(titles):
            break
        await page.wait_for_timeout(250)
    await page.wait_for_timeout(1200)
    await show_cursor(page, False)  # the page's own frame gets the pointer; the drawn one would freeze
    await reel.hold(8)
    await reel.scroll((760, 520), 300, 18)
    await reel.hold(8)


AGENT_TURNS = (
    "Which store had the highest total revenue in sales_2026.csv? One sentence.",
    "Check that with one python3 command over the CSV and give Downtown's share of the total.",
)


async def raw_capture(page, name: str, cap_s: float = 600) -> list[float]:
    """Screenshots with timestamps until the turn ends, for `cut`/`lapse`."""
    raw = RAW / name
    shutil.rmtree(raw, ignore_errors=True)
    raw.mkdir(parents=True)
    t0, i, stamps = time.time(), 0, []
    while time.time() - t0 < cap_s:
        i += 1
        await page.screenshot(path=str(raw / f"{i:05d}.jpg"), type="jpeg", quality=88)
        stamps.append(round(time.time() - t0, 2))
        await page.wait_for_timeout(60)
        if i > 20 and i % 5 == 0 and await idle(page):
            break
    for _ in range(10):
        i += 1
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(raw / f"{i:05d}.jpg"), type="jpeg", quality=88)
        stamps.append(round(time.time() - t0, 2))
    (raw / "stamps.json").write_text(json.dumps({"session": session_id(page), "t": stamps}))
    return stamps


async def shot_agents(p):
    """h_pick: a conversation that OpenProgram's own agent answered moves to Codex;
    _raw/agents: Codex (the installed codex, on its own sign-in and default model) answering its next turn."""
    mark_start()
    browser, page = await open_app(p, DESK)
    await new_chat(page, "Coffee shop sales")
    await pick_model(page)
    await page.locator("#composer-chat-input").click()
    await page.keyboard.type(AGENT_TURNS[0])
    await page.keyboard.press("Enter")
    sid = await wait_session(page)
    remember("sessions", sid)
    await wait_idle(page)
    await page.wait_for_timeout(1500)
    await add_cursor(page, 760, 420)
    reel = Reel(page, "h_pick")
    await reel.hold(6)
    x, y = await click_to(reel, page.locator("#harnessBadge"), (760, 420), 14, 6)
    for name in ("Claude Code", "Gemini CLI", "Codex"):
        ix, iy = await center(page, page.get_by_text(name, exact=True).last)
        await reel.move(x, y, ix, iy, 8)
        await reel.hold(4)
        x, y = ix, iy
    await page.mouse.down()
    await reel.shot()
    await page.mouse.up()
    for _ in range(10):
        await page.wait_for_timeout(60)
        await reel.shot()
    await reel.hold(6)
    await show_cursor(page, False)
    await page.locator("#composer-chat-input").click()
    await page.keyboard.type(AGENT_TURNS[1])
    await page.keyboard.press("Enter")
    stamps = await raw_capture(page, "agents")
    print("agents", sid, len(stamps), "frames", stamps[-1], "s")
    await browser.close()


async def shot_agent_graph(p):
    """h_graph: the conversation's context graph, where OpenProgram's turn and Codex's sit in one
    tree; hovering each answer shows the model that wrote it."""
    browser, page = await open_app(p, DESK)
    sid = json.loads((RAW / "agents" / "stamps.json").read_text())["session"]
    await page.goto(BASE + "/s/" + sid)
    await page.get_by_text(AGENT_TURNS[1][:30], exact=False).first.wait_for(timeout=20000)
    await page.wait_for_timeout(1500)
    await add_cursor(page, 820, 560)
    reel = Reel(page, "h_graph")
    await reel.hold(4)
    toggle = page.locator("[aria-label^='Current view: conversation']").first
    x, y = await click_to(reel, toggle, (820, 560), 12, 0)
    await page.get_by_text("+2", exact=True).first.wait_for(timeout=20000)
    await page.wait_for_timeout(1000)
    await reel.hold(4)
    for label, wait in (("+2", "deepseek-flash"), ("+4", "GPT")):
        lx, ly = await center(page, page.get_by_text(label, exact=True).first)
        nx, ny = lx - 32, ly + 17  # the answer's node, left of and below its "+N"
        await reel.move(x, y, nx, ny, 10)
        await page.get_by_text(wait, exact=False).last.wait_for(timeout=10000)
        await page.wait_for_timeout(300)
        await reel.hold(16)
        x, y = nx, ny
    await reel.hold(4)
    await browser.close()


async def wait_idle(page, timeout=600):
    t0 = time.time()
    await page.wait_for_timeout(4000)
    while time.time() - t0 < timeout:
        if await idle(page):
            return
        await page.wait_for_timeout(1000)
    raise RuntimeError("turn did not finish")


def find_session(page, starts: str) -> str | None:
    return next((sid for t, sid in page.tour_filter.titles.items() if t.startswith(starts)), None)


async def tap(reel, locator, settle=12, wait=60):
    await locator.click()
    for _ in range(settle):
        await reel.page.wait_for_timeout(wait)
        await reel.shot()


def visible(page, text: str):
    return page.locator(".page-current").locator(f"text={text} >> visible=true").first


async def shot_budget(p):
    """The laptop screen (desk_spending.jpg) and the same sample chat on the phone (p2)."""
    title = "Monthly spending overages"
    browser, page = await open_app(p, DESK)
    sid = find_session(page, title)
    await page.goto(f"{BASE}/s/{sid}")
    await page.wait_for_timeout(4000)
    await page.mouse.move(800, 400)
    await page.mouse.wheel(0, 20000)
    await page.wait_for_timeout(1500)
    await page.mouse.move(1279, 799)
    await page.screenshot(path=str(FX / "desk_spending.jpg"), type="jpeg", quality=90)
    await browser.close()

    browser, page = await open_app(p, PHONE)  # the phone layout of the same App
    await page.goto(BASE + "/chat")
    await page.wait_for_timeout(3500)
    reel = Reel(page, "p2")
    await reel.hold(18)
    await tap(reel, visible(page, "Household budget"), 14)
    await reel.hold(8)
    await tap(reel, visible(page, title), 24, 80)
    await page.wait_for_timeout(1200)
    await reel.hold(12)
    await reel.scroll((195, 420), -520, 45)
    await reel.hold(45)
    await browser.close()


async def shot_butler(p):
    """p1: the always-on Agents on the phone, then the Butler's page."""
    browser, page = await open_app(p, PHONE)
    await page.goto(BASE + "/chat")
    await page.wait_for_timeout(3500)
    await visible(page, "Household budget").click()
    await page.wait_for_timeout(1500)
    await page.locator("[aria-label='New chat settings'] >> visible=true").first.click()
    await page.wait_for_timeout(1200)
    await visible(page, "Manage Agents").click()
    await page.wait_for_timeout(2500)
    reel = Reel(page, "p1")
    await reel.hold(22)
    await reel.scroll((195, 520), 1100, 42)
    await reel.hold(26)
    await tap(reel, visible(page, "Butler"), 14)
    await page.wait_for_timeout(800)
    await reel.hold(110)
    await browser.close()


def write_frame_counts() -> None:
    counts = {d.name: len(list(d.glob("*.jpg"))) for d in FX.iterdir() if d.is_dir() and not d.name.startswith("_")}
    (FX / "frames.json").write_text(json.dumps(counts, indent=1, sort_keys=True))


SHOTS = {"run": shot_run, "agentgraph": shot_agent_graph, "agents": shot_agents, "kyoto": install_memory, "desk": shot_desk, "memory": shot_memory, "tasks": shot_tasks, "budget": shot_budget, "butler": shot_butler}


async def main(argv: list[str]) -> None:
    what = argv[1] if len(argv) > 1 else "help"
    if what == "cleanup":
        await cleanup()
        return
    if what == "drop":  # drop <session id>...
        await drop(argv[2:])
        return
    if what == "cut":  # cut <name> <a> <b> <n>
        cut(RAW / "run", argv[2], float(argv[3]), float(argv[4]), int(argv[5]))
        write_frame_counts()
        return
    if what == "lapse":  # lapse <raw capture> <name> <a> <m> <b> <n_real> <n_fast>
        lapse(RAW / argv[2], argv[3], *map(float, argv[4:7]), int(argv[7]), int(argv[8]))
        write_frame_counts()
        return
    if what not in SHOTS:
        print(__doc__)
        return
    async with async_playwright() as p:
        await SHOTS[what](p)
    write_frame_counts()


if __name__ == "__main__":
    asyncio.run(main(sys.argv))
