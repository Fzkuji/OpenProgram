"""``openprogram providers doctor`` — print the credential health report."""
from __future__ import annotations
import json

from openprogram.host._platform.language import read, tr
from openprogram.interfaces.cli.terminal import fit
from openprogram.models.auth.doctor import run_doctor


def _cmd_doctor(as_json: bool) -> int:
    """Run the full credential health report.

    Thin wrapper over :func:`openprogram.models.auth.doctor.run_doctor`,
    which the REST route also calls.
    """
    report = run_doctor()
    findings = report["findings"]

    if as_json:
        print(json.dumps(report, indent=2))
    else:
        _print_doctor_report(report["pools_checked"], findings)

    has_error = any(f["level"] == "ERROR" for f in findings)
    return 1 if has_error else 0



def _print_doctor_report(providers_count: int, findings) -> None:
    print(tr(f"Checked {providers_count} provider(s).\n", f"已检查 {providers_count} 个服务商。\n"))
    if not findings:
        print(tr("✓ All checks passed.", "✓ 所有检查均通过。"))
        return
    order = {"ERROR": 0, "WARN": 1, "INFO": 2}
    findings_sorted = sorted(findings, key=lambda f: (order.get(f["level"], 3), f["code"]))
    tag = {"ERROR": tr("✗ ERROR", "✗ 错误"), "WARN": tr("⚠ WARN ", "⚠ 警告"), "INFO": tr("· INFO ", "· 信息")}
    counts = {"ERROR": 0, "WARN": 0, "INFO": 0}
    for f in findings_sorted:
        counts[f["level"]] = counts.get(f["level"], 0) + 1
        print(f"{fit(tag.get(f['level'], f['level']), 8)}  [{f['code']}] {read(f, 'message')}")
    print()
    print(tr(f"Summary: {counts.get('ERROR', 0)} error(s), "
             f"{counts.get('WARN', 0)} warning(s), "
             f"{counts.get('INFO', 0)} info.",
             f"合计：{counts.get('ERROR', 0)} 个错误，{counts.get('WARN', 0)} 个警告，{counts.get('INFO', 0)} 条信息。"))

