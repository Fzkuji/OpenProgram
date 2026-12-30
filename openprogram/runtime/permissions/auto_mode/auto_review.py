"""Prepare one exact Auto operation before publishing dispatch or approval."""
from __future__ import annotations

from dataclasses import dataclass
from openprogram.runtime.permissions.policy import permission_decision
from openprogram.runtime.permissions.auto_mode.classifier import ReviewResult
from openprogram.runtime.permissions.auto_mode.auto_history import AutoHistory
from openprogram.runtime.permissions.approvals.file_state import capture, validate


@dataclass(frozen=True)
class PreparedReview:
    call_id: str
    args: dict
    verdict: ReviewResult
    record: dict | None
    history: AutoHistory | None
    files: dict
    working_dir: str

    def matches(self, call_id, args):
        return self.call_id == str(call_id) and self.args == args



async def prepare_review(agent_tool, req, call_id, args, *, operation_id=None):
    name = agent_tool.name
    import copy
    import os
    from openprogram.runtime.permissions import tool_profiles
    from openprogram.state.worktree.context import current_worktree_path
    from openprogram.runtime.permissions.auto_mode.classifier import (
        auto_classify_tool,
        load_auto_mode_custom_rules,
        ReviewResult,
    )
    from openprogram.runtime.permissions.auto_mode.auto_history import for_operation
    working_dir = current_worktree_path() or os.getcwd()
    reviewed_args = copy.deepcopy(args)
    unwrapped = tool_profiles.unwrap_proxy(name, reviewed_args)
    if unwrapped is not None:
        eff_tool, eff_name, eff_args = unwrapped[0], unwrapped[1], unwrapped[2]
    else:
        eff_tool, eff_name, eff_args = agent_tool, name, reviewed_args
    decision = permission_decision(agent_tool, req, reviewed_args).outcome
    if req.permission_mode != "auto" or decision not in {"auto", "allow"}:
        return None
    custom_rules = load_auto_mode_custom_rules()
    history = None
    record = None
    files = {}
    reviewed_screen = False
    try:
        files = capture(eff_name, eff_args)
        history = for_operation(
            req, name, call_id, reviewed_args, operation_id, files=files, custom_rules=custom_rules,
        )
        record = history.get() if history else None
        if record is not None:
            verdict = ReviewResult(record["blocked"], record["reason"], record["code"])
        elif decision == "allow":
            verdict = ReviewResult(False, "allowed by policy", "AUTO_CLASSIFIER_ALLOW")
        else:
            import inspect as _inspect

            classify_kwargs: dict = {
                "context": {
                    "working_directory": working_dir,
                    "user_request": getattr(req, "user_text", ""),
                    "permission_mode": req.permission_mode,
                    "additional_working_directories": getattr(req, "additional_working_dirs", []),
                    "authority_tier": getattr(req, "authority_tier", None),
                    "file_preconditions": files,
                },
                "session_id": getattr(req, "session_id", None),
                "agent_tool": eff_tool,
            }
            if "custom_rules" in _inspect.signature(auto_classify_tool).parameters:
                classify_kwargs["custom_rules"] = custom_rules
            verdict = await auto_classify_tool(eff_name, copy.deepcopy(eff_args), **classify_kwargs)
            blocked, reason = verdict
            verdict = ReviewResult(blocked, reason, getattr(verdict, "code",
                "AUTO_CLASSIFIER_DENY" if blocked else "AUTO_CLASSIFIER_ALLOW"))
            reviewed_screen = verdict.code == "AUTO_CLASSIFIER_ALLOW"
        from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request, policy_changed
        current = current_permission_request(req)
        if (
            working_dir != (current_worktree_path() or os.getcwd())
            or policy_changed(req, current, name, reviewed_args)
            or custom_rules != load_auto_mode_custom_rules()
        ):
            verdict = ReviewResult(True, "permission changed during review", "PERMISSION_REVIEW_STALE")
        try:
            validate(files)
        except (OSError, ValueError):
            verdict = ReviewResult(True, "file changed during review", "PERMISSION_REVIEW_STALE")
        if record is None and history and verdict.code in {
            "AUTO_CLASSIFIER_ALLOW", "AUTO_CLASSIFIER_ASK", "AUTO_CLASSIFIER_DENY",
        }:
            record = history.record(blocked=verdict.blocked, reason=verdict.reason, code=verdict.code)
            verdict = ReviewResult(record["blocked"], record["reason"], record["code"])
        if reviewed_screen and not verdict.blocked:
            from openprogram.runtime.permissions.policy import keeps_screen_review
            if keeps_screen_review(eff_name):
                from openprogram.runtime.permissions.auto_mode import app_grants
                app_grants.grant(req, eff_name, eff_args)
    except Exception:
        verdict = ReviewResult(True, "automatic permission history is unavailable", "AUTO_HISTORY_UNAVAILABLE")
    return PreparedReview(str(call_id), reviewed_args, verdict, record, history, files, working_dir)

