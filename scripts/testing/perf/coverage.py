"""Every route under apps/web/app/(shell) has an interaction scenario.

    python -m scripts.testing.perf coverage

A page added without a scenario fails here (and in affected_tests when a
file under apps/web/app/ changes), so the gates widen with the App.
"""
from __future__ import annotations

from pathlib import Path

from .scenarios import declared

ROOT = Path(__file__).resolve().parents[3]
SHELL = ROOT / "apps/web/app/(shell)"


def shell_routes(shell: Path = SHELL) -> list[str]:
    routes = []
    for page in sorted(shell.rglob("page.tsx")):
        parts = [part for part in page.relative_to(shell).parent.parts
                 if not (part.startswith("(") and part.endswith(")"))]
        routes.append("/" + "/".join(parts))
    return routes


def missing(shell: Path = SHELL) -> list[str]:
    covered = {route for scenario in declared() for route in scenario.routes}
    return [route for route in shell_routes(shell) if route not in covered]


def main() -> int:
    gaps = missing()
    if gaps:
        print("Shell routes without an interaction scenario (add one in scripts/testing/perf/scenarios.py):")
        for route in gaps:
            print(f"  {route}")
        return 1
    print(f"All {len(shell_routes())} shell routes have a scenario.")
    return 0
