"""Owner recovery of a self-update stuck in maintenance, run in a local terminal.

``openprogram self-update status|repair`` and the saved recovery script
(``recover.sh repair``, through :mod:`..delivery.bootstrap`) both run this
flow. Repair shows the plan, requires the owner to type a confirmation phrase
in an interactive terminal, then resumes the update supervisor and waits for a
verified recovery. Nothing here starts a chat turn or an LLM.
"""
from __future__ import annotations

import json
import sys
import time

from openprogram.host._platform.language import tr


def run_owner_recovery(update_id: str, *, verb: str = "repair", as_json: bool = False) -> int:
    """Print the recovery status (``verb="status"``) or run owner repair; return an exit code."""
    from . import owner_repair as repair
    from ..delivery.launcher import launch_supervisor
    from ..verification.verification_channel import _digest
    try:
        if verb == "status":
            value = repair.status(update_id)
            print(json.dumps(value, ensure_ascii=False, indent=None if as_json else 2))
            return 0
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise ValueError(tr("owner repair requires an interactive local terminal; confirmation cannot be bypassed",
                                "所有者修复需要在本机的交互式终端中运行，不能跳过确认"))
        current = repair.status(update_id)
        if not current["maintenance"]:
            raise ValueError(tr("this update has no maintenance to recover", "这个更新没有需要恢复的维护状态"))
        pending = current["repair_id"] and not current["repair_cleanup_error"] and current["repair_deadline"] > time.time() and (
            current["repair_result"] is None or current["repair_result"]["status"] == "recovered")
        if not pending:
            plan = repair.preview_repair(update_id)
            digest = _digest(plan)
            print(json.dumps({key: plan[key] for key in ("update_id", "phase", "action", "target_revision")}, indent=2))
            print(tr(f"Plan SHA-256: {digest}\nThis may restore the App and restart the default worker. Authorization expires in 10 minutes.",
                     f"计划的 SHA-256：{digest}\n这可能会还原 App 并重启默认的 Worker。授权在 10 分钟后失效。"))
            phrase = f"repair {update_id} {digest[:12]}"
            if input(tr(f"Type '{phrase}' to confirm: ", f"输入“{phrase}”以确认：")) != phrase:
                raise ValueError(tr("owner repair was not confirmed", "没有确认所有者修复"))
            request = repair.approve_repair(update_id, digest)
            deadline = request["deadline"]
        else:
            deadline = current["repair_deadline"]
        launch_supervisor(update_id, resume=True)
        monotonic_deadline = time.monotonic() + max(0, deadline - time.time())
        while time.monotonic() < monotonic_deadline and time.time() < deadline:
            current = repair.status(update_id)
            if current["repair_cleanup_error"]:
                raise ValueError(tr("owner repair cleanup failed; inspect and confirm a new attempt", "所有者修复的清理失败；请检查后确认新的尝试"))
            result = current["repair_result"]
            if result is not None:
                if result["status"] == "failed":
                    raise ValueError(tr("owner repair failed: ", "所有者修复失败：") + result["error"])
                if not current["maintenance"]:
                    print(json.dumps(current, indent=2))
                    return 0
            time.sleep(0.2)
        raise ValueError(tr("owner repair timed out; maintenance remains until verified recovery",
                            "所有者修复超时；在确认恢复之前会保持维护状态"))
    except (Exception, KeyboardInterrupt) as exc:
        print(tr("Self-update recovery: ", "自更新恢复：") + (str(exc) or type(exc).__name__), file=sys.stderr)
        return 1
