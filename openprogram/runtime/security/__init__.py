"""Zero-trust runtime security enforcement primitives (Dataflow-Taint Firewall)."""
from __future__ import annotations

from openprogram.runtime.security.dataflow_firewall import (
    DataflowDecision,
    classify_sink,
    evaluate_dataflow_firewall,
    match_taint_arguments,
)

__all__ = [
    "DataflowDecision",
    "classify_sink",
    "evaluate_dataflow_firewall",
    "match_taint_arguments",
]
