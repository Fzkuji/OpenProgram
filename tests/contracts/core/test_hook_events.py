"""The Hooks page of the settings offers what the events layer supports: every event, every kind, the same time limit."""
from __future__ import annotations

import re
from pathlib import Path

from openprogram.runtime.events import hook_handlers, shell_hooks
from openprogram.runtime.events.claude_hooks import CLAUDE_EVENTS
from openprogram.runtime.events.registry import EVENTS

ROOT = Path(__file__).resolve().parents[3]


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_the_page_lists_every_event_and_kind():
    page = _read("apps/web/lib/settings/hooks.ts")
    listed = re.findall(r'\{ id: "([\w.]+)", claude: "(\w+)"(.*)\},', page)
    assert {name: event for event, name, _rest in listed} == CLAUDE_EVENTS
    assert {event for event, _name, rest in listed if "answers: true" in rest} == {
        event for event in CLAUDE_EVENTS.values() if EVENTS[event].kind == "gate"}
    kinds = re.search(r"type HookKind = (.*);", page)
    assert kinds and set(re.findall(r'"(\w+)"', kinds[1])) == set(hook_handlers.TYPES)


def test_every_kind_of_hook_has_the_time_limit_the_page_and_the_docs_name():
    dialog = re.search(r"DEFAULT_SECONDS = (\d+)", _read("apps/web/components/settings/sections/hook-dialog.tsx"))
    docs = re.search(r"Seconds, (\d+) when left out", _read("docs/capabilities/hooks.html"))
    assert dialog and docs
    assert {hook_handlers.DEFAULT_TIMEOUT_S, hook_handlers.DEFAULT_AGENT_TIMEOUT_S, shell_hooks.DEFAULT_SHELL_TIMEOUT_S,
            int(dialog[1]), int(docs[1])} == {60}
