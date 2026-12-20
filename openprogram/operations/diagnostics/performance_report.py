"""The weekly summary of the performance log: what was slowest, and where.

``openprogram performance report`` reads ``logs/performance.jsonl`` (and its rotated
files) for the last days and groups each kind of record:

- long frames by the script that ran longest in them, mapped through the
  source maps (``source_maps``) when they are present, and by route;
- event-loop lag by the innermost product call the loop was seen in;
- slow HTTP replies by method and route pattern;
- slow WebSocket actions by action.

Each group shows its count and the 50th and 95th percentile and largest
duration, ordered by the total time it cost. Each line at the top is a
candidate for an interaction scenario or a lint rule
(``docs/reference/design/ui/performance-architecture.html``).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

from openprogram.operations.diagnostics.performance_log import log_files
from openprogram.operations.diagnostics.source_maps import SourceMaps

DAYS = 7
TOP = 10


def read_records(directory: Path, since: float) -> Iterator[dict[str, Any]]:
    """Every record at or after ``since`` in the log files of ``directory``."""
    for path in log_files(directory):
        try:
            stream = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and float(entry.get("t") or 0) >= since:
                    yield entry


def percentile(values: list[float], share: float) -> float:
    """The nearest-rank percentile of sorted ``values``."""
    if not values:
        return 0.0
    rank = max(1, min(len(values), int(-(-share * len(values) // 1))))
    return values[rank - 1]


@dataclass
class Group:
    key: str
    durations: list[float] = field(default_factory=list)
    example: str = ""

    def add(self, ms: float, example: str = "") -> None:
        self.durations.append(ms)
        if example and not self.example:
            self.example = example

    @property
    def total(self) -> float:
        return sum(self.durations)

    def stats(self) -> tuple[int, float, float, float]:
        ordered = sorted(self.durations)
        return len(ordered), percentile(ordered, 0.5), percentile(ordered, 0.95), ordered[-1]


class Grouping:
    def __init__(self) -> None:
        self.groups: dict[str, Group] = {}

    def add(self, key: str, ms: float, example: str = "") -> None:
        self.groups.setdefault(key, Group(key)).add(ms, example)

    def worst(self, top: int) -> list[Group]:
        return sorted(self.groups.values(), key=lambda group: group.total, reverse=True)[:top]


def _ms(entry: dict) -> float:
    try:
        return float(entry.get("ms") or 0)
    except (TypeError, ValueError):
        return 0.0


def script_key(script: dict | None, maps: SourceMaps | None) -> tuple[str, bool]:
    """What a frame's longest script is called in the summary, and whether a map named it."""
    if not script:
        return "(no script attribution)", False
    url = str(script.get("url") or "")
    original = maps.resolve(url, script.get("pos")) if maps is not None else None
    if original is not None:
        return original.label(), True
    name = str(script.get("fn") or "") or "(anonymous)"
    if url:
        where = url.rsplit("/", 1)[-1]
        position = script.get("pos")
        suffix = f":{int(position)}" if isinstance(position, (int, float)) else ""
        return f"{name} @ {where}{suffix}", False
    invoker = str(script.get("invoker") or "")
    return (f"{name} via {invoker}" if invoker else name), False


def _innermost_product_call(stack: list[str]) -> str | None:
    for call in reversed(stack):
        if call.startswith("openprogram/"):
            where, _, name = call.partition(" ")
            return f"{where.rsplit(':', 1)[0]} {name}"
    return None


def lag_key(entry: dict) -> str:
    """What one lag record is grouped by: where the loop was first seen late."""
    looks = entry.get("looks")
    if not isinstance(looks, list) or not looks or not isinstance(looks[0], dict):
        return "(not seen: shorter than a look)"
    look = looks[0]
    if look.get("waiting"):
        return f"(loop idle; other threads: {look.get('others') or 'none'})"
    stack = [str(call) for call in look.get("stack") or []]
    found = _innermost_product_call(stack)
    if found:
        return found
    return stack[-1] if stack else "(empty stack)"


def _computer_use_route(entry: dict[str, Any]) -> str:
    family = str(entry.get("family") or "").strip()
    target = str(entry.get("target") or "").strip()
    if family and target and target != family:
        return f"{family}/{target}"
    return family or target or "unknown"


@dataclass
class ComputerUseRoute:
    key: str
    durations: list[float] = field(default_factory=list)
    first_ok: int = 0
    recovered_ok: int = 0

    def add(self, ms: float, *, ok: bool, recovered: bool) -> None:
        self.durations.append(ms)
        if ok:
            self.recovered_ok += 1
            if not recovered:
                self.first_ok += 1

    @property
    def count(self) -> int:
        return len(self.durations)

    @property
    def total(self) -> float:
        return sum(self.durations)

    @property
    def first_rate(self) -> float:
        return (self.first_ok / len(self.durations)) if self.durations else 0.0

    @property
    def recovered_rate(self) -> float:
        return (self.recovered_ok / len(self.durations)) if self.durations else 0.0

    def stats(self) -> tuple[int, float, float, float, float]:
        ordered = sorted(self.durations)
        return (
            len(ordered),
            self.first_rate,
            self.recovered_rate,
            percentile(ordered, 0.5),
            percentile(ordered, 0.95),
        )


@dataclass
class ComputerUseSummary:
    routes: dict[str, ComputerUseRoute] = field(default_factory=dict)
    causes: dict[str, int] = field(default_factory=dict)

    def add(self, entry: dict[str, Any]) -> None:
        route = _computer_use_route(entry)
        ms = _ms(entry)
        ok = bool(entry.get("ok"))
        recovered = bool(entry.get("recovered"))
        self.routes.setdefault(route, ComputerUseRoute(route)).add(ms, ok=ok, recovered=recovered)
        if not ok:
            cause = str(entry.get("cause") or "other").strip() or "other"
            self.causes[cause] = self.causes.get(cause, 0) + 1

    @property
    def total(self) -> int:
        return sum(route.count for route in self.routes.values())

    def ranked_routes(self, top: int | None = None) -> list[ComputerUseRoute]:
        ordered = sorted(self.routes.values(), key=lambda route: (-route.count, -route.total, route.key))
        return ordered if top is None else ordered[:top]

    def top_causes(self, limit: int = 5) -> list[tuple[str, int]]:
        return sorted(self.causes.items(), key=lambda item: (-item[1], item[0]))[:limit]


@dataclass
class Summary:
    since: float
    until: float
    frames_by_script: Grouping = field(default_factory=Grouping)
    frames_by_route: Grouping = field(default_factory=Grouping)
    lag: Grouping = field(default_factory=Grouping)
    http: Grouping = field(default_factory=Grouping)
    ws: Grouping = field(default_factory=Grouping)
    computer_use: ComputerUseSummary = field(default_factory=ComputerUseSummary)
    dropped: dict[str, int] = field(default_factory=dict)
    mapped: int = 0
    attributed: int = 0


def summarize(records: Iterable[dict], *, since: float, until: float,
              maps: SourceMaps | None = None) -> Summary:
    summary = Summary(since, until)
    for entry in records:
        kind = entry.get("kind")
        ms = _ms(entry)
        dropped = entry.get("dropped_before")
        if isinstance(dropped, int) and dropped > 0:
            summary.dropped[str(kind)] = summary.dropped.get(str(kind), 0) + dropped
        if kind == "frame":
            scripts = [s for s in entry.get("scripts") or [] if isinstance(s, dict)]
            longest = max(scripts, key=_ms, default=None)
            key, mapped = script_key(longest, maps)
            if longest is not None and longest.get("url"):
                summary.attributed += 1
                summary.mapped += mapped
            invoker = str((longest or {}).get("invoker") or "")
            summary.frames_by_script.add(key, ms, invoker)
            summary.frames_by_route.add(str(entry.get("route") or "/"), ms)
        elif kind == "lag":
            looks = entry.get("looks") or []
            example = ""
            if looks and isinstance(looks[0], dict) and looks[0].get("stack"):
                example = str(looks[0]["stack"][-1])
            summary.lag.add(lag_key(entry), ms, example)
        elif kind == "http":
            status = entry.get("status")
            summary.http.add(f"{entry.get('method') or '?'} {entry.get('route') or '?'}", ms,
                             f"status {status}" if status is not None else "no reply")
        elif kind == "ws":
            summary.ws.add(str(entry.get("action") or "?"), ms,
                           "side lane" if entry.get("side") else "")
        elif kind == "computer_use":
            summary.computer_use.add(entry)
    return summary


def _table(title: str, grouping: Grouping, top: int) -> list[str]:
    groups = grouping.worst(top)
    total = sum(len(group.durations) for group in grouping.groups.values())
    lines = [f"{title} ({total})"]
    if not groups:
        return [*lines, "  none", ""]
    lines.append(f"  {'count':>6} {'p50 ms':>8} {'p95 ms':>8} {'max ms':>8}  where")
    for group in groups:
        count, p50, p95, largest = group.stats()
        lines.append(f"  {count:>6} {p50:>8.0f} {p95:>8.0f} {largest:>8.0f}  {group.key}")
        if group.example:
            lines.append(f"  {'':>6} {'':>8} {'':>8} {'':>8}    {group.example}")
    return [*lines, ""]


def _computer_use_section(cu: ComputerUseSummary, top: int) -> list[str]:
    lines = [f"Computer use ({cu.total})"]
    routes = cu.ranked_routes(top)
    if not routes:
        lines.append("  none")
    else:
        lines.append(f"  {'count':>6} {'1st ok':>7} {'rec ok':>7} {'p50 ms':>8} {'p95 ms':>8}  route")
        for route in routes:
            count, first_rate, rec_rate, p50, p95 = route.stats()
            lines.append(
                f"  {count:>6} {first_rate * 100:>6.1f}% {rec_rate * 100:>6.1f}% {p50:>8.0f} {p95:>8.0f}  {route.key}"
            )
        causes = cu.top_causes(5)
        if causes:
            lines.append("  Top failure causes:")
            lines.append(f"  {'count':>6}  cause")
            for cause, count in causes:
                lines.append(f"  {count:>6}  {cause}")
    lines.append(
        "  Note: permission-layer blocks (approval timeouts and repeated-failure stops) "
        "occur before computer_use.run() and are not included here."
    )
    return [*lines, ""]


def render(summary: Summary, *, top: int = TOP) -> str:
    start = time.strftime("%Y-%m-%d %H:%M", time.localtime(summary.since))
    end = time.strftime("%Y-%m-%d %H:%M", time.localtime(summary.until))
    lines = [f"Performance log, {start} to {end}; groups ordered by the total time they cost.", ""]
    lines += _table("Long animation frames over 50 ms, by the script that ran longest",
                    summary.frames_by_script, top)
    if summary.attributed and summary.mapped < summary.attributed:
        lines += [f"  {summary.attributed - summary.mapped} of {summary.attributed} attributed frames "
                  "have no source map here; they show the minified position.", ""]
    lines += _table("Long animation frames, by route", summary.frames_by_route, top)
    lines += _table("Worker event-loop lag over 50 ms, by where the loop was",
                    summary.lag, top)
    lines += _table("HTTP replies over 100 ms (to their headers)", summary.http, top)
    lines += _table("WebSocket actions over 100 ms", summary.ws, top)
    lines += _computer_use_section(summary.computer_use, top)
    if summary.dropped:
        dropped = ", ".join(f"{kind} {count}" for kind, count in sorted(summary.dropped.items()))
        lines.append(f"Dropped by the per-minute cap: {dropped}.")
    return "\n".join(lines).rstrip() + "\n"


def report(directory: Path, map_roots: list[Path], *, days: float = DAYS, top: int = TOP,
           now: float | None = None) -> str:
    """The summary of the last ``days`` of the log in ``directory``, as text."""
    until = time.time() if now is None else now
    since = until - days * 86400
    summary = summarize(read_records(directory, since), since=since, until=until,
                        maps=SourceMaps(map_roots))
    return render(summary, top=top)
