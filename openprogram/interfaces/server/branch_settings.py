"""Branch identity carried by local settings requests."""
from __future__ import annotations

import contextlib


def branch_guard(body: dict) -> dict:
    """Omitted identity keeps legacy clients compatible; null is an exact guard."""
    return {"expected_branch_id": body["expected_branch_id"]} if "expected_branch_id" in body else {}


def branch_target(body: dict) -> dict:
    """Where a settings write goes: the named ``branch_id`` (the branch the
    pane shows), whatever is selected; else the selected branch, guarded by
    an old client's ``expected_branch_id``."""
    branch_id = body.get("branch_id")
    if isinstance(branch_id, str) and branch_id:
        return {"branch_id": branch_id}
    return {"branch_id": None, **branch_guard(body)}


def _active_epoch_lacks_effort_baseline(
    db,
    session_id: str,
    branch_id: str | None,
    row: dict,
) -> bool:
    """Whether the target branch's active uncompacted epoch cannot use a
    mid-conversation effort delta on the next turn (either because an earlier
    completed turn lacked ``turn_effort``, or because the latest completed turn
    ran with thinking ``off``).

    Mirrors ``anthropic._resolve_mid_conversation_effort`` using only the
    lightweight branch outline (no log reads). Empty sessions and newly
    compacted epochs return ``False``.
    """
    in_effect_fn = getattr(db, "history_in_effect", None)
    outline_fn = getattr(db, "get_branch_outline", None)
    if not callable(in_effect_fn) and not callable(outline_fn):
        return False
    head_id = None
    if branch_id:
        ref = (row.get("branch_refs") or {}).get(branch_id)
        if isinstance(ref, dict):
            head_id = ref.get("head_id")
    if not head_id:
        head_id = row.get("head_id")
    if not head_id:
        return False
    if callable(in_effect_fn):
        nodes = in_effect_fn(session_id, head_id=head_id) or []
    else:
        nodes = outline_fn(session_id, head_msg_id=head_id) or []
    start = 0
    for idx, entry in enumerate(nodes):
        if not isinstance(entry, dict):
            continue
        if (
            entry.get("token_model") == "context/summary"
            or entry.get("name") == "context/summary"
            or "covers_ids" in entry
        ):
            start = idx + 1
    baseline_seen = False
    seen_assistant = False
    turn_has_user = False
    turn_has_effort = False
    for entry in nodes[start:]:
        if not isinstance(entry, dict):
            continue
        if entry.get("display") == "root" or entry.get("id") == "ROOT":
            continue
        role = entry.get("role")
        if role == "assistant":
            if not baseline_seen and turn_has_user and not turn_has_effort:
                return True
            seen_assistant = True
            turn_has_user = False
            turn_has_effort = False
            continue
        if role != "user":
            continue
        if entry.get("function") == "attach" or entry.get("synthetic_note"):
            continue
        turn_has_user = True
        raw_effort = entry.get("turn_effort")
        if isinstance(raw_effort, str) and raw_effort.strip():
            norm = raw_effort.strip().lower()
            if norm in ("off", "none"):
                baseline_seen = False
                turn_has_effort = True
            else:
                baseline_seen = True
                turn_has_effort = True
    return seen_assistant and not baseline_seen


def _expects_effort_prefix_break(
    db,
    session_id: str,
    branch_id: str | None,
    before_cfg: dict,
    row: dict,
    new_effort: object,
) -> bool:
    """Whether switching ``thinking_effort`` will mutate top-level request
    settings and break the cached prefix.

    First-party Anthropic adaptive-thinking models deliver active-to-active
    effort switches via mid-conversation ``role: "system"`` turns without
    mutating top-level ``output_config.effort`` (the adapter announces
    ``effort_switch`` itself if the endpoint rejects the beta with HTTP 400).
    """
    before_effort = before_cfg.get("thinking_effort")
    if before_effort == new_effort:
        return False
    new_norm = str(new_effort or "").strip().lower()
    before_norm = str(before_effort or "").strip().lower()
    if not new_norm or new_norm in ("off", "none") or before_norm in ("off", "none"):
        return True
    try:
        from openprogram.models.providers.catalog.models import get_model
        from openprogram.state.store.session.branch_config import config_for_branch

        effective = (
            {**row, **config_for_branch(row, branch_id)}
            if branch_id and branch_id != row.get("active_branch_id")
            else row
        )
        provider = effective.get("provider_override")
        model_id = effective.get("model_override")
        if not provider or not model_id:
            settings = resolved_settings(session_id, branch_id)
            vals = settings.get("values") or {}
            provider = provider or vals.get("provider")
            model_id = model_id or vals.get("model")
        if not isinstance(provider, str) or not isinstance(model_id, str):
            return True
        if provider != "anthropic":
            return True
        model = get_model(provider, model_id)
        if model is None:
            return True
        from openprogram.models.providers.adapters.anthropic.anthropic import (
            supports_mid_conversation_effort,
        )
        if not supports_mid_conversation_effort(model):
            return True
        return _active_epoch_lacks_effort_baseline(db, session_id, branch_id, row)
    except Exception:
        return True


def write_branch_settings(session_id: str, body: dict, values: dict) -> tuple[dict, bool]:
    """Write settings onto the request's branch; ``(row, selected)``.

    ``row`` is the session with that branch's settings on top; ``selected``
    says whether the selected branch was written (its live mirror follows).
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import config_for_branch
    db = default_db()
    target = branch_target(body)
    branch_id = target.pop("branch_id")
    before_row = db.get_session(session_id) or {}
    before_cfg = (
        {**before_row, **config_for_branch(before_row, branch_id)}
        if branch_id else before_row
    )
    db.update_branch_config(session_id, branch_id, values, **target)
    row = db.get_session(session_id) or {}
    if "thinking_effort" in values and _expects_effort_prefix_break(
        db, session_id, branch_id, before_cfg, row, values["thinking_effort"],
    ):
        # The branch's next request changes its effort on purpose.
        from openprogram.models.usage.prefix_fingerprint import expect_break
        expect_break(session_id, "effort_switch")
    selected = not branch_id or branch_id == row.get("active_branch_id")
    if selected:
        row = refresh_mirror(session_id)
        return {**row, "branch_id": row.get("active_branch_id")}, True
    return {**row, **config_for_branch(row, branch_id), "branch_id": branch_id}, False


def current_branch(session_id: str | None):
    from openprogram.runtime.context.session_database import default_db
    return (default_db().get_session(session_id) or {}).get("active_branch_id") if session_id else None


def check_branch(session_id: str | None, body: dict) -> None:
    from openprogram.state.store.session.branch_config import BranchConfigConflict
    if session_id and "expected_branch_id" in body and current_branch(session_id) != body["expected_branch_id"]:
        raise BranchConfigConflict("The selected branch changed; reload its settings and try again.")




def prepare_initial_guard(session_id: str | None, body: dict) -> str | None:
    """Remember only the identity this accepted, uncreated draft can initialize."""
    check_branch(session_id, body)
    if not session_id or "expected_branch_id" not in body or body["expected_branch_id"] is not None:
        return None
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import branch_identity
    db = default_db()
    row = db.get_session(session_id) or {}
    if not db.is_created(session_id) and row.get("active_branch_id") is None:
        return branch_identity(session_id, row.get("head_id"))
    return None


def materialized_guard(session_id: str, body: dict, initial_branch_id: str | None) -> dict:
    """Advance null only to the exact server-accepted draft identity, never a new selection."""
    if initial_branch_id and body.get("expected_branch_id") is None and current_branch(session_id) == initial_branch_id:
        return {**body, "expected_branch_id": initial_branch_id}
    return body

def refresh_mirror(session_id: str) -> dict:
    """Read current durable settings while owning the mirror update lock.

    Checkout uses the same mirror lock after its durable CAS. Whichever
    operation committed last therefore also supplies the displayed settings.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import BRANCH_CONFIG_FIELDS
    from openprogram.interfaces.server import server as server
    with server._sessions_lock:
        row = default_db().get_session(session_id) or {}
        conv = server._sessions.get(session_id)
        if conv is not None:
            conv.update({key: row.get(key) for key in BRANCH_CONFIG_FIELDS})
            conv["active_branch_id"] = row.get("active_branch_id")
            conv["provider_name"] = row.get("provider_override")
        return row


def commit_model(session_id: str, body: dict, provider: str, model: str, conv: dict,
                 *, runtime=None, replace_runtime: bool = False) -> dict:
    """Persist before changing the live mirror; stale requests have no effects.

    Returns the written branch's settings over the session row, with its
    ``branch_id``: a named branch that is not selected reports its own model,
    and ``branch_id != active_branch_id`` tells the caller not to announce
    it as the selected branch's.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import branch_identity, BRANCH_CONFIG_FIELDS, config_for_branch
    from openprogram.models.providers.catalog.last_used import record_last_used_model
    from openprogram.interfaces.server import server as server
    db = default_db()
    before = db.get_session(session_id) or {}
    accepted_id = before.get("active_branch_id") or branch_identity(session_id, before.get("head_id"))
    target = branch_target(body)
    named = target.pop("branch_id")
    from openprogram.runtime.harnesses import HARNESS_IDS
    values: dict[str, object] = {"provider_override": provider, "model_override": model}
    # Optional atomic thinking effort pick alongside the model (e.g. from a model submenu).
    raw_effort = body.get("thinking_effort")
    if isinstance(raw_effort, str) and raw_effort.strip():
        values["thinking_effort"] = raw_effort.strip()
    # The engine follows the model: a harness's model runs in that harness,
    # any other model in OpenProgram's own loop.
    values.update({"harness": HARNESS_IDS[provider]} if provider in HARNESS_IDS
                  else {"harness": None, "harness_agent": None, "harness_return": None})
    try:
        db.update_branch_config(session_id, named, values, **target)
    except Exception:
        if replace_runtime and runtime is not None and hasattr(runtime, "close"):
            runtime.close()
        raise
    old = None
    with server._sessions_lock:
        row = db.get_session(session_id) or {}
        # Another branch's model is its own; the live runtime is the selected one's.
        current = row.get("active_branch_id") == accepted_id and (not named or named == accepted_id)
        conv.update({key: row.get(key) for key in BRANCH_CONFIG_FIELDS})
        conv.update(active_branch_id=row.get("active_branch_id"), provider_name=row.get("provider_override"))
        if current:
            old = conv.get("runtime")
            if replace_runtime:
                conv["runtime"] = runtime
            elif old is not None:
                old.model = model
    disposable = old if current and replace_runtime else runtime if not current and replace_runtime else None
    if disposable is not None and disposable is not (runtime if current else old) and hasattr(disposable, "close"):
        with contextlib.suppress(Exception):
            disposable.close()
    if provider not in HARNESS_IDS:
        # Background work (titles, memory) runs on the last used model; an
        # outside agent's model is not one OpenProgram can call itself.
        record_last_used_model(provider, model)
    if named and named != row.get("active_branch_id"):
        return {**row, **config_for_branch(row, named), "branch_id": named}
    return {**row, "branch_id": row.get("active_branch_id")}


def resolved_settings(session_id: str, branch_id: str | None, *, strict: bool = False) -> dict:
    """``values``, ``sources`` and ``inherited`` of one branch, as JSON: what
    the composer shows a setting resolves to and where from, and what
    "Agent default" (or a switch turned back) puts it back to."""
    from openprogram.runtime.conversation.session_settings.session_config import resolve_branch_settings
    from openprogram.state.store.session.branch_config import BranchConfigConflict
    try:
        settings = resolve_branch_settings(session_id, branch_id or None)
    except BranchConfigConflict:
        if strict:
            raise
        return {}
    plain = lambda mapping: {key: (vars(value) if hasattr(value, "__dict__") else value)  # noqa: E731
                             for key, value in mapping.items()}
    return {"branch_id": settings.branch_id, "values": plain(settings.values),
            "sources": dict(settings.sources), "inherited": plain(settings.inherited)}
