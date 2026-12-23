"""Holds the counted work of the Worker and of the page against its budgets.

    python -m scripts.testing.perf worker    paths of the Worker (work_paths.py), about 40 s
    python -m scripts.testing.perf page      paths of the page (page_work.py), about 6 s

Both read section ``work`` of the budget file: for every path and count the
most it may be, the least it was where it moves between runs, the reason, and
what it came from when it was set. A
count over its budget is refused with both numbers and with what grew most.
So is a budget raised above the one of ``--base`` under the reason it had.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from . import budgets as budget_file

ROOT = Path(__file__).resolve().parents[3]
#: How many contributors a budget keeps, largest first.
KEPT = 6
#: Of these it keeps all: a new module is a small part of thousands, and is to be named.
KEPT_WHOLE = {"modules_total"}
#: Written for a count that has no budget yet; the check refuses it.
NO_REASON = "(no reason given)"
Counted = dict[str, dict[str, dict[str, int]]]  # {path: {metric: {contributor: count}}}


def allowance(work: dict, metric: str, most: int) -> int:
    rule = work["tolerance"].get(metric, {})
    return int(most + max(rule.get("min", 0), most * rule.get("ratio", 0)))


def grew_most(now: dict[str, int], budget: dict, whole: bool = False) -> str:
    """What grew most, and from what. The budget keeps only its largest contributors: of
    another one it is known that it had at most the smallest of those, so when the known
    ones explain less than half of the growth, the largest of the others are named."""
    before = budget["from"]
    unlisted = min(before.values()) if len(before) >= KEPT and not whole else 0
    name = max(now, key=lambda one: (now[one] - before.get(one, 0), now[one]))
    growth = sum(now.values()) - budget["most"]
    known = max((one for one in now if one in before), key=lambda one: now[one] - before[one], default=None)
    if whole:
        pass
    elif known is not None and (now[known] - before[known]) * 2 >= growth:
        name = known
    elif unlisted:
        others = sorted((one for one in now if one not in before), key=lambda one: (-now[one], one))[:3]
        return ", ".join(f"{one}: {now[one]:,}" for one in others) + f" (each was at most {unlisted:,})"
    return f"{name}: {now[name]:,}, was {before.get(name, 0):,}"


def over_budget(work: dict, counted: Counted) -> list[tuple[str, str]]:
    """``(what is wrong, the numbers)`` for every count over its budget."""
    found = []
    for path, metrics in counted.items():
        budgets = work["budgets"].get(path)
        if budgets is None:
            found.append((f"{path}: no budgets for this path", "set them with --update-budgets"))
            continue
        for metric, now in metrics.items():
            budget = budgets.get(metric, {"most": 0, "from": {}})
            count, allowed = sum(now.values()), allowance(work, metric, budget["most"])
            if count > allowed:
                found.append((f"{path}: {metric} is over its budget",
                              f"budget {budget['most']:,}" + (f" (up to {allowed:,} passes)" if allowed != budget["most"] else "")
                              + f", now {count:,}; grew most: {grew_most(now, budget, metric in KEPT_WHOLE)}"))
    return found


def raised(work: dict, before: dict) -> list[tuple[str, str]]:
    """Budgets and tolerances above those of ``before`` whose reason did not change."""
    found = []
    for path, budgets in work["budgets"].items():
        for metric, budget in budgets.items():
            reason = budget.get("reason", "").strip()
            old = before.get("budgets", {}).get(path, {}).get(metric, {})
            if not reason or reason == NO_REASON:
                found.append((f"{path}: {metric} has a budget without a reason", f"budget {budget['most']:,}"))
            elif old and budget["most"] > old["most"] and reason == old["reason"].strip():
                found.append((f"{path}: {metric} was raised under its old reason",
                              f"budget {old['most']:,}, now {budget['most']:,}; say why in its reason: {reason}"))
    for metric, rule in work["tolerance"].items():
        old = before.get("tolerance", {}).get(metric)
        looser = old and any(rule.get(name, 0) > old.get(name, 0) for name in ("ratio", "min"))
        if not rule.get("reason", "").strip() or looser and rule["reason"].strip() == old["reason"].strip():
            found.append((f"tolerance: {metric} needs a reason of its own", json.dumps(rule)))
    return found


def largest(runs: list[Counted]) -> Counted:
    """Every path and metric from the run in which it was largest."""
    most: Counted = {}
    for run in runs:
        for path, metrics in run.items():
            for metric, now in metrics.items():
                kept = most.setdefault(path, {})
                if metric not in kept or sum(now.values()) > sum(kept[metric].values()):
                    kept[metric] = now
    return most


def updated(work: dict, runs: list[Counted], reason: str | None) -> dict:
    """The section with the counts of ``runs`` as its budgets. A raised one takes ``reason``, a lowered
    one keeps its own. A budget is lowered only when every run was below the least seen before: a few
    runs do not show how far a count moves."""
    budgets = {path: dict(held) for path, held in work["budgets"].items()}
    for path, metrics in largest(runs).items():
        old, new = budgets.get(path, {}), {}
        for metric, now in sorted(metrics.items()):
            most = sum(now.values())
            least = min(sum(run[path].get(metric, {}).values()) for run in runs if path in run)
            known = old.get(metric)
            seen = known.get("least", known["most"]) if known else 0
            if known and seen <= most <= known["most"]:
                # In the range seen before: a smaller count widens it, the largest one still happens.
                new[metric] = known if least >= seen else {**known, "least": least}
            elif most:
                why = known["reason"] if known and most <= known["most"] else reason or NO_REASON
                top = sorted(now.items(), key=lambda item: (-item[1], item[0]))[:None if metric in KEPT_WHOLE else KEPT]
                new[metric] = {"most": most, **({"least": least} if least < most else {}), "reason": why, "from": dict(top)}
        budgets[path] = new
    return dict(work, budgets=budgets)


def section_at(revision: str) -> dict:
    """The budgets of another revision; none when it had none."""
    path = budget_file.BUDGETS.relative_to(ROOT).as_posix()
    done = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    return json.loads(done.stdout).get("work", {}) if done.returncode == 0 else {}


def spread(runs: list[Counted]) -> list[str]:
    lines = []
    for path, metrics in largest(runs).items():
        for metric in metrics:
            counts = [sum(run.get(path, {}).get(metric, {}).values()) for run in runs]
            if min(counts) != max(counts):
                lines.append(f"{path} {metric}: {min(counts):,}..{max(counts):,}")
    return lines


def _load() -> str:
    return " ".join(f"{one:.0f}" for one in os.getloadavg()) if hasattr(os, "getloadavg") else "unknown"


def main(name: str, paths: Iterable[str], measure: Callable[[], Iterable[tuple[str, dict]]], argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"python -m scripts.testing.perf {name}",
                                     description=f"Hold the counted work of the {name} against its budgets.")
    parser.add_argument("--base", metavar="REV", help="refuse budgets raised since this revision without a new reason")
    parser.add_argument("--runs", type=int, default=1, help="count so many times and show what moved between runs")
    parser.add_argument("--json", type=Path, help="write everything counted here")
    parser.add_argument("--update-budgets", action="store_true", help="make these counts the budgets")
    parser.add_argument("--reason", help="with --update-budgets: why the budgets that rise do")
    parser.add_argument("--all", action="store_true", help="show every count, not only what is wrong")
    arguments = parser.parse_args(argv)
    # The gate ends its checks with this signal: then the Worker and its home go too.
    signal.signal(signal.SIGTERM, lambda _number, _frame: sys.exit(128 + signal.SIGTERM))
    runs: list[Counted] = []
    wrong: dict[str, str] = {}
    for number in range(arguments.runs):
        began, load = time.monotonic(), _load()
        runs.append(dict(measure()))
        if missing := set(paths) - set(runs[-1]):
            raise RuntimeError(f"the {name} check did not count {', '.join(sorted(missing))}")
        print(f"{name}: {len(runs[-1])} paths counted in {time.monotonic() - began:.0f} s (run {number + 1}, load {load})",
              flush=True)
        if arguments.json:
            arguments.json.write_text(json.dumps(runs), encoding="utf-8")
        if not arguments.update_budgets:
            # Every run is held, so that --runs shows a count that is over only now and then.
            wrong.update(over_budget(budget_file.load()["work"], runs[-1]))
    if moved := spread(runs) if len(runs) > 1 else []:
        print("counts that moved between runs:\n  " + "\n  ".join(moved))
    if arguments.update_budgets:
        whole = budget_file.load()
        whole["work"] = updated(whole["work"], runs, arguments.reason)
        budget_file.BUDGETS.write_text(json.dumps(whole, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote these counts to {budget_file.BUDGETS.relative_to(ROOT)}")
    work = budget_file.load()["work"]
    if arguments.all:
        for path, metrics in largest(runs).items():
            print(f"{path}: " + ", ".join(f"{metric} {sum(now.values()):,}" for metric, now in metrics.items() if now))
    wrong.update(raised(work, section_at(arguments.base) if arguments.base else {}))
    for path, metrics in largest(runs).items():
        for metric, budget in work["budgets"].get(path, {}).items():
            count = sum(metrics.get(metric, {}).values())
            least = budget.get("least", budget["most"])
            if least - count > max(1, allowance(work, metric, least) - least):
                print(f"note: {path} {metric} is {count:,}, below the {least:,} it had at least; --update-budgets keeps the gain")
    for what, numbers in wrong.items():
        print(f"{what}\n    {numbers}")
    if wrong:
        sys.stdout.flush()
        print(f"\nThe {name} does more work than its budgets allow. Do less, or raise the budget in "
              f"{budget_file.BUDGETS.relative_to(ROOT)} (section work) with the reason:\n"
              f"  python -m scripts.testing.perf {name} --update-budgets --reason '<why it has to be more>'", file=sys.stderr)
        return 1
    print(f"{name}: every count is within its budget")
    return 0
