# `openprogram/state/safeguards/`

> Data safeguards: DLP, the dataflow taint ledger, and MCP / extension supply-chain pinning.

## Files in this directory

- **`dlp.py`** — Inline Data Loss Prevention (DLP) policy engine and behavioral anomaly detection
- **`extension_supply_chain.py`** — SHA-256 supply-chain pinning and optional Ed25519 signature verification for plugins & skills
- **`mcp_supply_chain.py`** — Cryptographic MCP tool manifest pinning, rug-pull detection, and quarantine store
- **`project_files.py`** — Which files of a project's folder may instruct a conversation
- **`skill_scanner.py`** — The check of a skill or plugin that comes from somebody else, made when it is installed
- **`taint_ledger.py`** — Persistent dataflow-taint ledger and policy store for zero-trust provenance tracking

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
