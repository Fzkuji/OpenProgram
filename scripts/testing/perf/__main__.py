"""The interaction-scenario gate and the bundle budget, in one command.

    python -m scripts.testing.perf                 build the profiling export, run every scenario, compare
    python -m scripts.testing.perf --no-build      reuse apps/web/out-profiling
    python -m scripts.testing.perf --runs 3        run three times; report counts that moved
    python -m scripts.testing.perf --update-budgets  write today's counts as the budgets
    python -m scripts.testing.perf coverage        only: every shell route has a scenario
    python -m scripts.testing.perf worker          only: the counted work of the Worker's paths (work_check.py)
    python -m scripts.testing.perf page            only: the counted work of the page's paths, no build needed
    python -m scripts.testing.perf first-screen    only: what each page loads up to its first screen (first_screen.py)

The bundle and first-screen budgets check the production export in apps/web/out (it must be
built first, as the development deploy does). Design and budgets:
docs/reference/design/ui/performance-architecture.html.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import budgets as budget_file
from . import coverage, first_screen
from .scenarios import FLOWS, declared

ROOT = Path(__file__).resolve().parents[3]
WEB = ROOT / "apps/web"
PROFILING_OUT = WEB / "out-profiling"
#: The locked Next.js, run by node: on Windows npx is a .cmd file, which subprocess does not find.
NEXT = "../../node_modules/next/dist/bin/next"
HISTORY = WEB / ".next/cache/perf-history.jsonl"


def build_profiling(web: Path) -> None:
    started = time.monotonic()
    env = dict(os.environ, OPENPROGRAM_WEB_PROFILING="1", NEXT_IGNORE_INCORRECT_LOCKFILE="1",
               NEXT_TELEMETRY_DISABLED="1")
    # Its own cache in place first, as `npm run build` does for the production build.
    for command in (["node", "scripts/runtime/bundler-cache.mjs"], ["node", NEXT, "build", "--turbopack"]):
        result = subprocess.run(command, cwd=web, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
        if result.returncode != 0:
            sys.stdout.write(result.stdout[-4000:])
            raise SystemExit("the profiling build failed")
    print(f"profiling build: {time.monotonic() - started:.0f} s")


def bundle_budget(web: Path) -> tuple[bool, str]:
    result = subprocess.run(["node", "--no-warnings", "scripts/runtime/check-static-resource-budget.mjs"],
                            cwd=web, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines = result.stdout.strip().splitlines()
    if result.returncode == 0:
        return True, lines[-1] if lines else ""
    message = next((line for line in lines if "AssertionError" in line or "exceeds" in line or "missing" in line),
                   lines[-1] if lines else "failed")
    return False, message.strip()


def run_jobs(out: Path, scales: list[str], flows: list[str], jobs: int,
             details: dict | None = None) -> tuple[dict, list[str]]:
    """{scale: {scenario: metrics}} and problems (page errors, unanswered requests).
    ``details`` collects {"<scenario> [<scale>]": [what each run's step requested and wrote]}."""
    results: dict[str, dict] = {scale: {} for scale in scales}
    problems: list[str] = []

    def one(item: tuple[str, str]) -> tuple[str, str, dict]:
        flow, scale = item
        command = [sys.executable, "-m", "scripts.testing.perf", "_flow", flow, scale, str(out)]
        result = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode != 0:
            tail = (result.stderr or result.stdout).strip().splitlines()[-6:]
            return flow, scale, {"error": "\n".join(tail)}
        return flow, scale, json.loads(result.stdout.strip().splitlines()[-1])

    work = [(flow, scale) for flow in flows for scale in scales]
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for flow, scale, data in pool.map(one, work):
            if "error" in data:
                problems.append(f"flow {flow} [{scale}] did not finish:\n{data['error']}")
                continue
            results[scale].update(data["results"])
            if details is not None:
                for name, seen in data.get("details", {}).items():
                    details.setdefault(f"{name} [{scale}]", []).append(seen)
            for error in data["page_errors"]:
                problems.append(f"flow {flow} [{scale}] page error: {error}")
    return results, problems


def trend(results: dict, history: Path) -> list[str]:
    """Wall times against the median of the last runs recorded on this machine."""
    past: list[dict] = []
    if history.is_file():
        for line in history.read_text(encoding="utf-8").splitlines()[-10:]:
            try:
                past.append(json.loads(line))
            except ValueError:
                continue
    lines = []
    for scale, scenarios in results.items():
        for scenario, metrics in sorted(scenarios.items()):
            earlier = [run["wall_ms"][scale][scenario] for run in past
                       if scenario in run.get("wall_ms", {}).get(scale, {})]
            now = metrics.get("wall_ms")
            if earlier and now is not None:
                median = statistics.median(earlier)
                if now > median * 1.5 and now - median > 100:
                    lines.append(f"{scenario} [{scale}] {now} ms, median of the last {len(earlier)} runs {median:.0f} ms")
    history.parent.mkdir(parents=True, exist_ok=True)
    with history.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": time.time(), "wall_ms": {
            scale: {name: m.get("wall_ms") for name, m in scenarios.items()} for scale, scenarios in results.items()}}) + "\n")
    return lines


def explain(failures: list[str], details: dict[str, list]) -> None:
    """For a step over its request, socket or storage budget: what it requested and wrote.
    A count that fails only now and then is otherwise gone with the run."""
    from collections import Counter
    shown = set()
    for line in failures:
        step = next((key for key in details if line.startswith(key + " ")), None)
        metric = line[len(step) + 1:].split(" ", 1)[0] if step else ""
        kind = {"api": "api", "ws": "ws", "storage_bytes": "storage", "storage_writes": "storage"}.get(metric)
        if not kind or (step, kind) in shown:
            continue
        shown.add((step, kind))
        for index, seen in enumerate(details[step]):
            counted = Counter(seen.get(kind, []))
            listed = ", ".join(f"{name} x{n}" if n > 1 else name for name, n in counted.most_common())
            print(f"    {step} {kind}, run {index + 1} ({sum(counted.values())}): {listed or 'none'}")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["coverage"]:
        return coverage.main()
    if argv[:1] in (["worker"], ["page"]):
        from . import page_work, work_check, work_paths
        paths = work_paths if argv[0] == "worker" else page_work
        return work_check.main(argv[0], paths.PATHS, paths.measure, argv[1:])
    if argv[:1] == ["first-screen"]:
        ok, message = first_screen.check(WEB / "out")
        print(("first screen: " if ok else "first screen FAILED: ") + message)
        return 0 if ok else 1
    if argv[:1] == ["_flow"]:
        from .scenarios import run_flow
        flow, scale, out = argv[1], argv[2], Path(argv[3])
        print(json.dumps(run_flow(flow, scale, out)))
        return 0

    parser = argparse.ArgumentParser(prog="python -m scripts.testing.perf")
    parser.add_argument("--no-build", action="store_true", help="reuse the profiling export in apps/web/out-profiling")
    parser.add_argument("--no-bundle", action="store_true", help="skip the bundle budget")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=max(1, min(4, (os.cpu_count() or 2) // 2)))
    parser.add_argument("--scales", default="N,10N")
    parser.add_argument("--flows", default=",".join(FLOWS))
    parser.add_argument("--update-budgets", action="store_true")
    parser.add_argument("--json", type=Path, help="write the results here")
    args = parser.parse_args(argv)
    started = time.monotonic()

    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        print("the scenario gate needs Playwright in this Python: "
              f"{sys.executable} -m pip install playwright && {sys.executable} -m playwright install chromium")
        return 1
    failed = False
    if coverage.main() != 0:
        failed = True
    if not args.no_bundle:
        ok, message = bundle_budget(WEB)
        print(("bundle budget: " if ok else "bundle budget FAILED: ") + message)
        failed |= not ok
        ok, message = first_screen.check(WEB / "out")
        print(("first screen: " if ok else "first screen FAILED: ") + message)
        failed |= not ok
    if not args.no_build:
        build_profiling(WEB)
    scales = args.scales.split(",")
    flows = args.flows.split(",")
    runs, problems = [], []
    details: dict[str, list] = {}
    for index in range(args.runs):
        results, issues = run_jobs(PROFILING_OUT, scales, flows, args.jobs, details)
        runs.append(results)
        problems += issues
        print(f"run {index + 1}: {sum(len(s) for s in results.values())} scenario results, "
              f"{time.monotonic() - started:.0f} s so far")
    merged = budget_file.merge_runs(runs)
    if args.json:
        args.json.write_text(json.dumps({"runs": runs}, indent=1), encoding="utf-8")
    for line in problems:
        print(line)
    failed |= bool(problems)
    moved = budget_file.spread(runs)
    if moved:
        print("counts that moved between runs:")
        for line in moved:
            print(f"  {line}")
    budgets = budget_file.load()
    if args.update_budgets:
        budget_file.BUDGETS.write_text(json.dumps(budget_file.updated(budgets, merged), indent=1) + "\n", encoding="utf-8")
        print(f"wrote today's counts to {budget_file.BUDGETS.relative_to(ROOT)}")
        budgets = budget_file.load()
    every = {scenario.name for scenario in declared()}
    expected = {scenario.name for scenario in declared() if scenario.flow in flows}
    held = dict(budgets, scenarios={name: value for name, value in budgets["scenarios"].items()
                                    if name in expected or name not in every})
    # Every run is held, not only the last, so --runs shows a flaky count.
    report = budget_file.Report()
    for run in ([merged] if args.update_budgets else runs):
        checked = budget_file.compare(held, run)
        report.failures += [line for line in checked.failures if line not in report.failures]
        report.notes += [line for line in checked.notes if line not in report.notes]
    for scale in scales:
        for name in sorted(expected - set(runs[-1].get(scale, {}))):
            report.failures.append(f"{name} [{scale}]: no result")
    for line in trend(runs[-1], HISTORY):
        print(f"slower than usual: {line}")
    if report.failures:
        print(f"\n{len(report.failures)} scenario budget failures:")
        for line in report.failures:
            print(f"  {line}")
        explain(report.failures, details)
        failed = True
    print(f"\nscenario gate {'FAILED' if failed else 'passed'} in {time.monotonic() - started:.0f} s "
          f"({len(expected)} scenarios x {len(scales)} scales)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
