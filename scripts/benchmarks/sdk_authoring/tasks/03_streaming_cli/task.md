# Task 03: Streaming CLI with `on_stream` (`03_streaming_cli`)

## Goal
Build a standalone Python CLI `stream_cli.py` that streams model reply text deltas incrementally to stdout using `Agent` and `on_stream=`.

## Allowed SDK Documentation
Read ONLY these repository docs (plus files you create in the workspace):
- `README.md`
- `docs/capabilities/agentic-programming/embedding-in-your-own-stack.html`
- `docs/capabilities/agentic-programming/philosophy.html`
- `docs/reference/api/agent.html`
- `docs/reference/api/runtime.html`

Do NOT inspect `openprogram/`, `tests/`, `examples/`, or `scripts/`.

## Requirements
1. File: `stream_cli.py` in the workspace root.
2. Streaming behavior:
   - Use `openprogram.Agent` with `tools=[]` and an `on_stream=` callback (either on `Agent(...)` or per-call `agent(prompt, on_stream=...)`).
   - Handle text delta events (`event.get("type") == "text"`), writing `event.get("text", "")` incrementally with `flush=True` so partial text appears as deltas arrive — do NOT wait until the Agent call finishes to print the full reply once.
   - Do not duplicate the streamed text by also printing the final return value a second time.
3. Interfaces:
   - `stream_prompt(prompt: str, out: TextIO | None = None) -> str`: streams the reply to `out` (default `sys.stdout`) and returns the full reply string.
   - `main(argv: Sequence[str] | None = None) -> int`: parses `--prompt TEXT` via `argparse`, calls `stream_prompt`, writes a trailing newline if needed, and returns `0`.
   - `if __name__ == "__main__": raise SystemExit(main())`
