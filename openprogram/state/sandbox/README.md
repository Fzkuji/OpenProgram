# `openprogram/state/sandbox/`

> Sandbox state: images and checkpoints, settings vocabulary, named volumes, visual sessions.

## Files in this directory

- **`images.py`** — Durable RelationalStore for sandbox live memory checkpoints, declarative env images & CAS layers
- **`settings.py`** — The sandbox's settings vocabulary: its modes, what it does when no sandbox
- **`visual_sessions.py`** — Durable SQLite + PostgreSQL RelationalStore for Cloud Sandbox & Mesh Visual Browser/Desktop sessions
- **`volumes.py`** — Tenant-scoped persistent named sandbox volumes, RW/RO locking & tar.gz snapshots

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
