# SDK Authoring Benchmark Report

- **Run ID**: `20261207T002327Z_offline`
- **Mode**: `offline` (`offline_reference_harness_verification`)
- **Model**: `fake-offline`
- **Timestamp (UTC)**: 2026-12-07T00:23:27+00:00
- **Required Tasks Passed**: 4/4
- **All Tasks Passed (incl. optional)**: 5/5

> Offline harness verification using deterministic fake-model grading ($0 API cost). Does not represent live LLM authoring accuracy.

| Task | Optional | Result | Category | Attempts | Duration (s) | Tokens | Notes |
| --- | --- | --- | --- | ---: | ---: | ---: | --- |
| `01_cli_summary` | no | PASS | `passed` | 1 | 1.22 | 0 | CLI structured JSON summary passed all checks |
| `02_callable_tools` | no | PASS | `passed` | 1 | 0.34 | 0 | Plain callable tools executed via Agent tool loop |
| `03_streaming_cli` | no | PASS | `passed` | 1 | 0.30 | 0 | Streaming CLI emitted incremental deltas via on_stream= |
| `04_software_as_tools` | no | PASS | `passed` | 1 | 0.48 | 0 | Unified App CLI and MCP server passed all checks |
| `05_web_backend` | yes | PASS | `passed` | 1 | 0.42 | 0 | Minimal Web backend + HTML UI passed all checks |

**Category Breakdown**: `passed`: 5
