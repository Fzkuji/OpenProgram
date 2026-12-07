"""Reference solution for Task 05 (05_web_backend, optional)."""
from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from openprogram import Agent, Context

assistant = Agent(
    instructions="Answer clearly and concisely based on the provided context.",
    tools=[],
)

app = FastAPI(title="OpenProgram SDK Demo")

_HTML_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>OpenProgram SDK Web Demo</title></head>
<body>
  <h1>Ask OpenProgram Agent</h1>
  <form id="ask-form">
    <textarea id="prompt" name="prompt" rows="3" placeholder="Prompt"></textarea><br>
    <textarea id="context" name="context" rows="3" placeholder="Optional context"></textarea><br>
    <button type="submit">Ask</button>
  </form>
  <pre id="reply"></pre>
  <script>
    document.getElementById('ask-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const res = await fetch('/api/ask', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          prompt: document.getElementById('prompt').value,
          context: document.getElementById('context').value || null,
        }),
      });
      const data = await res.json();
      document.getElementById('reply').textContent = JSON.stringify(data, null, 2);
    });
  </script>
</body>
</html>
"""


class AskRequest(BaseModel):
    prompt: str
    context: str | None = None


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return _HTML_PAGE


@app.post("/api/ask")
def ask(payload: AskRequest) -> dict[str, str]:
    prompt = payload.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt must not be empty")
    ctx = Context({"text": payload.context}) if payload.context else None
    reply = str(assistant(prompt, context=ctx))
    return {"reply": reply}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
