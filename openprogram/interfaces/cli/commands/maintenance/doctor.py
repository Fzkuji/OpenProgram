"""``openprogram doctor`` — print the installation health checks.

The checks themselves are :mod:`openprogram.operations.diagnostics.checks`;
this command prints them as a plain-text table (or JSON) and exits non-zero
when any blocking check fails.
"""
from __future__ import annotations

import json

from openprogram.host._platform.language import read, tr
from openprogram.interfaces.cli import terminal
from openprogram.operations.diagnostics.checks import run_checks


def _cmd_doctor_credentials(as_json: bool = False) -> int:
    """Report that credential filesystem checks are disabled."""
    if as_json:
        print(json.dumps({"enabled": False, "findings": []}, indent=2))
    else:
        print(tr("Credential filesystem checks are disabled.", "凭据文件系统检查已禁用。"))
    return 0


def _cmd_doctor(as_json: bool = False) -> int:
    results = run_checks()
    if as_json:
        print(json.dumps(results, indent=2))
        return 0 if all(r["ok"] for r in results) else 1
    labels = [read(r, "label") for r in results]
    width = max(map(terminal.cells, labels)) + 2
    fail_count = 0
    for r, label in zip(results, labels):
        mark = (tr("INFO", "信息") if r.get("optional") and r.get("status") != "granted"
                else tr("OK  ", "正常") if r["ok"] else tr("FAIL", "失败"))
        print(f"  [{mark}] {terminal.fit(label, width)}{read(r, 'detail')}")
        if not r["ok"]:
            fail_count += 1
    print()
    if fail_count == 0:
        print(tr("All checks passed.", "所有检查均通过。"))
        return 0
    print(tr(f"{fail_count} check(s) failed.", f"{fail_count} 项检查未通过。"))
    return 1
