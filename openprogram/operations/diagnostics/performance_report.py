"""The weekly summary of the performance log: what was slowest, and where.

``openprogram performance report`` reads ``logs/performance.jsonl`` (and its rotated
files) for the last days and groups each kind of record:

- long frames by the script that ran longest in them, mapped through the
  source maps (``source_maps``) when they are present, by route and by the
  control that was used, and what their time went to;
- event-loop lag by the innermost product call the loop was seen in;
- slow HTTP replies by method and route pattern;
- slow WebSocket actions by action;
- conversation latency by stage and owner, with usage and outcomes;
- what the Worker did on its own by owner, and how much of its processor time
  no owner or thread explains.

Each group shows its count and the 50th and 95th percentile and largest
duration, ordered by the total time it cost: for frames, by how long they kept
input waiting, so that a long frame that blocked nothing never comes first.
Development builds of the page are left out. Lines of every format of the log
are read (``performance_fields``). Each line at the top is a candidate for an
interaction scenario or a lint rule
(``docs/reference/design/ui/performance-architecture.html``).
"""
from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

from openprogram.host._platform.language import tr
from openprogram.operations.diagnostics.performance_fields import frame_fields, safe_fields
from openprogram.operations.diagnostics.performance_log import log_files
from openprogram.operations.diagnostics.source_maps import SourceMaps

DAYS = 7
TOP = 10


def _of_use(entry: dict[str, Any]) -> bool:
    """Whether somebody's use of the product made this line."""
    if entry.get("kind") == "frame":
        return not (frame_fields(entry) or {}).get("dev")
    return entry.get("kind") not in ("background", "background_total")


def read_records(directory: Path, since: float, *, everything: bool = False) -> Iterator[dict[str, Any]]:
    """The records of use at or after ``since`` in the log files of ``directory``.

    ``everything`` adds what the Worker writes when nobody uses it, and the
    frames of development builds.
    """
    for path in log_files(directory):
        try:
            stream = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                    if not isinstance(entry, dict) or float(entry.get("t") or 0) < since:
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
                if everything or _of_use(entry):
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
    #: What the group cost, where that is not how long it lasted.
    blocked: float | None = None

    def add(self, ms: float, example: str = "", blocked: float | None = None) -> None:
        self.durations.append(ms)
        if blocked is not None:
            self.blocked = (self.blocked or 0.0) + blocked
        if example and not self.example:
            self.example = example

    @property
    def total(self) -> float:
        return sum(self.durations)

    @property
    def cost(self) -> tuple[float, float]:
        return (self.total if self.blocked is None else self.blocked), self.total

    def stats(self) -> tuple[int, float, float, float]:
        ordered = sorted(self.durations)
        return len(ordered), percentile(ordered, 0.5), percentile(ordered, 0.95), ordered[-1]


class Grouping:
    def __init__(self) -> None:
        self.groups: dict[str, Group] = {}

    def add(self, key: str, ms: float, example: str = "", blocked: float | None = None) -> None:
        self.groups.setdefault(key, Group(key)).add(ms, example, blocked)

    def worst(self, top: int) -> list[Group]:
        return sorted(self.groups.values(), key=lambda group: group.cost, reverse=True)[:top]


def _ms(entry: dict) -> float:
    try:
        return float(entry.get("ms") or 0)
    except (TypeError, ValueError):
        return 0.0


def script_key(script: dict | None, maps: SourceMaps | None) -> tuple[str, bool]:
    """What a frame's longest script is called in the summary, and whether a map named it."""
    if not script:
        return tr("(no script attribution)", "（没有脚本归属信息）"), False
    url = str(script.get("url") or "")
    original = maps.resolve(url, script.get("pos")) if maps is not None else None
    if original is not None:
        return original.label(), True
    name = str(script.get("fn") or "") or tr("(anonymous)", "（匿名函数）")
    if url:
        where = url.rsplit("/", 1)[-1]
        position = script.get("pos")
        suffix = f":{int(position)}" if isinstance(position, (int, float)) else ""
        return f"{name} @ {where}{suffix}", False
    invoker = str(script.get("invoker") or "")
    return (tr(f"{name} via {invoker}", f"{name}，由 {invoker} 调用") if invoker else name), False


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
        return tr("(not seen: shorter than a look)", "（没有观察到：短于一次采样间隔）")
    look = looks[0]
    if look.get("waiting"):
        others = look.get("others") or "none"
        return tr(f"(loop idle; other threads: {others})", f"（事件循环空闲；其他线程：{'无' if others == 'none' else others}）")
    stack = [str(call) for call in look.get("stack") or []]
    found = _innermost_product_call(stack)
    if found:
        return found
    return stack[-1] if stack else tr("(empty stack)", "（调用栈为空）")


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


# A model with no visible text, a resumed run and a failed send have
# different denominators. Never fill missing or overlapping stages by subtraction.
_STAGES = {
    "turn_attempt": (
        ("ms", "attempt", "一次尝试"), ("ack_ms", "send to acknowledgement", "从发送到确认"),
        ("queue_ms", "execution queue", "执行队列"), ("request_ms", "acknowledgement to request", "从确认到请求"),
        ("start_ms", "request: start of the attempt", "请求前：启动执行尝试"),
        ("message_ms", "request: message and history", "请求前：保存消息并读取历史"),
        ("bind_ms", "request: context of the turn", "请求前：绑定回合上下文"),
        ("resolve_ms", "request: tools, model and prompt", "请求前：解析工具、模型和提示词"),
        ("context_ms", "request: assembly of the history", "请求前：组装历史"),
        ("send_ms", "request: loop and connection", "请求前：执行循环与连接"),
        ("frame_ms", "first content to first frame", "从首个内容到首帧"), ("tool_ms", "all tools of a turn", "一轮的全部工具"),
        ("compaction_ms", "compaction", "压缩"), ("finish_ms", "finish", "收尾"),
        ("cpu_ms", "processor time of a turn", "一轮的处理器时间"),
    ),
    "turn_context": (("ms", "context preparation", "准备上下文"),),
    "turn_model": (("ms", "model response", "模型响应"), ("first_token_ms", "first content", "首个内容"),
                   ("first_text_ms", "first text", "首段文字")),
    "turn_tool": (("ms", "tool wait", "等待工具"),),
    "turn_delivery": (("queue_ms", "delivery queue", "投递队列"), ("ms", "terminal send", "发送结束帧")),
}
# A turn without tools or compaction has a zero here; it is no sample of them.
_ONLY_WHEN_THERE = frozenset({"tool_ms", "compaction_ms"})


@dataclass
class TurnSummary:
    stages: Grouping = field(default_factory=Grouping)
    models: Grouping = field(default_factory=Grouping)
    tools: Grouping = field(default_factory=Grouping)
    counts: Counter = field(default_factory=Counter)
    outcomes: Counter = field(default_factory=Counter)
    retries: Counter = field(default_factory=Counter)
    samples: dict[str, list[dict]] = field(default_factory=dict)

    def add(self, kind: str, row: dict[str, Any]) -> None:
        for name, stage, stage_zh in _STAGES[kind]:
            if name in row and (row[name] or name not in _ONLY_WHEN_THERE):
                self.stages.add(tr(stage, stage_zh), row[name])
        self.counts[kind] += 1
        self.samples.setdefault(kind, []).append(row)
        if "status" in row:
            outcome = kind.removeprefix("turn_") + "." + row["status"]
            if "reason" in row:
                outcome += "/" + row["reason"]
            self.outcomes[outcome] += 1
        if kind == "turn_model":
            if "model" in row:
                self.models.add(row["model"], row["ms"])
            self.counts["retries"] += row.get("retries", 0)
            self.retries.update(row.get("retry_reasons", {}))
            if "input_tokens" in row and "output_tokens" in row:
                self.counts["usage"] += 1
                for name in ("input", "output", "cache_read", "cache_write"):
                    self.counts[name] += row.get(name + "_tokens", 0)
        elif kind == "turn_attempt":
            if "reused" in row:
                self.counts["connections"] += 1
                self.counts["reused"] += row["reused"]
        elif kind == "turn_tool":
            self.tools.add(row["tool"], row["ms"])
        elif kind == "turn_delivery" and "bytes" in row:
            self.counts["attempted"] += row["bytes"]
            if row["status"] == "completed":
                self.counts["sent"] += row["bytes"]


def _turn_section(summary: TurnSummary, top: int) -> list[str]:
    lines = _table(tr("Conversation timings, by observed stage", "对话耗时，按观察到的阶段"), summary.stages, len(summary.stages.groups))
    if not summary.samples:
        return lines
    counts = summary.counts
    if counts["turn_model"]:
        usage = tr("  Reported tokens", "  报告的 token 数") + f"  usage={counts['usage']}/{counts['turn_model']}"
        if counts["usage"]:
            usage += "  " + " ".join(f"{key}={counts[key]}" for key in ("input", "output", "cache_read", "cache_write"))
        lines.append(usage + f"  retries={counts['retries']}")
    if counts["connections"]:
        lines.append(tr("  First request over a connection already open", "  首个请求使用已打开的连接")
                     + f"  {counts['reused']}/{counts['connections']}")
    if counts["turn_delivery"]:
        lines.append(tr("  Terminal frame bytes", "  结束帧的字节数") + f"  sent={counts['sent']}  attempted={counts['attempted']}")
    for title, counter in ((tr("Outcomes", "结果"), summary.outcomes), (tr("Retry reasons", "重试原因"), summary.retries)):
        if counter:
            lines.append(f"  {title}  " + "  ".join(f"{key}={n}" for key, n in sorted(counter.items())))
    lines += ["", tr("Slowest observations per kind (local ID digests)", "每一类中最慢的记录（本机 ID 的摘要）")]
    for kind, rows in summary.samples.items():
        for row in sorted(rows, key=lambda r: r["ms"], reverse=True)[:top]:
            labels = "  ".join(f"{key}={row[key]}" for key in (
                "task", "execution", "attempt", "turn", "request", "model", "tool", "occurrence",
                "status", "reason", "steps", "tools", "ack_ms", "queue_ms", "request_ms", "start_ms", "message_ms",
                "bind_ms", "resolve_ms", "context_ms", "send_ms", "frame_ms", "tool_ms",
                "compaction_ms", "finish_ms", "cpu_ms", "process_cpu_ms", "reused", "load",
                "first_token_ms", "first_text_ms",
                "bytes", "input_tokens", "output_tokens", "retries",
            ) if key in row)
            lines.append(f"  {kind.removeprefix('turn_')}  {row['ms']:.2f} ms  {labels}")
    lines.append("")
    if summary.models.groups:
        lines += _table(tr("Model responses, by model digest", "模型响应，按模型的摘要"), summary.models, top)
    if summary.tools.groups:
        lines += _table(tr("Tool waits, by tool digest", "等待工具，按工具的摘要"), summary.tools, top)
    return lines


@dataclass
class Owner:
    """What one owner, or a thread of that name outside its passes, used."""

    passes: int = 0
    cpu_ms: float = 0.0
    reasons: Counter[str] = field(default_factory=Counter)


@dataclass
class BackgroundSummary:
    owners: dict[str, Owner] = field(default_factory=dict)
    totals: list[dict[str, Any]] = field(default_factory=list)

    def add(self, row: dict[str, Any]) -> None:
        owner = self.owners.setdefault(row.get("owner") or row["thread"], Owner())
        owner.passes += int(row.get("count", 0))
        owner.cpu_ms += row.get("cpu_ms", 0.0)
        owner.reasons.update(row.get("reasons", {}))


def _background_section(background: BackgroundSummary, top: int) -> list[str]:
    lines = [tr("What the Worker did on its own, by owner", "Worker 自行执行的工作，按所有者")]
    ms = sum(total.get("ms", 0) for total in background.totals)
    if not ms:
        return [*lines, tr("  none", "  无"), ""]
    cpu = sum(total["cpu_ms"] for total in background.totals)
    rest = sum(total.get("rest_cpu_ms", 0) for total in background.totals)
    quietest = min(total["cpu_ms"] / total["ms"] for total in background.totals if total.get("ms"))
    # A Chinese character takes two cells: a heading is padded to as many fewer characters.
    lines.append(tr(f"  {'% core':>7} {'per hour':>8} {'cpu ms':>7}  owner (passes for each hour; processor time of one)",
                    f"  {'% 核心':>5} {'每小时':>5} {'cpu ms':>7}  所有者（每小时运行的次数；一次的处理器时间）"))
    for name, owner in sorted(background.owners.items(), key=lambda item: item[1].cpu_ms, reverse=True)[:top]:
        each = f"{owner.cpu_ms / owner.passes:.2f}" if owner.passes else "-"
        why = ", ".join(f"{reason} {count}" for reason, count in owner.reasons.most_common(3))
        lines.append(f"  {owner.cpu_ms / ms * 100:>7.2f} {owner.passes / ms * 3_600_000:>8.0f} {each:>7}  {name}"
                     + (tr(f" ({why})", f"（{why}）") if why else ""))
    whole, hours, quiet, left = (f"{cpu / ms * 100:.2f}%", f"{ms / 3_600_000:.1f}", f"{quietest * 100:.2f}%",
                                 f"{rest / cpu * 100 if cpu else 0:.0f}%")
    lines.append(tr(f"  The Worker used {whole} of a core in {hours} h, requests and turns included, and "
                    f"{quiet} in the quietest stretch; no owner explains {left} of it.",
                    f"  在 {hours} 小时内，Worker 使用了一个核心的 {whole}，包括请求和对话轮次；最空闲的一段为 {quiet}；"
                    f"其中 {left} 没有对应的所有者。"))
    return [*lines, ""]


@dataclass
class Summary:
    since: float
    until: float
    turns: TurnSummary = field(default_factory=TurnSummary)
    filtered: bool = False
    frames_by_script: Grouping = field(default_factory=Grouping)
    frames_by_route: Grouping = field(default_factory=Grouping)
    frames_by_control: Grouping = field(default_factory=Grouping)
    frame_parts: Counter = field(default_factory=Counter)
    frames_with_parts: int = 0
    development_frames: int = 0
    background: BackgroundSummary = field(default_factory=BackgroundSummary)
    lag: Grouping = field(default_factory=Grouping)
    http: Grouping = field(default_factory=Grouping)
    ws: Grouping = field(default_factory=Grouping)
    computer_use: ComputerUseSummary = field(default_factory=ComputerUseSummary)
    dropped: dict[str, int] = field(default_factory=dict)
    mapped: int = 0
    attributed: int = 0


_FRAME_PARTS = {"script": ("scripts", "脚本"), "forced": ("style and layout forced within them", "脚本中强制的样式与布局计算"),
                "style": ("style and layout", "样式与布局"), "paint": ("painting", "绘制")}


def summarize(records: Iterable[dict], *, since: float, until: float,
              maps: SourceMaps | None = None, execution: str | None = None) -> Summary:
    summary = Summary(since, until, filtered=execution is not None)
    if execution is not None:
        from openprogram.runtime.events.turn_performance import digest
        selected = {execution, digest(execution)}
    for entry in records:
        kind = entry.get("kind")
        if not isinstance(kind, str):
            continue
        if execution is not None and kind not in _STAGES:
            continue
        dropped = entry.get("dropped_before")
        entry = safe_fields(kind, entry)
        if entry is None or (execution is not None and entry.get("execution") not in selected):
            continue
        if kind.startswith("turn_"):
            summary.turns.add(kind, entry)
        ms = _ms(entry)
        if isinstance(dropped, int) and dropped > 0:
            summary.dropped[str(kind)] = summary.dropped.get(str(kind), 0) + dropped
        if kind == "frame":
            if entry.get("dev"):
                summary.development_frames += 1
                continue
            scripts = entry.get("scripts") or []
            longest = max(scripts, key=_ms, default=None)
            key, mapped = script_key(longest, maps)
            if longest is not None and longest.get("url"):
                summary.attributed += 1
                summary.mapped += mapped
            invoker = str((longest or {}).get("invoker") or "")
            blocked = entry["blocking"]
            summary.frames_by_script.add(key, ms, invoker, blocked)
            summary.frames_by_route.add(entry["route"], ms, blocked=blocked)
            if "control" in entry:
                summary.frames_by_control.add(entry["control"], ms, blocked=blocked)
            if "script" in entry:  # The old format and a browser without them give no parts.
                summary.frames_with_parts += 1
                summary.frame_parts.update({part: entry[part] for part in ("ms", *_FRAME_PARTS) if part in entry})
        elif kind == "lag":
            looks = entry.get("looks") or []
            example = ""
            if looks and looks[0].get("stack"):
                example = str(looks[0]["stack"][-1])
            summary.lag.add(lag_key(entry), ms, example)
        elif kind == "http":
            status = entry.get("status")
            summary.http.add(f"{entry.get('method') or '?'} {entry.get('route') or '?'}", ms,
                             tr(f"status {status}", f"状态码 {status}") if status is not None else tr("no reply", "没有响应"))
        elif kind == "ws":
            summary.ws.add(str(entry.get("action") or "?"), ms,
                           tr("side lane", "旁路通道") if entry.get("side") else "")
        elif kind == "computer_use":
            summary.computer_use.add(entry)
        elif kind == "background":
            summary.background.add(entry)
        elif kind == "background_total":
            summary.background.totals.append(entry)
    return summary


def _table(title: str, grouping: Grouping, top: int) -> list[str]:
    groups = grouping.worst(top)
    total = sum(len(group.durations) for group in grouping.groups.values())
    lines = [tr(f"{title} ({total})", f"{title}（{total}）")]
    if not groups:
        return [*lines, tr("  none", "  无"), ""]
    blocked = any(group.blocked is not None for group in groups)
    lines.append(tr(f"  {'count':>6} {'p50 ms':>8} {'p95 ms':>8} {'max ms':>8}  " + ("blocked ms  " if blocked else "") + "where",
                    f"  {'次数':>4} {'p50 ms':>8} {'p95 ms':>8} {'最大 ms':>6}  " + (f"{'阻塞 ms':>8}  " if blocked else "") + "位置"))
    for group in groups:
        count, p50, p95, largest = group.stats()
        lines.append(f"  {count:>6} {p50:>8.0f} {p95:>8.0f} {largest:>8.0f}  "
                     + (f"{group.blocked or 0:>10.0f}  " if blocked else "") + group.key)
        if group.example:
            lines.append(f"  {'':>6} {'':>8} {'':>8} {'':>8}    {group.example}")
    return [*lines, ""]


def _computer_use_section(cu: ComputerUseSummary, top: int) -> list[str]:
    lines = [tr(f"Computer use ({cu.total})", f"电脑操作（{cu.total}）")]
    routes = cu.ranked_routes(top)
    if not routes:
        lines.append(tr("  none", "  无"))
    else:
        lines.append(tr(f"  {'count':>6} {'1st ok':>7} {'rec ok':>7} {'p50 ms':>8} {'p95 ms':>8}  route",
                        f"  {'次数':>4} {'首次':>5} {'恢复后':>4} {'p50 ms':>8} {'p95 ms':>8}  方式（首次成功率；恢复后的成功率）"))
        for route in routes:
            count, first_rate, rec_rate, p50, p95 = route.stats()
            lines.append(
                f"  {count:>6} {first_rate * 100:>6.1f}% {rec_rate * 100:>6.1f}% {p50:>8.0f} {p95:>8.0f}  {route.key}"
            )
        causes = cu.top_causes(5)
        if causes:
            lines.append(tr("  Top failure causes:", "  主要的失败原因："))
            lines.append(tr(f"  {'count':>6}  cause", f"  {'次数':>4}  原因"))
            for cause, count in causes:
                lines.append(f"  {count:>6}  {cause}")
    lines.append(tr(
        "  Note: permission-layer blocks (approval timeouts and repeated-failure stops) "
        "occur before computer_use.run() and are not included here.",
        "  说明：权限层的拦截（审批超时和重复失败后的停止）发生在 computer_use.run() 之前，不计入这里。",
    ))
    return [*lines, ""]


def render(summary: Summary, *, top: int = TOP) -> str:
    start = time.strftime("%Y-%m-%d %H:%M", time.localtime(summary.since))
    end = time.strftime("%Y-%m-%d %H:%M", time.localtime(summary.until))
    lines = [tr(f"Performance log, {start} to {end}; groups ordered by the total time they cost, "
                "long frames by how long they kept input waiting.",
                f"性能日志，{start} 至 {end}；各组按总耗时排列，长帧按它们让输入等待的时间排列。"), ""]
    lines += _turn_section(summary.turns, top)
    if summary.filtered:
        if summary.dropped:
            lines.append(tr("Sampling limits dropped observations across executions in this period.",
                            "这段时间内，采样上限丢弃了一些执行的记录。"))
        return "\n".join(lines).rstrip() + "\n"
    lines += _table(tr("Long animation frames over 50 ms, by the script that ran longest", "超过 50 ms 的长动画帧，按运行最久的脚本"),
                    summary.frames_by_script, top)
    if summary.attributed and summary.mapped < summary.attributed:
        unmapped = summary.attributed - summary.mapped
        lines += [tr(f"  {unmapped} of {summary.attributed} attributed frames "
                     "have no source map here; they show the minified position.",
                     f"  {summary.attributed} 个有归属信息的帧中，{unmapped} 个在这里没有 source map，显示的是压缩后的位置。"), ""]
    if summary.development_frames:
        lines += [tr(f"  {summary.development_frames} frames of development builds are left out.",
                     f"  不包含开发构建的 {summary.development_frames} 个帧。"), ""]
    lines += _table(tr("Long animation frames, by route", "长动画帧，按页面路径"), summary.frames_by_route, top)
    if summary.frames_by_control.groups:
        lines += _table(tr("Long animation frames in which a control was used", "使用控件时的长动画帧"), summary.frames_by_control, top)
    if summary.frame_parts["ms"]:
        lines += [tr(f"  Of the time of {summary.frames_with_parts} frame{'s'[:summary.frames_with_parts != 1]}: ",
                     f"  {summary.frames_with_parts} 个帧的时间中：") + tr(", ", "，").join(
            f"{tr(*name)} {summary.frame_parts[part] / summary.frame_parts['ms'] * 100:.0f}%"
            for part, name in _FRAME_PARTS.items() if summary.frame_parts[part]) + tr(".", "。"), ""]
    lines += _table(tr("Worker event-loop lag over 50 ms, by where the loop was", "超过 50 ms 的 Worker 事件循环延迟，按事件循环所在的位置"),
                    summary.lag, top)
    lines += _table(tr("HTTP replies over 100 ms (to their headers)", "超过 100 ms 的 HTTP 响应（到响应头为止）"), summary.http, top)
    lines += _table(tr("WebSocket actions over 100 ms", "超过 100 ms 的 WebSocket 操作"), summary.ws, top)
    lines += _computer_use_section(summary.computer_use, top)
    lines += _background_section(summary.background, top)
    if summary.dropped:
        dropped = ", ".join(f"{kind} {count}" for kind, count in sorted(summary.dropped.items()))
        lines.append(tr(f"Dropped by the per-minute cap: {dropped}.", f"因每分钟的上限而丢弃：{dropped}。"))
    return "\n".join(lines).rstrip() + "\n"


def report(directory: Path, map_roots: list[Path], *, days: float = DAYS, top: int = TOP,
           now: float | None = None, execution: str | None = None) -> str:
    """The summary of the last ``days`` of the log in ``directory``, as text."""
    until = time.time() if now is None else now
    since = until - days * 86400
    summary = summarize(read_records(directory, since, everything=True), since=since, until=until,
                        maps=SourceMaps(map_roots), execution=execution)
    return render(summary, top=top)
