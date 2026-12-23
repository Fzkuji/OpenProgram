# `openprogram/runtime/evals/`

> Built-in evaluation harness for trajectories and counterfactual replays.

## Files in this directory

- **`clustering.py`** — Automated trajectory failure & low-score clustering for trace-to-eval flywheel
- **`diff.py`** — Run-to-run evaluation diffing for regression and improvement detection
- **`live_hook.py`** — Hot-path registry connecting workspace online guardrail pipelines to live /v1/* & turn responses
- **`metrics.py`** — Measurements on recorded executions, independent of the number of assertions
- **`models.py`** — Data models for OpenProgram's built-in trajectory & counterfactual eval harness
- **`online_guardrails.py`** — Online production guardrail and LLM-as-judge evaluation pipeline
- **`playbook_distiller.py`** — Distill verified execution trajectories & speculative rollouts into statistical-gated playbooks
- **`runner.py`** — Eval runner executing suites over TrajectoryBundle and CounterfactualReplayEngine
- **`scorer.py`** — Deterministic and rubric scorers over exported TrajectoryBundles
- **`simulator.py`** — Multi-turn synthetic user simulator and persona-driven evaluation runner
- **`statistics_and_judge.py`** — Statistical evaluation gates (pass@k, pass^k, Bootstrap CI, McNemar), Calibrated Judge, and Pairwise Arena
- **`store.py`** — WAL SQLite storage for eval suites and evaluation run reports
- **`vcr.py`** — Deterministic JSONL VCR cassettes for offline LLM, tool, and eval trajectory replay

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
