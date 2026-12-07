"""Deterministic grader for Task 03 (03_streaming_cli)."""
from __future__ import annotations

import argparse
import contextlib
import json
from pathlib import Path
import sys
import tempfile

from scripts.benchmarks.sdk_authoring.fake_model import (
    RecordingTextIO,
    fake_runtime_context,
    isolated_home,
    load_workspace_module,
    make_streaming_text_fn,
)
from scripts.benchmarks.sdk_authoring.models import GradeResult


def grade(workspace: Path, *, live: bool = False) -> GradeResult:
    """Grade ``stream_cli.py`` inside ``workspace``."""
    workspace = workspace.resolve()
    expected_chunks = ["Hello ", "streaming ", "world!"]
    expected_full = "".join(expected_chunks)
    timeline: list[tuple[str, str]] = []

    def _on_delta(chunk: str) -> None:
        timeline.append(("delta", chunk))

    def _on_write(text: str) -> None:
        timeline.append(("write", text))

    stream_fn = make_streaming_text_fn(expected_chunks, on_delta_emitted=_on_delta)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        try:
            ctx_cm = contextlib.nullcontext() if live else fake_runtime_context(stream_fn=stream_fn)
            home_cm = contextlib.nullcontext() if live else isolated_home(tmp_root / "home")
            with home_cm, ctx_cm:
                mod = load_workspace_module(workspace, "stream_cli.py", "_bench_stream_cli")
                main_fn = getattr(mod, "main", None)
                if not callable(main_fn):
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message="stream_cli.py must define main(argv=None) -> int",
                    )

                recorder = RecordingTextIO(on_write=_on_write)
                err = RecordingTextIO()
                with contextlib.redirect_stdout(recorder), contextlib.redirect_stderr(err):
                    try:
                        code = main_fn(["--prompt", "Say hello streaming"])
                    except SystemExit as exc:
                        code = int(exc.code) if isinstance(exc.code, int) else 1

                if code != 0:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"main exited with {code}: {err.getvalue().strip()}",
                    )

                output = recorder.getvalue()
                if live:
                    if not output.strip():
                        return GradeResult(
                            passed=False,
                            category="runtime_error",
                            message="Live streaming output was empty",
                        )
                    return GradeResult(
                        passed=True,
                        category="passed",
                        message="Live streaming CLI succeeded",
                        details={"chunks": len(recorder.chunks)},
                    )

                if expected_full not in output:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"Expected {expected_full!r} in stdout, got {output!r}",
                    )
                if output.count(expected_full) > 1:
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message="Streamed reply was printed twice (both in on_stream and after return)",
                    )

                # Verify incremental delta writes: on_stream= must write individual
                # text deltas rather than printing the full reply once after return.
                non_newline_chunks = [c for c in recorder.chunks if c.strip("\r\n")]
                if len(non_newline_chunks) < 2 or not all(
                    chunk in non_newline_chunks for chunk in expected_chunks
                ):
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message=(
                            "Output was buffered until completion instead of streamed "
                            f"via on_stream= (chunks={recorder.chunks!r})"
                        ),
                    )

                return GradeResult(
                    passed=True,
                    category="passed",
                    message="Streaming CLI emitted incremental deltas via on_stream=",
                    details={"chunks": recorder.chunks},
                )
        except FileNotFoundError as exc:
            return GradeResult(passed=False, category="import_error", message=str(exc))
        except (ImportError, ModuleNotFoundError, SyntaxError, IndentationError) as exc:
            return GradeResult(passed=False, category="import_error", message=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - benchmark grader classifies all failures
            return GradeResult(passed=False, category="runtime_error", message=f"{type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade 03_streaming_cli workspace.")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    result = grade(args.workspace, live=args.live)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
