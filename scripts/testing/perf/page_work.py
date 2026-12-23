"""Counts what the page loads, renders and asks for, without a build or a browser.

Two parts. ``apps/web/tests/perf/code.mjs`` adds up the code of the root
layout and the app shell by module. ``apps/web/tests/perf/shell.mjs`` mounts
the app shell in Node on a virtual clock; its requests are answered here from
the replayed Worker the scenario gate uses (``replay.py``, ``world.py``), and
the scenario gate's own probe counts React's commits. So the counts are those
of the scenario gate for the same steps, taken in seconds and the same in
every run. Layout, painting and scrolling have no place here: ``scenarios.py``
holds those in a real browser before a deployment.

==========================  ==================================================
``page_code_root``          code of the root layout, which every window loads
``page_code_shell``         code of the desktop window
``page_code_phone``         code of the phone's window, in place of the desktop's
``page_code_on_demand``     code of everything opened later, together
``page_open``               a cold start on a conversation of 40 turns, with
                            60 conversations and 30 tabs
``page_open_10n``           the same with ten times as much of everything
``page_reply``              a reply of 40 text pieces from its question to its end
``page_tool_step``          ten more tool steps in a reply that has 40
``page_type``               20 letters in the composer
``page_conversation_moves`` ten other conversations gain activity, one by one
``page_switch``             another conversation, never opened before
``page_switch_back``        the one before it again
``page_idle``               a minute in which nothing happens
``page_run_moves``          Activity shows: ten steps of the run going on
``page_other_run_moves``    the same steps, of another conversation's run
==========================  ==================================================
"""
from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess

from .replay import Backend
from .world import SCALES, World

ROOT = Path(__file__).resolve().parents[3]
WEB = ROOT / "apps/web"
# Steps of a run that reach Activity while it shows, and the time between two.
RUN_MOVES = 10
RUN_MOVE_MS = 1200
COMPOSER = ".cm-content[id^=composer-chat-input]"
PATHS = ("page_code_root", "page_code_shell", "page_code_phone", "page_code_on_demand", "page_open", "page_open_10n", "page_reply",
         "page_tool_step", "page_type", "page_conversation_moves", "page_switch", "page_switch_back", "page_idle",
         "page_run_moves", "page_other_run_moves")


class Shell:
    """The app shell in a Node process, answered by the replayed Worker."""

    def __init__(self, scale: str) -> None:
        self.world = World(SCALES[scale])
        self.backend = Backend(Path(os.devnull), self.world)
        self.process = subprocess.Popen(
            ["node", "--no-warnings", "tests/perf/shell.mjs"], cwd=WEB, env=dict(os.environ, TZ="UTC"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    def __enter__(self) -> "Shell":
        return self

    def __exit__(self, *_exception) -> None:
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()

    def _answer(self, asked: dict) -> object:
        if "api" in asked:
            status, reply = self.backend.api(asked["api"], asked["path"], asked["query"], asked["body"])
            return {"status": status, "reply": reply}
        return self.backend.reply(asked["ws"]) if "ws" in asked else self.backend.ws["connect"]

    def step(self, step: str, *, ahead: int, **fields) -> dict:
        """Take ``step`` and ``ahead`` virtual milliseconds after it; what that took."""
        message: object = {"step": step, "ahead": ahead, **fields}
        while True:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
            line = self.process.stdout.readline()
            if not line:
                raise RuntimeError(f"the page ended during {step} (exit {self.process.wait()})")
            asked = json.loads(line)
            if "failed" in asked:
                raise RuntimeError(f"{step} failed: {asked['failed'][:3000]}")
            if "done" in asked:
                return _metrics(asked["done"])
            message = self._answer(asked)

    def mount(self) -> dict:
        return self.step("open", ahead=500, storage={"centerTabs": json.dumps(self.world.center_tabs())})

    def click(self, index: int) -> dict:
        return self.step("click", ahead=500, selector="#convList [role=button]",
                         text=f"Synthetic conversation {index:04d}")


def _metrics(done: dict) -> dict[str, dict[str, int]]:
    return {
        "commits": {part: by["commits"] for part, by in done["parts"].items()},
        "components": done["names"],
        "requests": done["requests"]["api"],
        "socket_messages": done["requests"]["ws"],
        "storage_bytes": {"localStorage": done["storage"]["bytes"]},
        "dom_nodes": {"the document": done["nodes"]},
    }


def _code() -> list[tuple[str, dict]]:
    done = subprocess.run(["node", "--no-warnings", "tests/perf/code.mjs"], cwd=WEB, capture_output=True,
                          text=True, encoding="utf-8")
    if done.returncode:
        raise RuntimeError(f"the page's code could not be read: {done.stderr[-3000:]}")
    return list(json.loads(done.stdout).items())


def _steps() -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    with Shell("N") as shell:
        world, session = shell.world, shell.world.long_session
        found.append(("page_open", shell.mount()))
        frames = world.stream_frames(session, 40)
        found.append(("page_reply", shell.step("push", ahead=30, frames=frames)))
        world.grown[session], world.revision = 1, frames[-3]["data"]["revision"]
        opening, words = world.long_reply_frames(session, 40, 1)
        shell.step("push", ahead=500, frames=[opening, *words])
        steps, end = world.long_reply_end(session, opening, words, 10)
        found.append(("page_tool_step", shell.step("push", ahead=30, frames=steps)))
        shell.step("push", ahead=500, frames=[end])
        found.append(("page_type", shell.step("type", ahead=30, selector=COMPOSER, text="Why is it slow today")))
        moved = [world.session_update(index * 5 + 1, moves=True) for index in range(10)]
        found.append(("page_conversation_moves", shell.step("push", ahead=30, frames=moved)))
        shell.step("wait", ahead=5000)
        found.append(("page_switch", shell.click(2)))
        found.append(("page_switch_back", shell.click(0)))
        shell.step("wait", ahead=5000)
        found.append(("page_idle", shell.step("wait", ahead=60_000)))
        shell.step("click", ahead=5000, selector="#rightSidebar [role=button][data-view=running]", index=0)
        activity = world.activity
        found.append(("page_run_moves", shell.step(
            "push", ahead=RUN_MOVE_MS, frames=[activity.moved() for _ in range(RUN_MOVES)])))
        found.append(("page_other_run_moves", shell.step(
            "push", ahead=RUN_MOVE_MS, frames=[activity.moved("local_other") for _ in range(RUN_MOVES)])))
    return found


def _large() -> list[tuple[str, dict]]:
    with Shell("10N") as shell:
        return [("page_open_10n", shell.mount())]


def measure() -> Iterator[tuple[str, dict]]:
    """``(path, {metric: {contributor: count}})`` for every path of the page."""
    with ThreadPoolExecutor(3) as pool:
        for part in [pool.submit(work) for work in (_code, _steps, _large)]:
            yield from part.result()
