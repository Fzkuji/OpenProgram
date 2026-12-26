"""Publishing a provider request's measured context size."""
from __future__ import annotations


def record_turn_usage(session_id: str, branch_id: str, usage: dict, *, msg_id: str = "",
                      model: str | None = None, context_window: int | None = None,
                      ended: bool = False) -> None:
    """Take what a turn of any kind reports of its requests (``interface_link.context_used``).

    The count is the shown branch's: a turn of another one, also one the person
    switched away from while it runs, changes nothing here. The usage is kept
    until the turn's end is counted (``context_count``); that of a request is
    shown at once.
    """
    from openprogram.interfaces.server import server as _s

    conv = _s._sessions.get(session_id)
    if conv is None or (_s._selected_branch(session_id) or "") != branch_id:
        return
    conv["_turn_usage"] = (branch_id, msg_id, usage)
    if not ended:
        _record_context_usage(session_id, msg_id, conv, usage, model=model, context_window=context_window)


def _record_context_usage(session_id: str, msg_id: str, conv: dict,
                          usage: dict, *, turn_ended: bool = False,
                          model: str | None = None,
                          context_window: int | None = None) -> None:
    """Publish and persist a provider request's measured prompt size.

    ``model`` (``provider/model``) and ``context_window`` are what the turn
    resolved for that request; the window shown is that Model's, the same
    one compaction reads. They are kept on the conversation, so the turn's
    final report and later refreshes use the same model. ``turn_ended``
    marks the report of a finished turn; without it the turn is still
    running.
    """
    if model and conv is not None:
        conv["_turn_model_ref"] = model
        conv["_turn_context_window"] = int(context_window or 0) or None
    model = model or (conv or {}).get("_turn_model_ref")
    if model and not context_window and model == (conv or {}).get("_turn_model_ref"):
        context_window = (conv or {}).get("_turn_context_window")
    measured = int(usage.get("context_tokens") or 0) if usage else 0
    if usage and "context_tokens" not in usage:
        measured = (int(usage.get("input_tokens") or 0)
                    + int(usage.get("cache_read_tokens") or 0)
                    + int(usage.get("cache_write_tokens") or 0))
    if not measured:
        from openprogram.interfaces.server import server as _s
        _s.refresh_context_stats(session_id, msg_id)
        return
    from types import SimpleNamespace
    from openprogram.interfaces.server import server as _s

    measured_runtime = SimpleNamespace(
        model=model,
        context_window=context_window,
        running_turn=not turn_ended,
        last_usage={
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "cache_read": int(usage.get("cache_read_tokens") or 0),
            "cache_create": int(usage.get("cache_write_tokens") or 0),
            "context_tokens": measured,
            "request_input_estimate": int(usage.get("request_input_estimate") or 0),
        },
    )
    _s._broadcast_context_stats(session_id, msg_id, chat_runtime=measured_runtime)
    _s._save_session(session_id)


def record_ended_turn(session_id: str, conv: dict, msg_id: str, usage: dict) -> None:
    """Publish the last request of a turn that ended, with its reply on the branch."""
    _record_context_usage(session_id, msg_id, conv, usage, turn_ended=True)
