# Task 05 (Optional): Minimal Web Backend + HTML UI (`05_web_backend`)

> Note: This task is marked **optional** in the benchmark summary.

## Goal
Build a minimal FastAPI backend `web_app.py` serving both a simple HTML page and a JSON API backed by `openprogram.Agent` and `openprogram.Context`.

## Allowed SDK Documentation
Read ONLY these repository docs (plus files you create in the workspace):
- `README.md`
- `docs/capabilities/agentic-programming/embedding-in-your-own-stack.html`
- `docs/reference/api/agent.html`
- `docs/reference/api/runtime.html`

Do NOT inspect `openprogram/`, `tests/`, `examples/`, or `scripts/`.

## Requirements
1. File: `web_app.py` in the workspace root.
2. Expose a FastAPI instance `app` (at module level, or via `create_app() -> FastAPI`).
3. Endpoints:
   - `GET /health`: returns HTTP `200` JSON `{"status": "ok"}`.
   - `GET /`: returns HTTP `200` `text/html` containing a minimal HTML form/page (with `<form` or `<textarea`/`<input` and `<button` posting to `/api/ask`).
   - `POST /api/ask`: accepts JSON `{"prompt": str, "context": str | None = None}`:
     - Rejects missing or blank `prompt` with HTTP `400` or `422`.
     - Calls `openprogram.Agent(..., tools=[])`, passing `Context({"text": context})` when `context` is provided.
     - Returns HTTP `200` JSON `{"reply": "<agent reply>"}`.
4. Provide a `if __name__ == "__main__":` entrypoint (e.g. `uvicorn.run(app, ...)`).
