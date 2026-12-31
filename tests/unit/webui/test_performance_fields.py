"""What the performance log may hold, and how the report ranks the page's frames.

``operations/diagnostics/performance_fields`` is the one gate of the log: a line
is numbers and names from the code. The report reads lines of every format
through it.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from openprogram.operations.diagnostics import performance_fields, performance_report
from openprogram.operations.diagnostics.performance_fields import KINDS, frame_fields, safe_fields
from openprogram.operations.diagnostics.performance_log import PerfLog
from openprogram.operations.diagnostics.performance_report import read_records, report, summarize

ROOT = Path(__file__).resolve().parents[3]
TITLE = "Plans for the holiday in Málaga"
IDS = {name: "1" * 20 for name in ("task", "turn", "execution", "attempt", "request", "tool", "occurrence")}

#: A line of each kind with every field it has.
LINES = {
    "frame": {"v": 2, "at": 1.0, "ms": 90.0, "blocking": 40.0, "script": 60.0, "forced": 5.0, "style": 10.0, "paint": 4.0,
              "route": "/settings/:id", "entry": "long-animation-frame", "control": "model-menu", "dev": False,
              "scripts": [{"url": "/_next/static/chunks/3-v_t8m0.js", "fn": "get open", "pos": 7.0,
                           "invoker": "BUTTON.onclick", "type": "event-listener", "ms": 60.0}]},
    "lag": {"ms": 70, "looks": [{"at_ms": 55, "waiting": True, "others": "asyncio_3 and 2 more in store.py:12 load",
                                 "stack": ["openprogram/state/store.py:12 load", "<frozen importlib._bootstrap>:7 _call",
                                           "asyncio/events.py:80 <listcomp>"]}]},
    "gc": {"ms": 30, "generation": 2, "collected": 5},
    "http": {"ms": 150, "route": "/api/sessions/{session_id}/files/{path:path}", "method": "GET", "status": 200},
    "ws": {"ms": 150, "action": "load_session", "side": True},
    "ws_load": {"ms": 300.5, "snapshot_sent_ms": 80.2, "protocol": 3, "page": True, "cold": False, "stages": {"read": 12.5},
                "lane_wait_ms": 0.0, "executor_wait_ms": 0.0, "lane_depth_max": 1, "pool_threads_max": 2, "bytes": 5,
                "turns": 2, "rows": 9, "request_id": "a1-b2_c3", "cancelled": True, "error": "OSError"},
    "job": {"name": "docs.build", "place": "child", "scheduled": False, "outcome": "ok", "wait_ms": 1, "ms": 2,
            "cpu_ms": 3, "peak_mb": 4},
    "computer_use": {"form": "action", "family": "browser", "target": "built_in", "actions": ["click"], "steps": 1,
                     "ok": False, "sent": True, "ms": 5, "lock_ms": 0, "code": "ELEMENT_GONE", "cause": "element",
                     "stage": "locate", "recovered": "wake_page,reconnect", "delivery": "page"},
    "background": {"owner": "mesh-sync", "count": 2, "ms": 3.5, "cpu_ms": 1.5, "reasons": {"signal": 2}},
    "background_total": {"ms": 600000, "cpu_ms": 900.0, "passes_cpu_ms": 700.0, "rest_cpu_ms": 10.0, "load": 3.5},
    "turn_attempt": {**{name: IDS[name] for name in ("task", "turn", "execution", "attempt")}, "ms": 900.0, "queue_ms": 1.0,
                     "finish_ms": 2.0, "ack_ms": 3.0, "request_ms": 4.0, "start_ms": 0.5,
                     "message_ms": 0.5, "bind_ms": 0.5, "resolve_ms": 0.5, "context_ms": 1.0, "send_ms": 1.0, "frame_ms": 5.0, "tool_ms": 6.0,
                     "compaction_ms": 0.0, "cpu_ms": 7.0, "process_cpu_ms": 8.0, "load": 2.5, "reused": True, "steps": 2,
                     "tools": 1, "status": "completed", "reason": "stop"},
    "turn_context": {**{name: IDS[name] for name in ("task", "turn", "execution", "attempt")}, "model": "2" * 20,
                     "ms": 5.0, "status": "completed"},
    "turn_model": {**{name: IDS[name] for name in ("task", "turn", "execution", "attempt", "request")}, "model": "2" * 20,
                   "trace": "3" * 20, "ms": 5.0, "first_token_ms": 1.0, "first_text_ms": 2.0, "input_tokens": 1,
                   "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "retries": 1,
                   "retry_reasons": {"timeout": 1}, "status": "completed"},
    "turn_tool": {**{name: IDS[name] for name in ("task", "turn", "execution", "attempt", "request", "tool", "occurrence")},
                  "ms": 5.0, "status": "completed"},
    "turn_delivery": {"turn": "1" * 20, "ms": 5.0, "queue_ms": 1.0, "bytes": 5, "status": "completed"},
}


def _with_text(value):
    """``value`` with a title in place of each thing it holds, one at a time."""
    yield TITLE
    if isinstance(value, dict):
        for key, inner in value.items():
            yield {**{k: v for k, v in value.items() if k != key}, TITLE: inner}
            for changed in _with_text(inner):
                yield {**value, key: changed}
    elif isinstance(value, list):
        for changed in _with_text(value[0]):
            yield [changed]
    elif isinstance(value, str):
        yield from (f"{value} {TITLE}", f"{value}/{TITLE}", f"{value}#{TITLE}", f"{value}[src={TITLE}].onload", f"{value}\n{TITLE}")


def test_every_kind_the_product_records_is_known_with_its_fields():
    assert set(LINES) == KINDS
    recorded = set()
    for path in sorted((ROOT / "openprogram").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "record(" not in source or not ("performance_log" in source or path.parent.name in ("server_runtime", "diagnostics")):
            continue
        for call in ast.walk(ast.parse(source)):
            if (isinstance(call, ast.Call) and call.args and isinstance(call.args[0], ast.Constant) and call.keywords
                    and getattr(call.func, "attr", getattr(call.func, "id", "")) in ("record", "_record")):
                recorded.add(call.args[0].value)
    assert {"frame", "lag", "gc", "http", "ws", "ws_load", "job", "computer_use", "background"} <= recorded <= KINDS


@pytest.mark.parametrize("kind", sorted(LINES))
def test_a_line_keeps_what_it_has_and_no_field_can_hold_a_title(kind, tmp_path):
    line = LINES[kind]
    assert safe_fields(kind, line) == line
    assert safe_fields(kind, safe_fields(kind, line)) == line
    log = PerfLog(tmp_path / "performance.jsonl", start=False, per_minute={kind: 10_000})
    for changed in _with_text({**line, "note": ""}):
        if isinstance(changed, dict):
            log.record(kind, **changed)
    log.flush()
    text = (tmp_path / "performance.jsonl").read_text(encoding="utf-8")
    assert text and not [word for word in ("Plans", "holiday", "laga") if word in text]


def test_a_kind_nobody_declared_is_not_written(tmp_path):
    log = PerfLog(tmp_path / "performance.jsonl", start=False)
    assert not log.record("conversation", ms=5, title=TITLE)


def test_a_call_is_named_from_its_package_and_on_windows_as_elsewhere():
    from openprogram.interfaces.server.server_runtime import loop_lag, loop_stall

    look = {"stack": ["/Users/somebody/plans/x.py:3 run"], "waiting": True, "others": "pool in /Users/somebody/x.py:3 run"}
    assert safe_fields("lag", {"ms": 70, "looks": [look]})["looks"] == [{"stack": ["(other)"], "waiting": True, "others": "none"}]
    path = r"C:\Users\somebody\runtime\Lib\site-packages\openprogram\state\store.py"
    seen = {"stack": [f"{loop_lag._short(path)}:12 load"], "waiting": True, "others": f"pool in {loop_stall._place(path, 12, 'load')}"}
    assert seen["others"] == "pool in store.py:12 load"
    assert safe_fields("lag", {"ms": 70, "looks": [seen]})["looks"] == [seen]


def test_routes_keep_the_words_of_the_code_and_fold_the_rest():
    def route(value):
        return safe_fields("http", {"ms": 1, "route": value})["route"]

    assert route("/api/sessions/0123456789abcdef0123/turns/42") == "/api/sessions/:id/turns/:id"
    assert route("/.well-known/agent.json") == "/.well-known/agent.json"
    assert route("(frontend files)") == "(frontend files)"
    assert route("/files/My%20plans.txt") == "/files/:id"


def test_a_page_keeps_its_route_and_what_it_shows_has_no_name():
    def route(value):
        return frame_fields({"ms": 90, "route": value})["route"]

    app = ROOT / "apps/web/app"
    pages = {"/" + "/".join(part for part in path.relative_to(app).parent.parts if not part.startswith("("))
             for path in app.rglob("page.tsx")}
    assert len(pages) > 30 and {page: route(page) for page in pages} == {page: page for page in pages}
    # A program, a skill and a conversation can have a name that looks like a word of the code.
    assert route("/programs/holiday") == "/programs/:id" and route("/skills/holiday-plans/packing") == "/skills/:id/:id"
    assert route("/s/holiday") == "/s/:id" and route("/s/3f9a0c2b7e6d4a1f9b2c/files") == "/s/:id/files"


def test_an_offset_of_the_old_format_is_not_read_as_a_duration():
    old = {"ms": 200, "blocking": 90, "render": 150, "style": 160, "route": "/chat", "entry": "long-animation-frame"}
    row = frame_fields(old)
    assert (row["v"], row["ms"], row["blocking"]) == (performance_fields.FRAME_FORMAT, 200, 90)
    assert not {"render", "style", "script"} & set(row)
    assert frame_fields({"ms": 120, "entry": "longtask"})["blocking"] == 70
    assert frame_fields({"ms": 120})["blocking"] == 0


def _frames():
    def frame(ms, blocking, route, **more):
        return {"t": 10, "kind": "frame", "v": 2, "ms": ms, "blocking": blocking, "route": route,
                "entry": "long-animation-frame", **more}

    chunk = "/_next/static/chunks/{}.js"
    return [
        *(frame(900, 0, "/chat", scripts=[{"url": chunk.format("idle"), "ms": 5}]) for _ in range(20)),
        frame(60, 10, "/settings", control="model", script=40, style=6,
              scripts=[{"url": chunk.format("blocks"), "ms": 40}]),
        frame(5000, 4900, "/programs", dev=True, scripts=[{"url": chunk.format("marked"), "ms": 4000}]),
        # Before builds were marked, only the names of their scripts told them.
        {"t": 10, "kind": "frame", "ms": 5000, "blocking": 4900, "route": "/programs",
         "scripts": [{"url": "/_next/static/chunks/apps_web_components_1a2b._.js", "ms": 4000}]},
    ]


def test_a_frame_that_blocked_nothing_never_ranks_above_one_that_did_and_development_builds_are_left_out():
    summary = summarize(_frames(), since=0, until=100)
    assert [group.key for group in summary.frames_by_route.worst(5)] == ["/settings", "/chat"]
    assert ["blocks" in group.key for group in summary.frames_by_script.worst(5)] == [True, False]
    assert summary.development_frames == 2
    assert list(summary.frames_by_control.groups) == ["model"]
    text = performance_report.render(summary)
    assert "/programs" not in text and "marked" not in text
    assert "2 frames of development builds are left out." in text
    settings = 60
    assert summary.frame_parts == {"ms": settings, "script": 40, "style": 6}  # The others do not say.
    assert "Of the time of 1 frame: scripts 67%, style and layout 10%." in text


def test_a_reader_of_use_gets_neither_the_workers_own_lines_nor_development_frames(tmp_path):
    lines = [*_frames(), {"t": 10, "kind": "background_total", **LINES["background_total"]},
             {"t": 10, "kind": "background", **LINES["background"]}, {"t": 10, "kind": "ws", **LINES["ws"]}]
    (tmp_path / "performance.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    assert [entry["kind"] for entry in read_records(tmp_path, 0)] == ["frame"] * 21 + ["ws"]
    assert len(list(read_records(tmp_path, 0, everything=True))) == len(lines)


def test_the_report_names_the_owners_of_work_nobody_asked_for(tmp_path):
    lines = [
        {"owner": "mesh-sync", "count": 60, "ms": 900, "cpu_ms": 1200, "reasons": {"interval": 59, "signal": 1}},
        {"thread": "mesh-sync", "cpu_ms": 300}, {"thread": "visualizer", "cpu_ms": 600},
    ]
    records = [{"t": 190_000, "kind": "background", **line} for line in lines]
    records += [{"t": 190_000, "kind": "background_total", "ms": 600_000, "cpu_ms": 2400, "passes_cpu_ms": 1200, "rest_cpu_ms": 300}]
    (tmp_path / "performance.jsonl").write_text("".join(json.dumps(line) + "\n" for line in records), encoding="utf-8")
    section = report(tmp_path, [], days=1, now=200_000).split("What the Worker did on its own, by owner\n")[1]
    rows = section.splitlines()
    assert rows[1].split() == ["0.25", "360", "25.00", "mesh-sync", "(interval", "59,", "signal", "1)"]
    assert rows[2].split() == ["0.10", "0", "-", "visualizer"]
    assert "0.40% of a core in 0.2 h" in section and "no owner explains 12% of it" in section


def test_the_report_shows_what_the_line_of_a_turn_adds_up():
    line = {"t": 10, "kind": "turn_attempt", **LINES["turn_attempt"]}
    summary = summarize([line, {**line, "reused": False, "tool_ms": 0, "steps": 1, "tools": 0}], since=0, until=100)
    groups = summary.turns.stages.groups
    assert groups["send to acknowledgement"].stats() == (2, 3, 3, 3)
    assert groups["acknowledgement to request"].stats()[1] == 4 and groups["first content to first frame"].stats()[1] == 5
    assert groups["all tools of a turn"].stats()[0] == 1 and "compaction" not in groups
    text = performance_report.render(summary)
    assert "First request over a connection already open  1/2" in text and "steps=2  tools=1" in text
