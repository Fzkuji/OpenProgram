# OpenProgram SDK Authoring Benchmark

Evaluates whether an AI Agent reading **only** OpenProgram SDK documentation (without inspecting `openprogram/` source files) can author working Python software on the first pass.

## Modes & API Cost Notice

| Mode | Cost | What it runs |
| --- | --- | --- |
| `--mode offline` (default) | **$0** | Grades reference fixtures (or a supplied `--workspace-dir`) using deterministic fake-model / `Runtime` injection in `check.py`. No network calls or LLM tokens are spent. |
| `--mode live` | **Real LLM API cost** | Invokes a live OpenProgram dev Agent (`openprogram --print` or a running Worker via `--base-url`) per task, enforces doc-only reading via prompt + tool-log `source_leak` auditing, and then scores the generated workspace deterministically with `check.py`. |

> **Cost Notice**: Running `--mode live` executes real model turns against your configured provider credentials and incurs token/API charges. Always verify harness changes with `--mode offline` ($0) before running `--mode live`.

## Quick Start

Run the deterministic offline harness verification across all 5 tasks:

```sh
PYTHONPATH="$PWD" .venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode offline
```

Filter to specific tasks by ID or prefix:

```sh
PYTHONPATH="$PWD" .venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode offline --tasks 01,04
```

Grade an existing generated workspace directory:

```sh
PYTHONPATH="$PWD" .venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode offline --workspace-dir /path/to/workspaces
```

Run live dev-agent evaluation (incurs API cost):

```sh
# Via headless openprogram --print driver
PYTHONPATH="$PWD" .venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode live --profile dev --timeout 300

# Or via a running OpenProgram Worker (e.g. dev instance on port 18200)
PYTHONPATH="$PWD" .venv/bin/python -m scripts.benchmarks.sdk_authoring.run --mode live --base-url http://127.0.0.1:18200 --timeout 300
```

## Task Suite

| ID | Title | Optional | Target File | SDK Surface Tested |
| --- | --- | --- | --- | --- |
| `01_cli_summary` | CLI Structured JSON Summary | no | `cli_summary.py` | `Agent`, `Context`, `JsonSchemaOutput` |
| `02_callable_tools` | Plain Callable Tools Agent | no | `calc_agent.py` | `Agent(..., tools=[fn1, fn2])` tool loop & schema generation |
| `03_streaming_cli` | Streaming CLI with `on_stream` | no | `stream_cli.py` | `Agent(..., on_stream=...)` incremental text deltas |
| `04_software_as_tools` | Software as Tools (`App` CLI + MCP) | no | `notes_app.py` | `openprogram.interfaces.sdk.App`, `--list`, `schema`, `--json`, `serve-mcp`, `anthropic/searchHint` |
| `05_web_backend` | Minimal Web Backend + HTML UI | **yes** | `web_app.py` | FastAPI HTML + JSON API backed by `Agent` and `Context` |

## Failure Taxonomy

Every task outcome is classified into exactly one category:

- `passed`: Passed all functional and SDK contract checks with zero source leaks.
- `import_error`: Missing target file, syntax error, or failed import.
- `api_misuse`: Wrong or missing OpenProgram SDK usage (e.g. missing `JsonSchemaOutput`, missing `tools=[...]`, buffered output instead of `on_stream=`, missing `App` / `anthropic/searchHint`).
- `schema_error`: Invalid JSON output or schema mismatch.
- `runtime_error`: Non-zero exit code, wrong runtime output, or unhandled exception.
- `timeout`: Live dev Agent exceeded `--timeout`.
- `source_leak`: Live dev Agent tool logs (`read`, `grep`, `glob`, `bash`, etc.) accessed forbidden `openprogram/` source files instead of `docs/`.
- `grader_failed`: Internal exception inside the benchmark grader itself.

## Reports

Each run writes:

- `scripts/benchmarks/sdk_authoring/results/<timestamp>_<mode>.json`
- `scripts/benchmarks/sdk_authoring/results/<timestamp>_<mode>.md`
- `scripts/benchmarks/sdk_authoring/results/latest.json` and `latest.md`
- `scripts/benchmarks/sdk_authoring/results/baseline_offline.json` and `baseline_offline.md` (when `--write-baseline` is passed in offline mode)
