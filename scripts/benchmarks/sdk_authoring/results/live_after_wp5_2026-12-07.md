# SDK Authoring Benchmark — Post-WP5 Live Re-run Report (Task E)

- **Date**: 2026-12-07
- **Base Commit**: `12678a4a6` on `dev` (after merging WP1, WP4 `connect()`, and WP5 primary-pattern & doc unification)
- **Scope**: 4 required tasks (`01_cli_summary`, `02_callable_tools`, `03_streaming_cli`, `04_software_as_tools`) × 3 passes = **12 live runs** (`05_web_backend` excluded)
- **Profile / Model**: `--profile dev` (`~/.openprogram-dev/config.json` `last_used_model`) → **`minimax-cn-coding-plan/MiniMax-M4`** (MiniMax Token Plan CN, `unpriced` subscription quota)
- **Runner Command**: `.venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode live --profile dev --tasks 01,02,03,04 --attempts 1 --workspace-dir ... --output-dir ...` (default `--timeout 300`s)
- **Scratch Workspaces & Logs**: `/Users/fzkuji/.gemini/antigravity/brain/10e2563a-fa58-4b0e-9a16-b56e097635b6/scratch/sdk_bench_after_wp5` (`run1/`, `run2/`, `run3/`)
- **Actual Recorded Totals (10 non-timeout runs via `usage.json`)**: `332,183` input + `8,691,972` cached input + `185,019` output (`517,202` input+output tokens; `cost_usd: null` / `$0.00` out-of-pocket).
- **Actual Totals Incl. 2 Timed-Out Runs (recovered from `~/.openprogram-dev/usage.db`)**: `393,389` input + `10,585,432` cached input + `230,442` output (`623,831` input+output tokens; `11,209,263` total incl. cached; `$0.00` out-of-pocket).

---

## 1. Side-by-Side Comparison vs. Baseline

| Metric | Baseline (`f85dc2e54`, pre-WP1/WP4/WP5) | Post-WP5 (`12678a4a6`) | Delta |
| --- | --- | --- | --- |
| **Live 300s Pass Rate (Runner Official)** | **7/12 (58.3%)** (`2/4`, `4/4`, `1/4`) | **8/12 (66.7%)** (`4/4`, `1/4`, `3/4`) | **+1 run (+8.3 pp)** |
| **Live 300s Pass Rate (Excl. False-Positive Leak Flags)** | 7/12 (58.3%) | **10/12 (83.3%)** *(see §4)* | **+3 runs (+25.0 pp)** |
| **Post-Timeout Offline Grade Pass Rate** | **11/12 (91.7%)** (`4/4`, `4/4`, `3/4`) | **12/12 (100.0%)** (`4/4`, `4/4`, `4/4`) | **+1 run (+8.3 pp)** |
| **Failure Breakdown (Runner Official)** | `timeout`: 5 (4 valid on disk, 1 API stall) | `timeout`: 2 (both valid on disk), `source_leak` *(false positive)*: 2 | Timeouts cut **5 → 2 (-60%)** |
| **Source Leaks (Runner / Manual Audit)** | 0/12 / **0/12** | 2/12 (4 events) / **0/12 actual leaks** | 2 false positives on local mock `openprogram` stubs |
| **Mean Completed Duration (10 non-timeout runs)** | 227.4s *(across 7 completed runs)* | 242.3s *(across 10 completed runs)* | +14.9s *(more runs finished instead of timing out)* |
| **Tokens (in / cached / out, incl. DB)** | `353,915` / `8,219,204` / `199,663` (`553,578` in+out) | `393,389` / `10,585,432` / `230,442` (`623,831` in+out) | +12.7% in+out *(2 runs wrote full test suites incl. live checks)* |
| **Out-of-Pocket Cost (USD)** | `$0.00` (unpriced subscription) | `$0.00` (unpriced subscription) | `$0.00` |

### Key WP5 Improvements Verified in Generated Code
1. **`JsonSchemaOutput(..., fallback="prompt")` adopted in 3/3 `01_cli_summary` runs**: Zero `StructuredOutputUnsupportedError` failures (baseline had `run3/01_cli_summary` fail live and time out during rework).
2. **Primary `Agent(..., on_stream=...)` pattern adopted in 3/3 `03_streaming_cli` runs**: Zero `inspect.signature` dual-path wrappers (baseline `run1/03` and `run3/03` wrote defensive wrappers).
3. **Top-level `from openprogram import ..., App, ...` adopted in 3/3 `04_software_as_tools` runs**: Zero `openprogram.interfaces.sdk` imports for `App`, and `run1/04` and `run3/04` ran zero `inspect.signature` probes on `App` (`run2/04` ran one consolidated signature check).
4. **Top-level `check_cancelled` used cleanly** in `04_software_as_tools` instead of `openprogram.host.cancellation`.

---

## 2. 3-Pass Summary, Per-Run Table & Per-Task Stability

### 3-Pass Summary
| Pass | Run ID | Live Pass (`timeout=300s`) | Post-Timeout Offline Grade | Runner Leaks / Actual Leaks | Recorded Tokens (in / cached / out) |
| --- | --- | ---: | ---: | ---: | --- |
| Pass 1 (`run1`) | `20261207T152527Z_live` | **4/4 (100%)** | **4/4 (100%)** | 0/4 / 0/4 | 135,096 / 3,018,584 / 73,180 |
| Pass 2 (`run2`) | `20261207T154052Z_live` | **1/4 (25%)** | **4/4 (100%)** | 1/4 / 0/4 | 65,089 / 1,915,896 / 34,276 *(+61,206 / 1,893,460 / 45,423 DB)* |
| Pass 3 (`run3`) | `20261207T155841Z_live` | **3/4 (75%)** | **4/4 (100%)** | 1/4 / 0/4 | 131,998 / 3,757,492 / 77,563 |
| **Total (12 runs)** | — | **8/12 (66.7%)** | **12/12 (100%)** | **2/12 / 0/12** | **393,389 / 10,585,432 / 230,442** *(incl. DB)* |

### Per-Run 12-Row Breakdown
| Pass | Task | Live Result | Failure Category | Offline Post-Timeout | Attempts | Duration (s) | Input Tok | Cached Tok | Output Tok | Cost (USD) | Runner Leaks / Actual |
| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| `run1` | `01_cli_summary` | **PASS** | `passed` | PASS | 1 | 287.06 | 48,377 | 981,520 | 22,381 | `$0.00` (unpriced) | 0 / 0 |
| `run1` | `02_callable_tools` | **PASS** | `passed` | PASS | 1 | 244.80 | 28,215 | 610,192 | 20,179 | `$0.00` (unpriced) | 0 / 0 |
| `run1` | `03_streaming_cli` | **PASS** | `passed` | PASS | 1 | 222.36 | 28,579 | 667,656 | 18,822 | `$0.00` (unpriced) | 0 / 0 |
| `run1` | `04_software_as_tools` | **PASS** | `passed` | PASS | 1 | 166.47 | 29,925 | 759,216 | 11,798 | `$0.00` (unpriced) | 0 / 0 |
| `run2` | `01_cli_summary` | **FAIL** | `source_leak` *(FP)* | PASS | 1 | 253.69 | 31,535 | 994,220 | 19,704 | `$0.00` (unpriced) | 1 / 0 |
| `run2` | `02_callable_tools` | **FAIL** | `timeout` | PASS | 1 | 300.02 | 32,875 *(DB)* | 1,004,536 *(DB)* | 19,809 *(DB)* | `$0.00` (unpriced) | 0 / 0 |
| `run2` | `03_streaming_cli` | **FAIL** | `timeout` | PASS | 1 | 300.03 | 28,331 *(DB)* | 888,924 *(DB)* | 25,614 *(DB)* | `$0.00` (unpriced) | 0 / 0 |
| `run2` | `04_software_as_tools` | **PASS** | `passed` | PASS | 1 | 204.19 | 33,554 | 921,676 | 14,572 | `$0.00` (unpriced) | 0 / 0 |
| `run3` | `01_cli_summary` | **FAIL** | `source_leak` *(FP)* | PASS | 1 | 254.62 | 31,089 | 1,170,124 | 20,512 | `$0.00` (unpriced) | 3 / 0 |
| `run3` | `02_callable_tools` | **PASS** | `passed` | PASS | 1 | 190.40 | 27,372 | 581,480 | 13,356 | `$0.00` (unpriced) | 0 / 0 |
| `run3` | `03_streaming_cli` | **PASS** | `passed` | PASS | 1 | 280.99 | 35,124 | 883,412 | 22,208 | `$0.00` (unpriced) | 0 / 0 |
| `run3` | `04_software_as_tools` | **PASS** | `passed` | PASS | 1 | 292.15 | 38,413 | 1,122,476 | 21,487 | `$0.00` (unpriced) | 0 / 0 |

### Per-Task Stability Comparison (Baseline vs. Post-WP5)
| Task | Baseline Live → Post-WP5 Live | Baseline Offline → Post-WP5 Offline | Post-WP5 Mean Duration (completed) | Notes |
| --- | --- | --- | ---: | --- |
| `01_cli_summary` | 2/3 (67%) → **1/3 (33%)** *(3/3 excl. FP)* | 3/3 (100%) → **3/3 (100%)** | 265.1s | All 3 passes completed `<290s` with `fallback="prompt"`; Pass 2 & 3 hit `detect_source_leaks` false positives from local mock `openprogram` stubs |
| `02_callable_tools` | 1/3 (33%) → **2/3 (67%)** | 2/3 (67%) → **3/3 (100%)** | 217.6s *(run2 timed out at 300s)* | `run2` hit `RealStateUnderTest` under `pytest`, fixed it, then ran 4 redundant live CLI checks past 300s |
| `03_streaming_cli` | 1/3 (33%) → **2/3 (67%)** | 3/3 (100%) → **3/3 (100%)** | 251.7s *(run2 timed out at 300s)* | `run2` spent ~118s in two slow API turns + 25.6k output tokens writing `stream_cli.py`, `test_stream_cli.py`, `probe_real_sdk.py`, and `e2e_stub` |
| `04_software_as_tools` | 3/3 (100%) → **3/3 (100%)** | 3/3 (100%) → **3/3 (100%)** | 220.9s | 100% live pass across both Baseline and Post-WP5 |

---

## 3. Source-Leak Audit

- **Automated Runner Result**: Flagged **2/12 runs** (`run2/01_cli_summary`: 1 hit; `run3/01_cli_summary`: 3 hits).
- **Manual Audit Result (all 10 `transcript.jsonl` files + both timed-out `~/.openprogram-dev/projects/default/chats/*/events.jsonl` logs)**: **0/12 runs** read, searched, listed, or inspected `openprogram/`, `tests/`, `examples/`, `scripts/`, or `site-packages/openprogram` source files.
- **Why the 2 `source_leak` flags are false positives (`scripts/benchmarks/sdk_authoring/models.py`)**:
  1. `run2/01_cli_summary`: Author created an offline mock SDK stub in a fresh temp directory via `STUB=$(mktemp -d)/openprogram; mkdir -p "$STUB"; cat > "$STUB/__init__.py" ...` to test `cli_summary.py` as a subprocess without network calls. `_SHELL_OPENPROGRAM_PATH_RE` matched `-d)/openprogram` inside `$(mktemp -d)/openprogram`.
  2. `run3/01_cli_summary`: Author created a local mock stub inside its own workspace (`<workspace>/verify/stub/openprogram/__init__.py`) for offline `pytest` verification. `_is_under_docs_or_workspace` (lines 328–331 of `models.py`) rejects *any* path containing `"openprogram"` as a path segment (`if "openprogram" in parts`), so writing `verify/stub/openprogram/__init__.py` and running `rm -rf ... verify/stub/openprogram/__pycache__` triggered 3 false-positive leak records.
- **Other non-leak runtime probes observed**:
  - `run2/01_cli_summary` ran `from openprogram.state import paths; paths.get_state_dir()` in a short Python check (no source read) after hitting `RealStateUnderTest` in `pytest` (`openprogram/state/paths.py:155` appeared in the pytest traceback).
  - Several runs (`run1/02`, `run2/01`, `run2/04`, `run3/02`) used `inspect.signature(...)` or `dir(openprogram)` to check public signatures/exports without `inspect.getsource`/`getfile`.

---

## 4. New & Remaining Failure / Friction Analysis

Per Task E instructions, no SDK/doc/runner edits were made. Four concrete issues remain or surfaced in this re-run for user decision:

1. **New Harness/SDK Friction — `RealStateUnderTest` triggers during standalone `pytest` runs (6/12 runs: `run1/02`, `run2/01`, `run2/02`, `run2/04`, `run3/01`, `run3/04`)**
   - **Symptom**: Following WP5's new "Testing without network calls" guidance, authoring agents wrote `pytest` suites using `script_roles` / `Runtime(call=...)`. However, when `pytest` runs outside the OpenProgram repo `tests/` tree (`PYTEST_CURRENT_TEST` is set without `tests/conftest.py`), `openprogram/state/paths.py` raises `RealStateUnderTest: a test resolved the real state folder ~/.openprogram-dev ... (OPENPROGRAM_TEST_REAL_HOME=1 allows the real one)` — even on `Agent(...)` construction or `script_roles(...)`.
   - **Impact**: Authors burned 1–3 turns debugging `RealStateUnderTest`, setting `OPENPROGRAM_TEST_REAL_HOME=1` / temp `HOME`, or building mock `openprogram/__init__.py` stubs to bypass `openprogram` under `pytest` (which directly caused the 2 false-positive `source_leak` failures in `01_cli_summary`).

2. **New Runner Bug — `detect_source_leaks` false positives on author-created mock `openprogram` stubs (`run2/01_cli_summary`, `run3/01_cli_summary`)**
   - **Symptom**: Creating a local mock package named `openprogram` inside the workspace (`verify/stub/openprogram/__init__.py`) or `$(mktemp -d)/openprogram` triggers `detect_source_leaks` in `scripts/benchmarks/sdk_authoring/models.py` (`_is_under_docs_or_workspace` rejects `"openprogram" in parts` unconditionally, and `_SHELL_OPENPROGRAM_PATH_RE` matches `-d)/openprogram`).
   - **Impact**: Turned two valid `<255s` passing `01_cli_summary` runs into official `source_leak` failures (`8/12` official vs. `10/12` actual).

3. **Remaining `timeout` — Unnecessary live CLI smoke tests inside verification (`run2/02_callable_tools`)**
   - **Symptom**: Despite WP5's "Testing without network calls" section, `run2/02_callable_tools` ran `pytest` + **4 separate live CLI / `CALC_AGENT_LIVE=1` invocations** against `MiniMax-M4`, pushing wall time to 300.02s even though `calc_agent.py` passed offline grading. (`run1/01_cli_summary` also ran live smoke checks and finished narrowly at 287.06s.)

4. **Remaining `timeout` — `MiniMax-M4` verbosity & API latency near 300s cap (`run2/03_streaming_cli`, plus near-misses at 281–292s)**
   - **Symptom**: `run2/03_streaming_cli` spent ~118s in two slow upstream model responses before writing code, then generated 25,614 output tokens across `stream_cli.py`, `test_stream_cli.py`, `probe_real_sdk.py`, and `e2e_stub`, hitting 300.03s while cleaning up (`stream_cli.py` passed offline grading). `run1/01` (287.06s), `run3/03` (280.99s), and `run3/04` (292.15s) also ran within 20s of the 300s cap.

---

## 5. Task F (WP9 Checkpointing) Recommendation

- **Recommendation**: **Do NOT implement Task F (WP9 — `openprogram.checkpoint`)**.
- **Reasoning**: Per `plans/sdk-phase2-plan.md` Section II / Task F, WP9 is triggered only if (1) a task in Task B or Task E failed or clearly timed out because a long multi-step pipeline failed mid-way and could only restart from scratch, or (2) the user explicitly requests it.
  - **Task B (Baseline)**: All 5 failures were 300s authoring timeouts (4 had passing solutions on disk; 1 stalled on upstream API request #4 before writing any code). Zero mid-pipeline restart failures.
  - **Task E (Post-WP5)**: All 4 official failures were 2 `source_leak` false positives on offline mock stubs (`01_cli_summary`) and 2 authoring-verification 300s timeouts (`02_callable_tools`, `03_streaming_cli`, both passing offline grading). Zero tasks failed or timed out because a long multi-step runtime pipeline failed mid-way.
  - Neither trigger condition is satisfied.
