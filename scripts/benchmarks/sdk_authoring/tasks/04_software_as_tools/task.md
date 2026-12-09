# Task 04: Software as Tools (`04_software_as_tools`)

## Goal
Build a unified CLI + stdio MCP tool application `notes_app.py` using `openprogram.App` so both humans (via CLI) and OpenProgram Agents (via `serve-mcp` + `anthropic/searchHint`) use the exact same two functions.

## Allowed SDK Documentation
Read ONLY these repository docs (plus files you create in the workspace):
- `README.md`
- `docs/capabilities/agentic-programming/software-as-tools.html`
- `docs/capabilities/agentic-programming/embedding-in-your-own-stack.html`
- `docs/reference/api/agent.html`
- `docs/reference/api/runtime.html`

Do NOT inspect `openprogram/`, `tests/`, `examples/`, or `scripts/`.

## Requirements
1. File: `notes_app.py` in the workspace root.
2. Create `app = App("notes_tools", description="Summarize notes and count terms.")` from `openprogram` (`from openprogram import App`).
3. Register two commands with `@app.command`, each with typed parameters, Google-style `Args:` docstrings (whose first sentence populates `anthropic/searchHint`), and `check_cancelled()`:
   - `summarize_note(path: str, max_words: int = 80) -> dict`:
     - Reads UTF-8 text at `path`.
     - Calls `check_cancelled()`.
     - Invokes an `Agent(..., tools=[])` with `Context({"note": text})` and `JsonSchemaOutput` producing `{"summary": str, "tags": list[str]}` (`additionalProperties: False`, both fields required).
   - `count_terms(path: str, terms: list[str], case_sensitive: bool = False) -> dict`:
     - Reads UTF-8 text at `path`.
     - Calls `check_cancelled()`.
     - Counts occurrences of each term in `terms` and returns `{"path": path, "counts": {term: count, ...}, "total": int}`.
4. CLI entrypoint:
   - `app` is exported at module level.
   - `if __name__ == "__main__": app.run()`
   - Must support `--list`, `schema`, `--json`, and `serve-mcp`.
