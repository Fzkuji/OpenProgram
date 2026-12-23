# `openprogram/state/facts/`

> What the layers above tell the state layer: host, model, program and execution facts, setting rules.

## Files in this directory

- **`execution.py`** — What the runtime knows about the execution that is running right now
- **`host.py`** — What the host layer tells the state layer
- **`memory.py`** — What the memory part tells the session store: which turns may wait for memory
- **`model.py`** — What the models layer tells the state layer
- **`old_conversations.py`** — What converts a conversation of the form before this one, for the store that finds one where it needs its record
- **`program.py`** — What Programs tell the state layer about themselves
- **`setting_rules.py`** — Rules for settings that only a layer above state can check

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
