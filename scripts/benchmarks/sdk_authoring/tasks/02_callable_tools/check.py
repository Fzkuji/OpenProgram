"""Deterministic grader for Task 02 (02_callable_tools)."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from openprogram.models.providers.types import ToolCall

from scripts.benchmarks.sdk_authoring.fake_model import (
    fake_runtime_context,
    isolated_home,
    load_workspace_module,
    make_text_message,
    make_tool_events,
)
from scripts.benchmarks.sdk_authoring.models import GradeResult

from openprogram.models.providers.types import (
    EventDone,
    EventStart,
    EventTextEnd,
    EventTextStart,
)


def _extract_tool_results(messages: list[Any]) -> list[tuple[str, str, bool]]:
    found: list[tuple[str, str, bool]] = []
    for msg in messages or []:
        if getattr(msg, "role", None) != "toolResult":
            continue
        call_id = str(getattr(msg, "tool_call_id", "") or "")
        is_error = bool(getattr(msg, "is_error", False))
        parts = []
        for part in getattr(msg, "content", None) or []:
            text = getattr(part, "text", None)
            if text is not None:
                parts.append(str(text))
        found.append((call_id, "".join(parts), is_error))
    return found


def grade(workspace: Path, *, live: bool = False) -> GradeResult:
    """Grade ``calc_agent.py`` inside ``workspace``."""
    workspace = workspace.resolve()
    state: dict[str, Any] = {
        "turn": 0,
        "seen_tools": [],
        "tool_schemas": {},
        "tool_results": [],
        "failure": None,
    }

    async def _tool_loop_stream_fn(model, context, options=None):
        state["turn"] += 1
        tools = list(getattr(context, "tools", None) or ())
        tool_names = [getattr(t, "name", "") for t in tools]
        if state["turn"] == 1:
            state["seen_tools"] = tool_names
            for t in tools:
                state["tool_schemas"][getattr(t, "name", "")] = dict(
                    getattr(t, "parameters", None) or {}
                )
            if "lookup_rate" not in tool_names or "compute_total" not in tool_names:
                state["failure"] = (
                    "api_misuse",
                    f"Agent tools must include lookup_rate and compute_total; got {tool_names}",
                )
                msg = make_text_message("missing tools")
                yield EventStart(partial=msg)
                yield EventTextStart(content_index=0, partial=msg)
                yield EventTextEnd(content_index=0, content="missing tools", partial=msg)
                yield EventDone(reason="stop", message=msg)
                return

            tc1 = ToolCall(id="tc1", name="lookup_rate", arguments={"currency": "EUR"})
            for ev in make_tool_events([tc1]):
                yield ev
            return

        if state["turn"] == 2:
            results = _extract_tool_results(getattr(context, "messages", []) or [])
            state["tool_results"] = results
            if not any(cid == "tc1" and "0.92" in text and not err for cid, text, err in results):
                state["failure"] = (
                    "runtime_error",
                    f"lookup_rate('EUR') did not return 0.92 cleanly: {results!r}",
                )
                msg = make_text_message("tool 1 failed")
                yield EventStart(partial=msg)
                yield EventTextStart(content_index=0, partial=msg)
                yield EventTextEnd(content_index=0, content="tool 1 failed", partial=msg)
                yield EventDone(reason="stop", message=msg)
                return

            tc2 = ToolCall(
                id="tc2",
                name="compute_total",
                arguments={"amount": 100.0, "rate": 0.92, "tax_pct": 10.0},
            )
            for ev in make_tool_events([tc2]):
                yield ev
            return

        results = _extract_tool_results(getattr(context, "messages", []) or [])
        state["tool_results"] = results
        if not any(cid == "tc2" and "101.2" in text and not err for cid, text, err in results):
            state["failure"] = (
                "runtime_error",
                f"compute_total(100.0, 0.92, 10.0) did not return 101.2 cleanly: {results!r}",
            )
            reply = "tool 2 failed"
        else:
            reply = "Total is 101.2 EUR."
        msg = make_text_message(reply)
        yield EventStart(partial=msg)
        yield EventTextStart(content_index=0, partial=msg)
        yield EventTextEnd(content_index=0, content=reply, partial=msg)
        yield EventDone(reason="stop", message=msg)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        try:
            ctx_cm = (
                contextlib.nullcontext()
                if live
                else fake_runtime_context(
                    stream_fn=_tool_loop_stream_fn,
                )
            )
            home_cm = contextlib.nullcontext() if live else isolated_home(tmp_root / "home")
            with home_cm, ctx_cm:
                mod = load_workspace_module(workspace, "calc_agent.py", "_bench_calc_agent")
                answer_fn = getattr(mod, "answer_query", None)
                main_fn = getattr(mod, "main", None)
                if not callable(answer_fn) and not callable(main_fn):
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message="calc_agent.py must define answer_query(question) and/or main(argv)",
                    )

                prompt = "Convert 100 USD to EUR with 10% tax using lookup_rate and compute_total."
                if callable(answer_fn):
                    reply = str(answer_fn(prompt))
                else:
                    out = io.StringIO()
                    err = io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        code = main_fn(["--query", prompt])
                    if code != 0:
                        return GradeResult(
                            passed=False,
                            category="runtime_error",
                            message=f"main exited with {code}: {err.getvalue().strip()}",
                        )
                    reply = out.getvalue()

                if state["failure"] is not None:
                    cat, msg = state["failure"]
                    return GradeResult(passed=False, category=cat, message=msg)

                if not live:
                    lookup_props = (state["tool_schemas"].get("lookup_rate") or {}).get("properties", {})
                    compute_props = (state["tool_schemas"].get("compute_total") or {}).get("properties", {})
                    if "currency" not in lookup_props:
                        return GradeResult(
                            passed=False,
                            category="api_misuse",
                            message=f"lookup_rate schema missing 'currency': {lookup_props}",
                        )
                    for p in ("amount", "rate", "tax_pct"):
                        if p not in compute_props:
                            return GradeResult(
                                passed=False,
                                category="api_misuse",
                                message=f"compute_total schema missing {p!r}: {compute_props}",
                            )

                if "101.2" not in reply:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"Expected '101.2' in reply, got: {reply!r}",
                    )

                if callable(main_fn):
                    state["turn"] = 0
                    out = io.StringIO()
                    err = io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        try:
                            code = main_fn(["--query", prompt])
                        except SystemExit as exc:
                            code = int(exc.code) if isinstance(exc.code, int) else 1
                    if code != 0 or "101.2" not in out.getvalue():
                        return GradeResult(
                            passed=False,
                            category="runtime_error",
                            message=f"CLI main failed (code={code}): {out.getvalue()!r} {err.getvalue()!r}",
                        )

                return GradeResult(
                    passed=True,
                    category="passed",
                    message="Plain callable tools executed via Agent tool loop",
                    details={"tools": state["seen_tools"], "reply": reply.strip()},
                )
        except FileNotFoundError as exc:
            return GradeResult(passed=False, category="import_error", message=str(exc))
        except (ImportError, ModuleNotFoundError, SyntaxError, IndentationError) as exc:
            return GradeResult(passed=False, category="import_error", message=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - benchmark grader classifies all failures
            return GradeResult(passed=False, category="runtime_error", message=f"{type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade 02_callable_tools workspace.")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    result = grade(args.workspace, live=args.live)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
