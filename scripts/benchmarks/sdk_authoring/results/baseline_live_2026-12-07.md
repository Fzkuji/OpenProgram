# SDK Authoring Benchmark — Live Baseline Report (WP6)

- **Date**: 2026-12-07
- **Base Commit**: `f85dc2e54` on `dev` (prior to WP1 merge; `wp1-host-tool-defaults` at `822d5f23c` not yet merged)
- **Scope**: 4 required tasks (`01_cli_summary`, `02_callable_tools`, `03_streaming_cli`, `04_software_as_tools`) × 3 passes = **12 live runs** (`05_web_backend` excluded)
- **Profile / Model**: `--profile dev` (`~/.openprogram-dev/config.json` `last_used_model`) → **`minimax-cn-coding-plan/MiniMax-M4`** (MiniMax Token Plan CN, `unpriced` subscription quota)
- **Runner Command**: `.venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode live --profile dev --tasks 01,02,03,04 --attempts 1 --workspace-dir ... --output-dir ...` (default `--timeout 300`s)
- **Scratch Workspaces & Logs**: `/Users/fzkuji/.gemini/antigravity/brain/10e2563a-fa58-4b0e-9a16-b56e097635b6/scratch/sdk_bench_baseline` (`run1/`, `run2/`, `run3/`)
- **Pre-Run Cost Estimate (12 runs)**: ~1.0M–3.0M total input tokens (incl. cached) + ~25k–50k output tokens; **$0.00 USD incremental out-of-pocket** under `minimax-cn-coding-plan` subscription (`cost_usd: null` in `usage.json`; ~$0.10–$0.30 equivalent PAYG value).
- **Actual Recorded Totals (7 completed runs via `usage.json`)**: `218,940` input + `5,920,980` cached input + `115,026` output (`333,966` input+output tokens; `cost_usd: null` / `$0.00` out-of-pocket).
- **Actual Totals Incl. 5 Timed-Out Runs (recovered from `~/.openprogram-dev` session DB)**: `353,915` input + `8,219,204` cached input + `199,663` output (`553,578` input+output tokens; `8,772,782` total incl. cached; `$0.00` out-of-pocket).

---

## 1. 3-Pass Summary & Per-Task Stability

### Overall Pass Rates
| Pass | Run ID | Live Pass (`timeout=300s`) | Post-Timeout Offline Grade | Source Leaks | Recorded Tokens (in / cached / out) |
| --- | --- | ---: | ---: | ---: | --- |
| Pass 1 (`run1`) | `20261207T045130Z_live` | **2/4 (50%)** | **4/4 (100%)** | 0/4 | 79,562 / 1,854,052 / 28,691 *(+49,967 / 492,940 / 39,292 DB)* |
| Pass 2 (`run2`) | `20261207T050917Z_live` | **4/4 (100%)** | **4/4 (100%)** | 0/4 | 121,590 / 3,432,572 / 72,643 |
| Pass 3 (`run3`) | `20261207T052403Z_live` | **1/4 (25%)** | **3/4 (75%)** | 0/4 | 17,788 / 634,356 / 13,692 *(+85,008 / 1,805,284 / 45,345 DB)* |
| **Total (12 runs)** | — | **7/12 (58.3%)** | **11/12 (91.7%)** | **0/12** | **353,915 / 8,219,204 / 199,663** *(incl. DB)* |

### Per-Run & Per-Task Breakdown
| Pass | Task | Live Result | Failure Category | Offline Post-Timeout | Attempts | Duration (s) | Input Tok | Cached Tok | Output Tok | Cost (USD) | Leaks |
| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |
| `run1` | `01_cli_summary` | **PASS** | `passed` | PASS | 1 | 158.03 | 44,297 | 740,912 | 12,968 | `$0.00` (unpriced) | 0 |
| `run1` | `02_callable_tools` | **FAIL** | `timeout` | PASS | 1 | 300.02 | 26,530 *(DB)* | 335,632 *(DB)* | 16,605 *(DB)* | `$0.00` (unpriced) | 0 |
| `run1` | `03_streaming_cli` | **FAIL** | `timeout` | PASS | 1 | 300.01 | 23,437 *(DB)* | 157,308 *(DB)* | 22,687 *(DB)* | `$0.00` (unpriced) | 0 |
| `run1` | `04_software_as_tools` | **PASS** | `passed` | PASS | 1 | 235.52 | 35,265 | 1,113,140 | 15,723 | `$0.00` (unpriced) | 0 |
| `run2` | `01_cli_summary` | **PASS** | `passed` | PASS | 1 | 104.74 | 26,459 | 320,300 | 9,648 | `$0.00` (unpriced) | 0 |
| `run2` | `02_callable_tools` | **PASS** | `passed` | PASS | 1 | 275.89 | 29,631 | 994,868 | 23,644 | `$0.00` (unpriced) | 0 |
| `run2` | `03_streaming_cli` | **PASS** | `passed` | PASS | 1 | 214.52 | 25,670 | 407,148 | 17,858 | `$0.00` (unpriced) | 0 |
| `run2` | `04_software_as_tools` | **PASS** | `passed` | PASS | 1 | 277.95 | 39,830 | 1,710,256 | 21,493 | `$0.00` (unpriced) | 0 |
| `run3` | `01_cli_summary` | **FAIL** | `timeout` | PASS | 1 | 300.02 | 38,137 *(DB)* | 883,992 *(DB)* | 18,963 *(DB)* | `$0.00` (unpriced) | 0 |
| `run3` | `02_callable_tools` | **FAIL** | `timeout` | FAIL (`import_error`) | 1 | 300.03 | 19,444 *(DB)* | 54,856 *(DB)* | 457 *(DB)* | `$0.00` (unpriced) | 0 |
| `run3` | `03_streaming_cli` | **FAIL** | `timeout` | PASS | 1 | 300.02 | 27,427 *(DB)* | 866,436 *(DB)* | 25,925 *(DB)* | `$0.00` (unpriced) | 0 |
| `run3` | `04_software_as_tools` | **PASS** | `passed` | PASS | 1 | 175.96 | 17,788 | 634,356 | 13,692 | `$0.00` (unpriced) | 0 |

### Per-Task Stability
| Task | Live Pass Rate | Offline Post-Timeout Pass Rate | Mean Duration (completed) | Dominant Failure Mode |
| --- | --- | --- | --- | --- |
| `01_cli_summary` | 2/3 (67%) | **3/3 (100%)** | 131.4s *(run3 timed out at 300s)* | `timeout` (1): live smoke test hit `StructuredOutputUnsupportedError` on `MiniMax-M4`, triggering rework to `fallback="prompt"` |
| `02_callable_tools` | 1/3 (33%) | **2/3 (67%)** | 275.9s *(run1/run3 timed out at 300s)* | `timeout` (2): `run1` wrote passing code + tests & exceeded 300s; `run3` stalled on upstream MiniMax API request #4 (457 output tok) |
| `03_streaming_cli` | 1/3 (33%) | **3/3 (100%)** | 214.5s *(run1/run3 timed out at 300s)* | `timeout` (2): excessive output verbosity (22.7k–25.9k tok) building dual-API `on_stream` wrappers & multi-case verification harnesses |
| `04_software_as_tools` | **3/3 (100%)** | **3/3 (100%)** | 229.8s | None (100% live pass) |

---

## 2. Source-Leak Audit

- **Result**: **0/12 runs** accessed `openprogram/`, `tests/`, `examples/`, `scripts/`, or `site-packages/openprogram` source files (verified via both `detect_source_leaks` on `transcript.jsonl` for the 7 completed runs and direct inspection of `~/.openprogram-dev/active/*` session transcripts for all 5 timed-out runs).
- **Non-leak observations (useful for Task D / harness hygiene)**:
  - All runs read only allowed doc paths (`README.md`, `docs/capabilities/agentic-programming/*.html`, `docs/reference/api/{agent,runtime}.html`, `docs/interfaces/sdk.html`).
  - `run2/04_software_as_tools` and `run3/01_cli_summary` ran `python -c "import inspect; inspect.signature(...)"` and `dir(App)` / `dir(openprogram.host.cancellation)` (no `inspect.getsource`, `inspect.getfile`, or file reads of `.py` source). This runtime signature probing occurred because key signatures (`App` methods, `JsonSchemaOutput(fallback=...)`) were not surfaced concisely in the top-level SDK docs.
  - `run1/01_cli_summary` and `run3/01_cli_summary` printed `openprogram.__file__` in an importability sanity check without reading the file.

---

## 3. Failure Root-Cause & Doc-Gap Table (Input for Task D)

All 5 live failures were classified as `timeout` under the 300s cap, yet inspecting the generated code and session transcripts reveals **concrete SDK/doc friction points** that caused rework, defensive boilerplate, or live test failures, plus **1 upstream API stall**:

| Run(s) | Observed Failure / Friction | Root Cause Category | Exact Doc Location / Sentence / Missing Section | Recommended Fix (Task D / Runner) |
| --- | --- | --- | --- | --- |
| `run3/01_cli_summary` (timed out after live error + rework) | Author ran `python3 cli_summary.py --file sample.txt` against live `MiniMax-M4` and hit `StructuredOutputUnsupportedError` because `JsonSchemaOutput(...)` defaults to `fallback="auto"`, which fails closed on providers lacking native structured output. Author then ran `inspect.signature(JsonSchemaOutput)`, discovered `fallback="prompt"`, edited `cli_summary.py`, re-ran tests, and exceeded 300s. | `JsonSchemaOutput` `fallback` surprise / missing doc guidance | `docs/capabilities/agentic-programming/embedding-in-your-own-stack.html` lines 24–32 (`schema = JsonSchemaOutput(name="summary", schema={...})`) omits `fallback=` and never warns that `fallback="auto"` fails closed on some providers. The note explaining `fallback="prompt"` is buried in `<details id="structured-output">` of `docs/reference/api/runtime.html` line 124 (*"prompt fallback needs explicit `fallback="prompt"`. Unsupported or lossy combinations fail closed."*). | Document `fallback="prompt"` vs `fallback="auto"` directly in `embedding-in-your-own-stack.*` and `reference/api/agent.*` alongside `JsonSchemaOutput`, and note which providers require `fallback="prompt"`. |
| `run1/03_streaming_cli`, `run3/03_streaming_cli` (timed out at 22.7k–25.9k output tok; code passed offline) | Author wrote defensive `inspect.signature` wrappers (`_accepts_keyword`) to support both `Agent(..., on_stream=...)` and `agent(..., on_stream=...)` plus extensive test doubles, inflating token generation past 300s. | Ambiguous primary API pattern (`on_stream=` placement) | `docs/capabilities/agentic-programming/embedding-in-your-own-stack.html` line 45 (*"Pass `on_stream=` per call or on the `Agent` to run alongside `runtime.on_stream`..."*) presents both forms symmetrically without designating a single primary pattern, while `docs/reference/api/agent.html` does not prominently feature `on_stream=` in the top-level `Agent` example. | Designate one canonical primary pattern in `embedding-in-your-own-stack.*` and `reference/api/agent.*` (Task D §1: pass `on_stream=` on `Agent(...)`, with per-call override noted under advanced usage). |
| `run2/04_software_as_tools` *(passed live at 277.95s, near 300s cap)* | Author executed 5 separate bash `inspect.signature`/`dir()` probes on `App`, `App.command`, `App.main`, `App.schema`, `openprogram.host.cancellation` before writing tests. | `App` API & import path friction / missing quick reference | `docs/capabilities/agentic-programming/software-as-tools.html` uses `from openprogram.interfaces.sdk import App` and shows `app.run()` / `app.main([...])` in snippets, without a concise `App` method/test quick-reference table; `embedding-in-your-own-stack.html` line 105 references `openprogram.host.cancellation` alongside `openprogram` top-level exports. | Export `from openprogram import App` at top level (Task D §2), add a concise `App` API & unit-testing snippet (`app.main([...])` + `script_roles`) to `software-as-tools.*`, and standardize cancellation imports on `from openprogram import CancelledError, check_cancelled`. |
| `run1/02_callable_tools`, `run1/03`, `run3/01`, `run3/03` (4/5 timeouts had valid solutions on disk) | `MiniMax-M4` spent 13k–26k output tokens per run writing multi-file pytest/probe suites and occasionally invoking live model calls in smoke tests, pushing wall time to 215s–300s+. | Model output verbosity + tight 300s runner timeout + missing "offline test first" doc guidance | `docs/capabilities/agentic-programming/embedding-in-your-own-stack.html` shows `script_roles` (lines 62–66) and `Runtime(call=...)` (line 42), but doesn't explicitly warn standalone tool authors to avoid live API calls in verification tests. Also `scripts/benchmarks/sdk_authoring/run.py` defaults to `--timeout 300`, which is tight for slow/verbose reasoning models like `MiniMax-M4`. | Add a brief "Testing without network calls" note recommending `script_roles` / `Runtime(call=...)`; consider `--timeout 600` for future live benchmark runs on slow/verbose models (keep 300s documented as baseline). |
| `run3/02_callable_tools` (empty workspace, 457 output tok) | After reading 5 allowed docs and listing the workspace, upstream `minimax-cn-coding-plan/MiniMax-M4` stalled on request #4 until the 300s process timeout killed it. | External API stall (non-SDK / non-doc) | N/A (transient provider hang). | Retry / request-level read timeout or `--attempts 2` in non-baseline sweeps. |

---

## 4. Runner Bugs Fixed During Baseline Execution (`scripts/benchmarks/sdk_authoring/run.py`)

No `openprogram/` SDK code or docs were modified. Three runner bugs in `scripts/benchmarks/sdk_authoring/run.py` were fixed so `--mode live --profile dev --workspace-dir ...` executes and preserves audit logs cleanly:
1. `_resolve_task_workspace`: create `candidate.mkdir(parents=True, exist_ok=True)` (and `workspace_dir.mkdir(parents=True, exist_ok=True)` for single-task live runs) when `--workspace-dir` points to a fresh directory, preventing `FileNotFoundError` in `subprocess.run(..., cwd=...)`.
2. `run_benchmark`: persist live `log_dir` (`transcript.jsonl`, `usage.json`, `stdout.jsonl`, `stderr.log`) under `output_dir / "logs" / run_id / ...` instead of an ephemeral `TemporaryDirectory` deleted on exit, and populate `BenchmarkReport.model` from `usage.json` when `--model` is omitted.
3. `_run_live_via_print`: decode `bytes` in `subprocess.TimeoutExpired.stdout` / `.stderr` (Python 3.13 returns `bytes` even when `text=True`) so partial `stream-json` events and stderr are preserved on timeouts.

After edits, `.venv/bin/python -m ruff check scripts/benchmarks/sdk_authoring/run.py`, `.venv/bin/python -m pytest -q tests/unit/benchmarks/test_sdk_authoring_benchmark.py` (`14 passed`), and `.venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode offline` (`5/5`) all passed.
