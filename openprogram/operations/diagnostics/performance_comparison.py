"""The performance log since the last deploy, beside the days before it.

``openprogram performance report`` prints it, and the deploy script does for
the version it is about to replace. The log keeps only what was slow, so a
faster version has fewer entries, not shorter ones: what is compared is how
much slow time there was for each hour in use. An hour in use is six stretches
of ten minutes with an entry of any kind; a night in which nobody works counts
neither for nor against a version. This reports and never judges: the same
work takes longer on a busy machine.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
import time

from openprogram.operations.diagnostics.performance_report import _ms, lag_key, percentile, read_records

STRETCH_SECONDS = 600
#: With less use than this on either side the numbers say nothing yet.
MIN_HOURS = 0.5
#: A row is listed as changed from this many seconds for each hour in use.
CHANGED_SECONDS = 0.5
KINDS = {"ws_load": "opening a conversation", "ws": "socket action", "http": "HTTP reply", "lag": "Worker loop late",
         "frame": "long frame", "gc": "memory collection"}


def _key(entry: dict) -> str:
    kind = entry["kind"]
    if kind == "ws_load":
        return "first read" if entry.get("cold") else "read again"
    if kind == "http":
        return f"{entry.get('method') or '?'} {entry.get('route') or '?'}"
    return str({"ws": entry.get("action"), "frame": entry.get("route")}.get(kind) or (lag_key(entry) if kind == "lag" else "all"))


@dataclass
class Window:
    """Slow time in one stretch of the log, by kind and by where it was."""

    stretches: set[int] = field(default_factory=set)
    times: dict[tuple[str, str], list[float]] = field(default_factory=lambda: defaultdict(list))

    @property
    def hours(self) -> float:
        return len(self.stretches) * STRETCH_SECONDS / 3600

    def add(self, entry: dict) -> None:
        self.stretches.add(int(float(entry["t"]) // STRETCH_SECONDS))
        if entry.get("kind") in KINDS:
            self.times[entry["kind"], _key(entry)].append(_ms(entry))

    def of_kind(self, kind: str) -> list[float]:
        return sorted(ms for (its, _where), all_ms in self.times.items() if its == kind for ms in all_ms)

    def per_hour(self, values: Iterable[float]) -> float:
        """Seconds of it for each hour in use."""
        return sum(values) / 1000 / self.hours if self.hours else 0.0


def windows(records: Iterable[dict], boundary: float) -> tuple[Window, Window]:
    before, after = Window(), Window()
    for entry in records:
        (after if float(entry.get("t") or 0) >= boundary else before).add(entry)
    return before, after


def _change(before: float, after: float) -> str:
    return f"{(after - before) / before * 100:+.0f}%" if before else "new" if after else ""


def render(before: Window, after: Window, *, boundary: float, days: float, top: int) -> str:
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(boundary))
    title = f"Since the deploy of {at} ({after.hours:.1f} h in use), beside the {days:g} days before ({before.hours:.1f} h in use)"
    if min(before.hours, after.hours) < MIN_HOURS:
        return f"{title}: too little use on one side to compare yet.\n"
    lines = [f"{title}.", "Seconds of slow work for each hour in use; the length of a slow one in ms.", "",
             f"  {'before':>8} {'after':>8} {'change':>7}   {'p50 ms':>13} {'p95 ms':>13}"]
    for kind, name in KINDS.items():
        old, new = before.of_kind(kind), after.of_kind(kind)
        if not old and not new:
            continue
        rate, now = before.per_hour(old), after.per_hour(new)
        half, most = (f"{percentile(old, share):.0f} -> {percentile(new, share):.0f}" for share in (0.5, 0.95))
        lines.append(f"  {rate:>8.1f} {now:>8.1f} {_change(rate, now):>7}   {half:>13} {most:>13}  {name}")
    changes = []
    for key in {*before.times, *after.times}:
        rate, now = before.per_hour(before.times.get(key, ())), after.per_hour(after.times.get(key, ()))
        if abs(now - rate) >= CHANGED_SECONDS:
            changes.append((now - rate, rate, now, key))
    for heading, rows in (("Slower", sorted((row for row in changes if row[0] > 0), reverse=True)),
                          ("Faster", sorted(row for row in changes if row[0] < 0))):
        if rows:
            lines += ["", f"{heading} most:"]
            lines += [f"  {rate:>8.1f} {now:>8.1f} {_change(rate, now):>7}   {KINDS[kind]}: {where}"
                      for _by, rate, now, (kind, where) in rows[:top]]
    return "\n".join(lines) + "\n"


def compare(directory: Path, boundary: float, *, days: float, top: int) -> str:
    """The comparison for the log in ``directory``; ``boundary`` is when the running version was deployed."""
    records = read_records(directory, boundary - days * 86400)
    before, after = windows(records, boundary)
    return render(before, after, boundary=boundary, days=days, top=top)
