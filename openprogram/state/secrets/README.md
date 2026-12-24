# `openprogram/state/secrets/`

> Secret primitives: removing secrets from text, the runtime vault, at-rest envelope encryption.

## Files in this directory

- **`choices.py`** — What the user decided about secrets in requests: values and patterns of
- **`envelope.py`** — At-rest authenticated envelope encryption, key rotation, and BYOK/KMS management
- **`hidden.py`** — What request redaction hid, without the values: which kinds in which
- **`removal.py`** — Removing secrets for good from text and structured values
- **`shapes.py`** — Which parts of a text are keys, tokens and passwords
- **`vault.py`** — AES-GCM encrypted hierarchical runtime SecretVault (org -> workspace -> project)

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
