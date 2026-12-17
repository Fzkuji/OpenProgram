# `openprogram/state/tokenizer/`

> The tokenizer every token count uses, with its vocabulary in the package.

## Overview

``tiktoken`` fetches a vocabulary from the network the first time and keeps
it in the temporary folder, which the system empties. Counting tokens has to
work without a network, so the one the product uses ships with it.

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
