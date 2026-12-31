"""Local runner for real provider / real app live functional tests.

These tests require local provider credentials (staged read-only from the
developer profile into a temporary directory) and never run in remote CI or
release packaging pipelines.

Usage:
    .venv/bin/python -m scripts.testing.live_tests --list-providers
    .venv/bin/python -m scripts.testing.live_tests
    .venv/bin/python -m scripts.testing.live_tests --suite compaction -s
    .venv/bin/python -m scripts.testing.live_tests --suite cache --model deepseek/deepseek-flash -s
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]

SUITES: dict[str, list[str]] = {
    "core": [
        "tests/live/context",
        "tests/live/agent",
        "tests/live/memory",
        "tests/live/server",
    ],
    "context": ["tests/live/context"],
    "compaction": ["tests/live/context/test_live_compaction.py"],
    "cache": ["tests/live/context/test_live_prompt_cache.py"],
    "agent": ["tests/live/agent"],
    "workspace": ["tests/live/agent/test_live_workspace_tools.py"],
    "memory": ["tests/live/memory"],
    "server": ["tests/live/server"],
    "providers": ["tests/live/providers"],
    "always_on": ["tests/live/always_on"],
    "app": ["tests/live/app"],
    "all": ["tests/live"],
}


def _python_executable() -> str:
    venv = ROOT / ".venv" / "bin" / "python"
    return str(venv) if venv.is_file() else sys.executable


def _print_providers(profile: str) -> int:
    import tempfile
    from _pytest.monkeypatch import MonkeyPatch
    from tests.support.live_harness import resolve_live_model, list_ready_live_providers, stage_live_state

    mp = MonkeyPatch()
    with tempfile.TemporaryDirectory(prefix="openprogram-live-probe-") as tmp:
        env = stage_live_state(Path(tmp), mp, profile=profile)
        try:
            print(f"Staged profile: {env.source_profile_dir or '<none>'}", flush=True)
            rows = list_ready_live_providers()
            if not rows:
                print("Ready providers: none", flush=True)
                return 1
            print("Ready providers:", flush=True)
            for row in rows:
                models = ", ".join(row["sample_models"]) or "(custom/dynamic)"
                print(
                    f"  - {row['provider']} (cache_mode={row['cache_mode']}): {models}",
                    flush=True,
                )
            for label, req_cache in (("default", False), ("cache", True)):
                try:
                    m = resolve_live_model(require_cache=req_cache)
                    print(f"Resolved {label} model: {m.provider}/{m.id} (api={m.api})", flush=True)
                except LookupError as exc:
                    print(f"Resolved {label} model: unavailable ({exc})", flush=True)
            return 0
        finally:
            env.close()
            mp.undo()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.testing.live_tests",
        description="Run isolated real-provider live functional tests locally.",
    )
    parser.add_argument(
        "--suite",
        choices=sorted(SUITES),
        default="core",
        help="Live test suite to execute (default: core).",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Explicit provider/model override (sets OPENPROGRAM_LIVE_MODEL).",
    )
    parser.add_argument(
        "--profile",
        default=os.environ.get("OPENPROGRAM_LIVE_PROFILE", "default"),
        help="Local profile to stage read-only credentials from (default: the usual one).",
    )
    parser.add_argument(
        "--list-providers",
        action="store_true",
        help="List ready local providers and resolved models without printing secrets.",
    )
    args, pytest_args = parser.parse_known_args(argv)

    if args.list_providers:
        return _print_providers(args.profile)

    env = os.environ.copy()
    env["OPENPROGRAM_TEST_LIVE"] = "1"
    env["OPENPROGRAM_LIVE_PROFILE"] = args.profile
    if args.model:
        env["OPENPROGRAM_LIVE_MODEL"] = args.model

    targets = SUITES[args.suite]
    with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as tmp_xml:
        junit_path = Path(tmp_xml.name)
    try:
        cmd = [
            _python_executable(),
            "-m",
            "pytest",
            "-v",
            "-rs",
            "-m",
            "live",
            f"--junitxml={junit_path}",
            *pytest_args,
            *targets,
        ]
        print(f"$ {' '.join(cmd)}", flush=True)
        proc = subprocess.run(cmd, cwd=ROOT, env=env, check=False)
        if proc.returncode == 5:
            print("No live tests matched or ran.", file=sys.stderr)
            return 1
        if proc.returncode != 0:
            return proc.returncode
        if junit_path.is_file() and junit_path.stat().st_size > 0:
            root_el = ET.fromstring(junit_path.read_text(encoding="utf-8"))
            suites = root_el.findall("testsuite") if root_el.tag == "testsuites" else [root_el]
            total = sum(int(s.attrib.get("tests", 0)) for s in suites)
            skipped = sum(int(s.attrib.get("skipped", 0)) for s in suites)
            failed = sum(int(s.attrib.get("failures", 0)) + int(s.attrib.get("errors", 0)) for s in suites)
            passed = total - skipped - failed
            print(
                f"Live suite summary: total={total} passed={passed} skipped={skipped} failed={failed}",
                flush=True,
            )
            if passed <= 0:
                print(
                    f"Live suite produced 0 passing tests (total={total}, skipped={skipped}).",
                    file=sys.stderr,
                )
                return 1
        return 0
    finally:
        junit_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
