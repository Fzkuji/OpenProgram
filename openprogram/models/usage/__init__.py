"""Usage metering — records every LLM call's tokens / model / cost.

Public API:

  usage_scope(call_kind=...)      label the source of LLM calls in a block
  record_message(model, message)  record one finished call (called at the
                                  stream.py chokepoint; rarely called directly)
  default_ledger.query(...)       aggregate recorded usage for panels/CLI
  register_usage_hook(fn)         subscribe to events (budget/alerting)
  prefix_fingerprint.expect_break announce a prompt-cache break made on purpose

See docs/reference/design/providers/usage-metering.html.
"""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from .context import (
    UsageContext,
    apply_snapshot,
    current_usage_context,
    snapshot,
    usage_scope,
)

if TYPE_CHECKING:
    from .event import UsageEvent as UsageEvent
    from .ledger import (
        AggregateRow as AggregateRow,
        UsageLedger as UsageLedger,
        default_ledger as default_ledger,
    )
    from .recorder import (
        record_failed_request as record_failed_request,
        record_message as record_message,
        register_usage_hook as register_usage_hook,
    )

# Keep lightweight context helpers eager and defer pydantic/SQLite metering
# submodules until first access so importing `usage.context` or
# `usage.prefix_fingerprint` does not pull pydantic + ledger at cold start.
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "UsageEvent": (".event", "UsageEvent"),
    "AggregateRow": (".ledger", "AggregateRow"),
    "UsageLedger": (".ledger", "UsageLedger"),
    "default_ledger": (".ledger", "default_ledger"),
    "record_message": (".recorder", "record_message"),
    "record_failed_request": (".recorder", "record_failed_request"),
    "register_usage_hook": (".recorder", "register_usage_hook"),
}

__all__ = [
    "UsageEvent",
    "UsageContext",
    "usage_scope",
    "current_usage_context",
    "snapshot",
    "apply_snapshot",
    "UsageLedger",
    "AggregateRow",
    "default_ledger",
    "record_message",
    "record_failed_request",
    "register_usage_hook",
]


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
