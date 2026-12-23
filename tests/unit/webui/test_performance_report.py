"""``openprogram performance report``: the log grouped by where the time went.

``operations/diagnostics/performance_report`` and ``source_maps``: frames are
grouped by their longest script, mapped to its source when a map is found,
lag by the product call the loop was in, replies by route and action.
"""
from __future__ import annotations

import json

from openprogram.interfaces.cli.application import build_parser
from openprogram.interfaces.cli.commands.maintenance.performance import _cmd_performance as performance_command
from openprogram.operations.diagnostics import performance_comparison, performance_report, source_maps
from openprogram.operations.diagnostics.performance_report import report, summarize

_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def _vlq(*values: int) -> str:
    out = ""
    for value in values:
        value = (-value << 1) | 1 if value < 0 else value << 1
        while True:
            digit, value = value & 31, value >> 5
            out += _B64[digit | (32 if value else 0)]
            if not value:
                break
    return out


def _maps(tmp_path):
    """A chunk of two lines; ``render`` at line 2 column 4 maps to components/list.tsx:20."""
    chunk = tmp_path / "maps" / "_next" / "static" / "chunks" / "page-abc.js"
    chunk.parent.mkdir(parents=True)
    chunk.write_text("var a=1;\nfoo(){render()}\n", encoding="utf-8")
    mappings = ";".join([
        _vlq(0, 0, 0, 0, 0),
        ",".join([_vlq(0, 0, 4, 0, 1), _vlq(4, 0, 15, 2, 0)]),
    ])
    (chunk.parent / "page-abc.js.map").write_text(json.dumps({
        "version": 3, "sources": ["webpack://_N_E/./components/list.tsx"],
        "names": ["a", "render"], "mappings": mappings,
    }), encoding="utf-8")
    return source_maps.SourceMaps([tmp_path / "missing", tmp_path / "maps"])


def test_vlq_decodes_what_it_encodes():
    assert source_maps.decode_vlq(_vlq(0, -3, 17, 1024)) == [0, -3, 17, 1024]


def test_a_character_position_maps_to_its_source(tmp_path):
    maps = _maps(tmp_path)
    # "var a=1;\n" is 9 characters; position 13 is line 2 column 4.
    original = maps.resolve("http://127.0.0.1:18200/_next/static/chunks/page-abc.js", 13)
    assert (original.source, original.line, original.name) == ("components/list.tsx", 20, "render")
    assert original.label() == "render (components/list.tsx:20)"
    assert maps.resolve("/_next/static/chunks/other.js", 13) is None
    assert maps.resolve("/_next/static/chunks/page-abc.js", None) is None


def test_a_map_put_together_from_parts_is_read(tmp_path):
    """Turbopack writes an index map for a chunk it joins from parts, and names sources by the repository."""
    chunk = tmp_path / "_next" / "static" / "chunks" / "3-v_t8m0.js"
    chunk.parent.mkdir(parents=True)
    chunk.write_text("a();b()\nc()\n", encoding="utf-8")

    def part(line: int, column: int, source: str, *segments: str) -> dict:
        return {"offset": {"line": line, "column": column}, "map": {
            "version": 3, "sources": [source], "names": [source[-1]], "mappings": ";".join(segments)}}

    (chunk.parent / "3-v_t8m0.js.map").write_text(json.dumps({"version": 3, "sections": [
        part(0, 0, "turbopack:///[project]/apps/web/lib/a", _vlq(0, 0, 4, 0, 0)),
        part(0, 4, "turbopack:///[project]/node_modules/x/b", _vlq(0, 0, 9, 0, 0), _vlq(0, 0, 1, 0)),
    ]}), encoding="utf-8")
    maps = source_maps.SourceMaps([tmp_path])
    found = [maps.resolve("/_next/static/chunks/3-v_t8m0.js", position) for position in (0, 5, 8)]
    assert [each.label() for each in found] == ["a (lib/a:5)", "b (node_modules/x/b:10)", "node_modules/x/b:11"]


def test_line_starts_count_utf16_units():
    assert source_maps.line_starts("ab\ncd") == [0, 3]
    assert source_maps.line_starts("\U0001F600\nx") == [0, 3], "an emoji is two units"


def _records():
    script = {"url": "/_next/static/chunks/page-abc.js", "pos": 13, "ms": 80, "invoker": "onclick"}
    return [
        {"t": 10, "kind": "frame", "ms": 120, "route": "/chat", "scripts": [script, {"ms": 5}]},
        {"t": 11, "kind": "frame", "ms": 60, "route": "/chat", "scripts": [script]},
        {"t": 12, "kind": "frame", "ms": 300, "route": "/settings",
         "scripts": [{"url": "/_next/static/chunks/nomap.js", "fn": "hx", "pos": 7, "ms": 250}]},
        {"t": 13, "kind": "frame", "ms": 55, "route": "/settings", "entry": "longtask"},
        {"t": 14, "kind": "lag", "ms": 90, "looks": [{"at_ms": 55, "stack": [
            "asyncio/events.py:80 _run", "openprogram/state/store.py:12 load", "json/decoder.py:3 decode"]}]},
        {"t": 15, "kind": "lag", "ms": 70, "looks": [{"at_ms": 52, "stack": [
            "openprogram/state/store.py:14 load"]}], "dropped_before": 4},
        {"t": 16, "kind": "lag", "ms": 60},
        {"t": 17, "kind": "lag", "ms": 400, "looks": [{"at_ms": 50, "stack": ["selectors.py:1 select"],
                                                        "waiting": True, "others": "pool in x.py:2 hash"}]},
        {"t": 18, "kind": "http", "ms": 150, "method": "GET", "route": "/api/sessions", "status": 200},
        {"t": 19, "kind": "http", "ms": 250, "method": "GET", "route": "/api/sessions", "status": 200},
        {"t": 20, "kind": "ws", "ms": 130, "action": "load_session", "side": True},
    ]


def test_records_group_by_where_the_time_went(tmp_path):
    summary = summarize(_records(), since=0, until=100, maps=_maps(tmp_path))
    scripts = {group.key: group.stats() for group in summary.frames_by_script.groups.values()}
    assert scripts["render (components/list.tsx:20)"] == (2, 60, 120, 120)
    assert scripts["hx @ nomap.js:7"] == (1, 300, 300, 300)
    assert scripts["(no script attribution)"][0] == 1
    assert summary.attributed == 3 and summary.mapped == 2
    assert [group.key for group in summary.frames_by_route.worst(5)] == ["/settings", "/chat"]
    lag = {group.key: group.stats()[0] for group in summary.lag.groups.values()}
    assert lag == {"openprogram/state/store.py load": 2, "(not seen: shorter than a look)": 1,
                   "(loop idle; other threads: pool in x.py:2 hash)": 1}
    assert summary.http.groups["GET /api/sessions"].stats() == (2, 150, 250, 250)
    assert summary.ws.groups["load_session"].stats()[0] == 1
    assert summary.dropped == {"lag": 4}


def test_percentiles_are_nearest_rank():
    values = sorted(range(1, 101))
    assert performance_report.percentile(values, 0.5) == 50
    assert performance_report.percentile(values, 0.95) == 95
    assert performance_report.percentile([7], 0.95) == 7
    assert performance_report.percentile([], 0.5) == 0


def test_the_report_reads_only_the_last_days_across_rotated_files(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    day = 86400
    old = {"t": 1000 * day - 8 * day, "kind": "ws", "ms": 999, "action": "too_old"}
    (logs / "performance.jsonl.1").write_text(json.dumps(old) + "\n" + json.dumps(
        {"t": 1000 * day - day, "kind": "ws", "ms": 200, "action": "rotated"}) + "\n")
    (logs / "performance.jsonl").write_text("not json\n" + json.dumps(
        {"t": 1000 * day - 60, "kind": "ws", "ms": 300, "action": "recent"}) + "\n")
    text = report(logs, [tmp_path / "maps"], days=7, now=1000 * day)
    assert "recent" in text and "rotated" in text and "too_old" not in text
    assert text.index("recent") < text.index("rotated"), "worst total first"
    assert "WebSocket actions over 100 ms (2)" in text
    assert "Long animation frames over 50 ms, by the script that ran longest (0)" in text


def test_computer_use_summary_rates_percentiles_ordering_and_top_five_causes():
    records = [
        # browser/chrome: 4 calls -> 1 first-try ok, 1 recovered ok, 2 failed (connect, lost)
        {"t": 10, "kind": "computer_use", "family": "browser", "target": "chrome", "ok": True, "ms": 100},
        {"t": 11, "kind": "computer_use", "family": "browser", "target": "chrome", "ok": True,
         "recovered": "reconnect", "ms": 200},
        {"t": 12, "kind": "computer_use", "family": "browser", "target": "chrome", "ok": False,
         "cause": "connect", "ms": 300},
        {"t": 13, "kind": "computer_use", "family": "browser", "target": "chrome", "ok": False,
         "cause": "lost", "ms": 400},
        # window: 3 calls -> 2 first-try ok, 1 failed (element)
        {"t": 14, "kind": "computer_use", "family": "window", "target": "window", "ok": True, "ms": 50},
        {"t": 15, "kind": "computer_use", "family": "window", "target": "window", "ok": True, "ms": 150},
        {"t": 16, "kind": "computer_use", "family": "window", "target": "window", "ok": False,
         "cause": "element", "ms": 250},
        # browser/built_in: 2 calls -> 1 recovered ok, 1 failed (connect)
        {"t": 17, "kind": "computer_use", "family": "browser", "target": "built_in", "ok": True,
         "recovered": "wake_page", "ms": 120},
        {"t": 18, "kind": "computer_use", "family": "browser", "target": "built_in", "ok": False,
         "cause": "connect", "ms": 220},
        # screen: 1 call -> 1 failed (timeout)
        {"t": 19, "kind": "computer_use", "family": "screen", "target": "screen", "ok": False,
         "cause": "timeout", "ms": 500},
    ]
    summary = summarize(records, since=0, until=100)
    cu = summary.computer_use
    assert cu.total == 10
    ranked = cu.ranked_routes()
    assert [r.key for r in ranked] == ["browser/chrome", "window", "browser/built_in", "screen"]

    chrome = cu.routes["browser/chrome"]
    assert chrome.stats() == (4, 0.25, 0.5, 200.0, 400.0)
    window = cu.routes["window"]
    assert window.stats() == (3, 2 / 3, 2 / 3, 150.0, 250.0)
    built_in = cu.routes["browser/built_in"]
    assert built_in.stats() == (2, 0.0, 0.5, 120.0, 220.0)
    screen = cu.routes["screen"]
    assert screen.stats() == (1, 0.0, 0.0, 500.0, 500.0)

    assert cu.top_causes(5) == [("connect", 2), ("element", 1), ("lost", 1), ("timeout", 1)]

    text = performance_report.render(summary)
    assert "Computer use (10)" in text
    assert text.index("browser/chrome") < text.index("window") < text.index("browser/built_in") < text.index("screen")
    assert "25.0%" in text and "50.0%" in text and "66.7%" in text
    assert "Top failure causes:" in text
    assert "connect" in text
    assert "permission-layer" in text.lower()


def test_computer_use_top_causes_caps_at_five():
    causes = ["connect", "connect", "connect", "element", "element", "timeout", "lost", "page", "app_busy"]
    records = [
        {"t": 10 + i, "kind": "computer_use", "family": "window", "ok": False, "cause": c, "ms": 10}
        for i, c in enumerate(causes)
    ]
    summary = summarize(records, since=0, until=100)
    top5 = summary.computer_use.top_causes(5)
    assert len(top5) == 5
    assert top5 == [("connect", 3), ("element", 2), ("app_busy", 1), ("lost", 1), ("page", 1)]
    text = performance_report.render(summary)
    causes_block = text.split("Top failure causes:", 1)[1].split("Note:", 1)[0]
    assert "timeout" not in causes_block


def test_turn_statistics_count_each_observed_stage_and_omit_unknown_samples():
    ids = {"task": "1"*20, "turn": "2"*20, "execution": "3"*20, "attempt": "4"*20}
    records = [
        {**ids, "kind": "turn_model", "request": f"{i:020x}", "model": "5"*20, "status": "completed",
         "ms": i + 100, "first_text_ms": i, "retries": 0}
        for i in range(1, 101)
    ]
    records += [
        {**ids, "kind": "turn_model", "request": "6"*20, "ms": 150, "status": "cancelled",
         "input_tokens": 0, "output_tokens": 0, "retries": 1, "retry_reasons": {"rate_limit": 1}},
        {**ids, "kind": "turn_attempt", "ms": 120, "queue_ms": 10, "finish_ms": 0,
         "status": "cancelled", "reason": "cancel.user"},
        {**ids, "kind": "turn_delivery", "ms": 11, "queue_ms": 8, "bytes": 108, "status": "completed"},
        {**ids, "kind": "turn_delivery", "ms": 25, "queue_ms": 0, "bytes": 321, "status": "failed"},
        {**ids, "kind": "turn_tool", "ms": -2, "status": "completed", "tool": "/Users/secret"},
        {**ids, "kind": "turn_model", "ms": float("nan"), "reason": "raw message"},
    ]
    summary = summarize(records, since=0, until=100)
    groups = summary.turns.stages.groups
    assert groups["first text"].stats() == (100, 50, 95, 100)
    assert groups["model response"].stats() == (101, 150, 195, 200)
    assert groups["finish"].stats() == (1, 0, 0, 0)
    assert groups["delivery queue"].stats() == (2, 0, 8, 8)
    assert groups["terminal send"].stats() == (2, 11, 25, 25)
    assert "tool wait" not in groups
    text = performance_report.render(summary)
    assert "input=0" in text and "usage=1/101" in text and "retries=1" in text
    assert "cancel.user" in text and "rate_limit" in text
    assert "sent=108" in text and "attempted=429" in text
    assert "secret" not in text and "raw message" not in text


def test_turn_log_boundary_discards_untrusted_strings_and_invalid_numbers(tmp_path):
    from openprogram.operations.diagnostics.performance_log import PerfLog

    log = PerfLog(tmp_path / "performance.jsonl", start=False)
    try:
        common = {"execution": "1"*20, "turn": "2"*20, "attempt": "3"*20, "task": "4"*20}
        assert log.record(
            "turn_model", **common, request="5"*20, status="completed", ms=5,
            model="/Users/private/model", reason="private reason", input_tokens=True, output_tokens=-20,
            first_text_ms=float("inf"), retry_reasons={"private request": 1, "rate_limit": 1},
            prompt="private prompt", arguments={"file": "private"}, result="private",
        )
        assert not log.record("turn_tool", **common, tool="private tool", ms=float("nan"))
        assert not log.record("turn_context", **{**common, "execution": "private"}, ms=2)
    finally:
        log.close()
    wire = log.path.read_text()
    assert "private" not in wire
    row = json.loads(wire)
    assert row["request"] == "5"*20 and row["ms"] == 5
    assert "input_tokens" not in row and "output_tokens" not in row and "first_text_ms" not in row
    assert row["retry_reasons"] == {"rate_limit": 1}


def test_tool_sample_pressure_leaves_attempts_observable_and_counts_drops(tmp_path):
    from openprogram.operations.diagnostics.performance_log import PerfLog

    now = 11
    log = PerfLog(tmp_path / "performance.jsonl", start=False, clock=lambda: now,
                  per_minute={"turn_tool": 1, "turn_attempt": 1})
    ids = {"task": "1"*20, "turn": "2"*20, "execution": "3"*20, "attempt": "4"*20}
    tool = {**ids, "occurrence": "5"*20, "tool": "6"*20, "ms": 1, "status": "completed"}
    try:
        assert log.record("turn_tool", **tool)
        assert not log.record("turn_tool", **tool)
        assert log.record("turn_attempt", **ids, ms=20, status="completed")
        now += 60
        assert log.record("turn_tool", **tool)
    finally:
        log.close()
    summary = summarize(performance_report.read_records(tmp_path, 0), since=0, until=100)
    assert summary.dropped == {"turn_tool": 1}
    assert summary.turns.stages.groups["attempt"].stats() == (1, 20, 20, 20)
HOUR = 3600
DEPLOYED = 1000 * 24 * HOUR


def _in_use(start: float, hours: int, each: float, **entry) -> list[dict]:
    """``each`` ms of ``entry`` in every ten minutes of ``hours``."""
    return [{"t": start + index * 600, "ms": each, **entry} for index in range(hours * 6)]


def test_the_comparison_sets_slow_time_for_each_hour_in_use_beside_the_days_before(tmp_path):
    switch = {"kind": "ws_load", "cold": True}
    records = [*_in_use(DEPLOYED - 40 * HOUR, 10, 500, **switch),
               *_in_use(DEPLOYED - 40 * HOUR, 10, 900, kind="ws", action="search_messages"),
               # A twentieth of the time, twice as slow: the total alone would look faster.
               *_in_use(DEPLOYED + HOUR, 2, 1000, **switch),
               {"t": DEPLOYED - 9 * 24 * HOUR, "kind": "ws", "ms": 999999, "action": "too_old"}]
    (tmp_path / "performance.jsonl").write_text("".join(json.dumps(entry) + "\n" for entry in records))

    text = performance_comparison.compare(tmp_path, DEPLOYED, days=7, top=5)

    assert "(2.0 h in use), beside the 7 days before (10.0 h in use)" in text
    slower, faster = text.split("Slower most:")[1].split("Faster most:")
    assert slower.split() == "3.0 6.0 +100% opening a conversation: first read".split()
    assert faster.split() == "5.4 0.0 -100% socket action: search_messages".split()
    assert "500 -> 1000" in text and "too_old" not in text


def test_too_little_use_is_not_compared(tmp_path):
    (tmp_path / "performance.jsonl").write_text(json.dumps({"t": DEPLOYED + 5, "kind": "ws", "ms": 900, "action": "a"}) + "\n")
    assert "too little use on one side to compare yet" in performance_comparison.compare(tmp_path, DEPLOYED, days=7, top=5)


def test_the_command_compares_the_running_deploy_and_only_that_when_asked(tmp_path, monkeypatch, capsys):
    from openprogram.operations.worker import dev_instance

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("openprogram.state.paths.get_logs_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(dev_instance, "dev_state_dir", lambda: tmp_path)
    (tmp_path / "logs").mkdir()
    parser = build_parser()

    def printed(*arguments: str) -> str:
        assert performance_command(parser.parse_args(["performance", "report", *arguments])) == 0
        return capsys.readouterr().out

    assert printed("--since-deploy") == "No deploy is recorded for this profile, so there is nothing to compare.\n"
    assert "Since the deploy" not in printed()
    (tmp_path / dev_instance.DEPLOY_RESULT_FILE).write_text(json.dumps({"finished_at": DEPLOYED}))
    assert printed("--since-deploy").startswith("Since the deploy of ")
    assert "Long animation frames" not in printed("--since-deploy")
    whole = printed()
    assert whole.index("Since the deploy of ") < whole.index("Long animation frames")
