"""Run the offline Harness tasks with a shared evaluator and a chosen production checkout."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from . import MODEL, SCENARIOS
from .report import compare, summarize

ROOT = Path(__file__).resolve().parents[3]
WORKER = Path(__file__).resolve().with_name("worker.py")


def _revision(root):
    if not (root / ".git").exists():
        return {"commit": None, "dirty": None}
    try:
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True,
        ).strip()
        changes = subprocess.check_output(
            ["git", "--no-optional-locks", "status", "--porcelain", "--", "openprogram", "scripts/testing/harness_scenarios",
             "tests/component/providers/scripted_provider.py"], cwd=root, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return {"commit": None, "dirty": None}
    return {"commit": revision, "dirty": bool(changes)}


def worker_environment(home):
    env = {
        "PATH": os.defpath, "HOME": str(home), "USERPROFILE": str(home),
        "TMPDIR": str(home), "TEMP": str(home), "TMP": str(home),
        "OPENPROGRAM_DATA_DIR": str(home / "state"),
    }
    if os.name == "nt":
        env.update({name: os.environ[name] for name in ("SystemRoot", "SystemDrive")})
    return env


def worker_command(mode, checkout, task, index, disabled=None):
    """An isolated interpreter that writes no compiled files, and reads those the caller already has."""
    compiled = ["-X", f"pycache_prefix={sys.pycache_prefix}"] if sys.pycache_prefix else []
    return [sys.executable, "-I", "-B", *compiled, str(WORKER), mode, str(checkout), task, str(index), disabled or ""]


def _trial(root, task, index, disabled, timeout):
    with tempfile.TemporaryDirectory(prefix="op-task-") as tmp:
        home = Path(tmp).resolve()
        env = worker_environment(home)
        # Read the target's actual persisted state using the same scorer on
        # both sides. No model, user profile or prior trial state is inherited.
        for mode, checkout in (("run", root), ("score", ROOT)):
            try:
                result = subprocess.run(
                    worker_command(mode, checkout, task, index, disabled),
                    cwd=home, env=env, timeout=timeout,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired:
                return {"passed": False, "failures": ["timeout" if mode == "run" else "scoring_timeout"]}
            except OSError:
                return {"passed": False, "failures": ["launch_error"]}
            if result.returncode:
                return {"passed": False, "failures": [f"{mode}_error"]}
        try:
            return json.loads((home / "result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"passed": False, "failures": ["missing_result"]}


def evaluate(args):
    disabled = args.disable if args.disable in ("retrieval", "compaction") else None
    sides = {"candidate": (args.source_root, disabled)}
    if args.baseline_root or disabled:
        sides["baseline"] = (args.baseline_root or args.source_root, None)
    output = {
        "model": MODEL,
        "evaluator": _revision(ROOT),
        "timeout_s": args.timeout,
        "repeat": args.repeat,
        "requested_disable": args.disable,
        "policy_status": "not_applicable" if args.disable and not disabled else "tested" if disabled else None,
        "passed": True,
    }
    for side, (root, option) in sides.items():
        output[side] = {"runtime": _revision(root), "disabled": option, "categories": {}}
    for task in SCENARIOS:
        trials = {side: [] for side in sides}
        for index in range(args.repeat):
            # Alternate the two runs to avoid charging one side for every cold start.
            for side in (reversed(sides) if index % 2 == 0 else sides):
                root, option = sides[side]
                trials[side].append(_trial(root, task, index, option, args.timeout))
        for side, rows in trials.items():
            category = summarize(rows)
            output[side]["categories"][task] = category
            if category["successes"] != args.repeat:
                output["passed"] = False
    if "baseline" in sides:
        output["comparison"] = {
            name: compare(output["baseline"]["categories"][name],
                          output["candidate"]["categories"][name], disabled)
            for name in SCENARIOS
        }
        if disabled and not any(row["policy"] == "observed" for row in output["comparison"].values()):
            output["policy_status"] = "not_observed"
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=1, help="trials per task per checkout")
    parser.add_argument("--timeout", type=float, default=30, help="seconds per worker, including startup")
    parser.add_argument("--source-root", type=Path, default=ROOT, help="trusted runtime checkout")
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--baseline-root", type=Path, help="also run a second trusted checkout")
    comparison.add_argument("--disable", choices=("retrieval", "compaction", "cache", "routing"),
                            help="compare a policy against defaults (no cache or routing on this provider)")
    args = parser.parse_args()
    if args.repeat < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("repeat and timeout must be positive and finite")
    for field in ("source_root", "baseline_root"):
        root = getattr(args, field)
        if root is not None:
            root = root.resolve()
            if not (root / "openprogram" / "__init__.py").is_file():
                parser.error(f"{field} must contain an OpenProgram checkout")
            setattr(args, field, root)
    report = evaluate(args)
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
