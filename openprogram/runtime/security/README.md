# `openprogram/runtime/security/`

> What untrusted or secret content a session has read, and what a call may then send out.

## Overview

``injection`` recognises text written to instruct the model, ``taint`` keeps
per session where tool output came from, and ``dataflow_firewall`` judges a
call's arguments against that record before they leave the machine.

## Files in this directory

- **`dataflow_firewall.py`** — Argument-level Dataflow-Taint Firewall across all egress, shell, MCP, and A2A sinks
- **`injection.py`** — Prompt-injection pattern scanning and structural delimiter neutralization
- **`taint.py`** — Session-scoped provenance & prompt-injection taint firewall for tool outputs

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
