"""What untrusted or secret content a session has read, and what a call may then send out.

``injection`` recognises text written to instruct the model, ``taint`` keeps
per session where tool output came from, and ``dataflow_firewall`` judges a
call's arguments against that record before they leave the machine.
"""
from __future__ import annotations

from openprogram.runtime.security.dataflow_firewall import (
    DataflowDecision,
    classify_sink,
    evaluate_dataflow_firewall,
    match_taint_arguments,
)
from openprogram.runtime.security.taint import (
    is_mcp_tool,
    mcp_raw_tool_name,
    mcp_server_name,
    resolve_mcp_tool,
)

__all__ = [
    "DataflowDecision",
    "classify_sink",
    "evaluate_dataflow_firewall",
    "is_mcp_tool",
    "match_taint_arguments",
    "mcp_raw_tool_name",
    "mcp_server_name",
    "resolve_mcp_tool",
]
