"""``openprogram diagnostics`` — build a shareable, redacted support bundle.

:mod:`openprogram.operations.diagnostics.bundle` makes it; this module is the
terminal command that writes it and names what is in it.
"""
from __future__ import annotations

import sys
from pathlib import Path

from openprogram.operations.diagnostics.bundle import build_bundle, default_name
from openprogram.state.secrets.removal import PLACEHOLDER


def _cmd_diagnostics(output: str | None = None) -> int:
    target = Path(output) if output else Path.cwd() / default_name()
    try:
        names = build_bundle(target)
    except Exception as e:  # noqa: BLE001
        print(f"Failed to build diagnostics bundle: {type(e).__name__}: {e}",
              file=sys.stderr)
        return 1

    print(f"Wrote {target} ({target.stat().st_size / 1024:.1f} KB)\n")
    print("Contents:")
    for name in names:
        print(f"  {name}")
    print(
        f"\nCredential values were replaced with {PLACEHOLDER} and "
        "credential files were not collected."
        "\nReview the contents yourself before sharing this file."
    )
    return 0
