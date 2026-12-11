# `openprogram/runtime/ptc/`

> Generalized Programmatic Tool Calling (PTC) sandbox runner and multiplexed broker.

## Files in this directory

- **`broker.py`** — Fail-closed async broker bridging sandboxed PTC code to authorized AgentTools
- **`pool.py`** — Persistent warm Python sandbox pool for low-latency Programmatic Tool Calling
- **`protocol.py`** — Length-prefixed UTF-8 JSON framing for multiplexed PTC stdio RPC
- **`runner.py`** — Sandboxed child runner for multiplexed Programmatic Tool Calling (PTC)

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
