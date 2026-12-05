# `openprogram/host/system_access/`

> Live execution-host access diagnostics. Reading status never requests access.

## Overview

OS access is independent of tool approval. Optional capabilities are advisory;
absence must not make a headless installation unhealthy.

## Files in this directory

- **`guide.py`** — Guide the user through a System Settings permission list, as Codex Computer Use does
- **`identity.py`** — Track verified native executor identities and recover stale grants explicitly
- **`macos_identity.py`** — Resolve and wrap the single macOS desktop App identity for TCC attribution

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
