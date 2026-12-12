# `openprogram/state/secrets/`

> Secret primitives: removing secrets from text, the runtime vault, at-rest envelope encryption.

## Files in this directory

- **`envelope.py`** — At-rest authenticated envelope encryption, key rotation, and BYOK/KMS management
- **`removal.py`** — Removing secrets for good from text and structured values
- **`vault.py`** — AES-GCM encrypted hierarchical runtime SecretVault (org -> workspace -> project)

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
