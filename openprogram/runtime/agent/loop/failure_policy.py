"""Bounded diagnostic state for repeated tool failures, not permission policy."""
from __future__ import annotations

import json
from typing import Any

from openprogram.runtime.execution.admission_input.runtime_contract import MAX_AGENT_REPEAT_FAILURES


def repeat_key(name: str, args: Any) -> str:
    # Only this built-in contract declares description to be presentation-only.
    if name == "bash" and isinstance(args, dict):
        args = {key: value for key, value in args.items() if key != "description"}
    try:
        blob = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except TypeError:
        blob = repr(args)
    return f"{name}\0{blob}"


def clear_after_wait(failures: dict[str, int], name: str, args: Any) -> None:
    """Count anew after a computer_use wait: an application that was busy is
    worth asking again, and its own error says to wait and then try again."""
    if name == "computer_use" and isinstance(args, dict) and args.get("action") == "wait":
        for key in [key for key in failures if key.startswith("computer_use\0")]:
            del failures[key]


def record_failure(failures: dict[str, int], key: str, count: int) -> None:
    """Keep checkpoint-compatible state; eviction never authorizes an action."""
    failures.pop(key, None)
    failures[key] = count
    while len(failures) > MAX_AGENT_REPEAT_FAILURES:
        del failures[next(iter(failures))]
