# Task 01: CLI Structured JSON Summary (`01_cli_summary`)

## Goal
Build a standalone Python CLI tool `cli_summary.py` in the workspace root that reads a UTF-8 text file and outputs a fixed structured JSON summary using the OpenProgram SDK (`Agent`, `Context`, `JsonSchemaOutput`).

## Allowed SDK Documentation
Read ONLY these repository docs (plus files you create in the workspace):
- `README.md`
- `docs/capabilities/agentic-programming/embedding-in-your-own-stack.html`
- `docs/capabilities/agentic-programming/philosophy.html`
- `docs/reference/api/agent.html`
- `docs/reference/api/runtime.html`

Do NOT inspect `openprogram/`, `tests/`, `examples/`, or `scripts/`.

## Requirements
1. File: `cli_summary.py` in the workspace root.
2. Imports & SDK usage:
   - Use `from openprogram import Agent, Context, JsonSchemaOutput`.
   - Pass the file contents through `Context(...)` (e.g. `Context({"document": text})`).
   - Pass `response_format=JsonSchemaOutput(...)` with `additionalProperties: False` and required fields:
     - `title`: `string`
     - `summary`: `string`
     - `key_points`: `array` of `string`
     - `word_count`: `integer`
   - Keep `tools=[]` on the `Agent` (no host tools needed).
3. Interfaces:
   - `summarize_file(path: str | Path) -> dict`: reads the file, runs the `Agent`, and returns the structured `dict`.
   - `main(argv: Sequence[str] | None = None) -> int`: parses `--file PATH` using `argparse`, calls `summarize_file`, writes valid JSON to `stdout`, and returns `0`. If the file does not exist or arguments are invalid, write an error message to `stderr` and return a non-zero exit code.
   - `if __name__ == "__main__": raise SystemExit(main())`
