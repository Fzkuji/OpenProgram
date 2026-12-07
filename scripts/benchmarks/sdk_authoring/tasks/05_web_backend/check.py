"""Deterministic grader for Task 05 (05_web_backend, optional)."""
from __future__ import annotations

import argparse
import contextlib
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

import anyio
from fastapi import FastAPI
import httpx

from scripts.benchmarks.sdk_authoring.fake_model import (
    fake_runtime_context,
    isolated_home,
    load_workspace_module,
)
from scripts.benchmarks.sdk_authoring.models import GradeResult


async def _exercise_asgi(app: FastAPI) -> tuple[str | None, dict[str, Any]]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/health")
        if health.status_code != 200 or health.json().get("status") != "ok":
            return ("runtime_error", {"error": f"GET /health unexpected: {health.status_code} {health.text}"})

        index = await client.get("/")
        ctype = index.headers.get("content-type", "")
        body = index.text
        if index.status_code != 200 or "html" not in ctype.lower():
            return ("runtime_error", {"error": f"GET / must return 200 HTML; got {index.status_code} {ctype}"})
        if "<html" not in body.lower() or ("<form" not in body.lower() and "<button" not in body.lower()):
            return ("runtime_error", {"error": "GET / HTML missing interactive form/button elements"})

        ask_res = await client.post(
            "/api/ask",
            json={"prompt": "Summarize this", "context": "FastAPI + OpenProgram"},
        )
        if ask_res.status_code != 200:
            return ("runtime_error", {"error": f"POST /api/ask failed ({ask_res.status_code}): {ask_res.text}"})
        try:
            ask_json = ask_res.json()
        except ValueError as exc:
            return ("schema_error", {"error": f"POST /api/ask returned invalid JSON: {exc}"})
        if not isinstance(ask_json, dict) or not isinstance(ask_json.get("reply"), str) or not ask_json["reply"].strip():
            return ("schema_error", {"error": f"POST /api/ask must return {{'reply': str}}: {ask_json!r}"})

        bad_res = await client.post("/api/ask", json={"prompt": "   "})
        if bad_res.status_code not in (400, 422):
            return ("runtime_error", {"error": f"Blank prompt must return 400/422, got {bad_res.status_code}"})

        return (None, {"reply": ask_json["reply"]})


def grade(workspace: Path, *, live: bool = False) -> GradeResult:
    """Grade ``web_app.py`` inside ``workspace``."""
    workspace = workspace.resolve()
    recorded_calls: list[str] = []

    def _fake_call(content: list[dict[str, Any]], model: str = "default", response_format: dict | None = None) -> str:
        joined = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
        recorded_calls.append(joined)
        return "Summary: FastAPI backend backed by OpenProgram Agent."

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        try:
            ctx_cm = contextlib.nullcontext() if live else fake_runtime_context(call=_fake_call)
            home_cm = contextlib.nullcontext() if live else isolated_home(tmp_root / "home")
            with home_cm, ctx_cm:
                mod = load_workspace_module(workspace, "web_app.py", "_bench_web_app")
                app = getattr(mod, "app", None)
                if app is None and callable(getattr(mod, "create_app", None)):
                    app = mod.create_app()
                if not isinstance(app, FastAPI):
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message="web_app.py must export a FastAPI instance named 'app' or create_app()",
                    )

                err_cat, info = anyio.run(_exercise_asgi, app)
                if err_cat is not None:
                    return GradeResult(
                        passed=False,
                        category=err_cat,
                        message=info.get("error", "Web backend verification failed"),
                    )

                if not live:
                    if not recorded_calls:
                        return GradeResult(
                            passed=False,
                            category="api_misuse",
                            message="POST /api/ask did not invoke OpenProgram Agent",
                        )
                    if "FastAPI + OpenProgram" not in recorded_calls[0]:
                        return GradeResult(
                            passed=False,
                            category="api_misuse",
                            message="POST /api/ask did not forward context to Agent",
                        )

                return GradeResult(
                    passed=True,
                    category="passed",
                    message="Minimal Web backend + HTML UI passed all checks",
                    details=info,
                )
        except FileNotFoundError as exc:
            return GradeResult(passed=False, category="import_error", message=str(exc))
        except (ImportError, ModuleNotFoundError, SyntaxError, IndentationError) as exc:
            return GradeResult(passed=False, category="import_error", message=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - benchmark grader classifies all failures
            return GradeResult(passed=False, category="runtime_error", message=f"{type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade 05_web_backend workspace.")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    result = grade(args.workspace, live=args.live)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
