# `openprogram/operations/forge/`

> Git-Forge and Issue-Tracker connectors (GitHub App, GitLab, Linear).

## Files in this directory

- **`common.py`** — Shared SSRF-guarded HTTP transport, SecretVault lookup, repo allowlist & log scrubbing for Forge clients
- **`git_ops.py`** — Zero-leak ephemeral authenticated Git operations (clone, taint-guarded commit, push) for Forge Plane
- **`github_app.py`** — GitHub App RS256 JWT authentication, Check Runs, failed Actions logs & PR comment client
- **`gitlab.py`** — GitLab REST v4 client for MR pipelines, job trace logs, notes & commit statuses
- **`linear.py`** — Linear GraphQL client for autonomous issue sync, state transitions & redacted comment updates

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
