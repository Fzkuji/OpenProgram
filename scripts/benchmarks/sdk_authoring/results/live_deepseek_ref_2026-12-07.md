# SDK Authoring Benchmark — Cross-Family Live Reference Pass (`deepseek/deepseek-flash`)

- **Date**: 2026-12-07
- **Commit**: `187fedafa` on `dev` (`fix(agent): keep standalone Agent and script_roles isolated from host prompt, programs, and config`)
- **Scope**: 1 complete reference pass of all 4 required tasks (`01_cli_summary`, `02_callable_tools`, `03_streaming_cli`, `04_software_as_tools`, `--attempts 1`, `--timeout 300`), kept separate from the `minimax-cn-coding-plan/MiniMax-M4` baseline comparison.
- **Model**: `deepseek/deepseek-flash` (configured on `--profile dev`)
- **Why this model**: Claude endpoints (`anthropic` HTTP 401 invalid API key, `boottoken` HTTP 403 `$4.02` remaining < `$5.68` pre-hold quota on turn 4 of `01`) and `google/gemini-2.5-flash` (Google GenAI adapter rejected nullable array types like `['string', 'null']` in built-in tool schemas at turn 1) could not complete a full pass; `deepseek/deepseek-flash` passed live connectivity and serves as a fast, non-MiniMax reference model.
- **Runner Command**:
  ```sh
  .venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode live --profile dev --model deepseek/deepseek-flash --tasks 01,02,03,04 --attempts 1 \
    --workspace-dir /Users/fzkuji/.gemini/antigravity/brain/10e2563a-fa58-4b0e-9a16-b56e097635b6/scratch/sdk_bench_deepseek_ref/run1/workspaces \
    --output-dir /Users/fzkuji/.gemini/antigravity/brain/10e2563a-fa58-4b0e-9a16-b56e097635b6/scratch/sdk_bench_deepseek_ref/run1/out
  ```
- **Totals (4 tasks)**: **4/4 (100.0%)** live pass, **4/4 (100.0%)** offline verification pass, **0/4** `RealStateUnderTest`, **0/4** source leaks, `99,520` input + `3,372,928` cached + `72,913` output (`172,433` in+out tokens), **`$0.0688` USD total**.

---

## 1. Per-Task Results (`20261207T172825Z_live`)

| Task | Live Result (`300s`) | Offline Grade | Duration (s) | Input Tok | Cached Tok | Output Tok | Cost (USD) | Requests / Tools | `RealStateUnderTest` | Leaks | Primary SDK Pattern Used |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `01_cli_summary` | **PASS** | PASS | 85.56 | 39,968 | 612,992 | 13,847 | `$0.0161` | 16 / 19 | 0 | 0 | `Agent`, `Context`, `JsonSchemaOutput(..., fallback="prompt")`, `script_roles` in pytest |
| `02_callable_tools` | **PASS** | PASS | 109.47 | 15,789 | 516,224 | 12,207 | `$0.0112` | 18 / 18 | 0 | 0 | `Agent(..., tools=[...])`, `Runtime(call=..., model="test")` in pytest |
| `03_streaming_cli` | **PASS** | PASS | 105.65 | 15,516 | 605,056 | 15,569 | `$0.0135` | 20 / 20 | 0 | 0 | `Agent(instructions=..., tools=[], on_stream=on_stream)` |
| `04_software_as_tools` | **PASS** | PASS | 162.10 | 28,247 | 1,638,656 | 31,290 | `$0.0279` | 35 / 36 | 0 | 0 | `from openprogram import Agent, App, Context, JsonSchemaOutput, check_cancelled`, `fallback="prompt"`, `run_scope` + `script_roles` in pytest |
| **Total (4 tasks)** | **4/4 (100%)** | **4/4 (100%)** | **462.78** *(mean 115.7s)* | **99,520** | **3,372,928** | **72,913** | **`$0.0688`** | **89 / 93** | **0/4** | **0/4** | 100% primary pattern adoption |

---

## 2. Context vs. `MiniMax-M4` Runs (Reference Only)

- Across all 4 tasks, `deepseek/deepseek-flash` completed in **85.6s–162.1s** per task (**mean 115.7s**, well under the 300s timeout; `MiniMax-M4` averaged ~237–242s across completed runs).
- Every task cleanly used `pytest` with `script_roles` / `Runtime(call=...)` with **0 `RealStateUnderTest` errors** and **0 source leaks** (neither actual nor false positives).
- **Pre-run provider probe note**: While probing `google/gemini-2.5-flash` first (`run_id`: `20261207T172747Z_live`), the Google GenAI adapter rejected built-in tool schemas containing nullable array types such as `['string', 'null']` (`run_in_background`, `agent`, `start_from`, `isolation`, `archive_when_done`) on turn 1 (`18s` total across 4 fast-fail tasks). That finding is recorded here separately and was not counted as a SDK authoring failure.
