"""``openprogram diagnostics`` — build a shareable, redacted support bundle.

:mod:`openprogram.operations.diagnostics.bundle` makes it; this module is the
terminal command that writes it and names what is in it.
"""
from __future__ import annotations

import sys
from pathlib import Path

from openprogram.host._platform.language import tr
from openprogram.operations.diagnostics.bundle import build_bundle, default_name
from openprogram.state.secrets.removal import PLACEHOLDER


def _cmd_diagnostics(output: str | None = None) -> int:
    target = Path(output) if output else Path.cwd() / default_name()
    try:
        names = build_bundle(target)
    except Exception as e:  # noqa: BLE001
        print(tr(f"Failed to build diagnostics bundle: {type(e).__name__}: {e}", f"无法生成诊断包：{type(e).__name__}: {e}"),
              file=sys.stderr)
        return 1

    print(tr(f"Wrote {target} ({target.stat().st_size / 1024:.1f} KB)\n",
             f"已写入 {target}（{target.stat().st_size / 1024:.1f} KB）\n"))
    print(tr("Contents:", "内容："))
    for name in names:
        print(f"  {name}")
    print(tr(
        f"\nCredential values were replaced with {PLACEHOLDER} and "
        "credential files were not collected."
        "\nReview the contents yourself before sharing this file.",
        f"\n凭据的值已替换为 {PLACEHOLDER}，没有收集凭据文件。"
        "\n分享这个文件之前，请自行检查其中的内容。",
    ))
    return 0
