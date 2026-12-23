"""Live CoW sandbox & LLM branch rollout executor, PairwiseArena adapter & atomic winner promoter."""
from __future__ import annotations

import base64
import inspect
import logging
import math
from pathlib import Path
import re
import subprocess
from typing import Any, Awaitable, Callable, Literal, Mapping, Sequence

from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.runtime.execution.speculative_search import BranchExecutionResult
from openprogram.runtime.execution.trajectory import redact_secrets
from openprogram.state.secrets.removal import SECRET_ASSIGNMENT_PATTERNS, SECRET_PATTERNS

_log = logging.getLogger(__name__)
_MAX_B64_PATCH_ARG_CHARS = 48 * 1024

_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{12,}|(?:sk|pk)_(?:live|test)_[A-Za-z0-9]{10,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,})\b"
    ),
    re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/=]{16,}\b", re.IGNORECASE),
    re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s:/@]+:[^\s/@]{6,}@"),
)
_DIFF_BLOCK_RE = re.compile(r"```diff\s*\n([\s\S]*?)```", re.IGNORECASE)
_PYTEST_NODE_RE = re.compile(r"^([^\s::]+::[^\s]+)\s+(PASSED|FAILED|ERROR|SKIPPED)\b", re.MULTILINE)
_PYTEST_SUMMARY_RE = re.compile(r"(\d+)\s+passed|(\d+)\s+failed|(\d+)\s+errors?")

ModelCallerFn = Callable[[str, str, float, dict[str, Any]], Awaitable[Mapping[str, Any] | str] | Mapping[str, Any] | str]
SandboxExecFn = Callable[[str, str, str], Awaitable[Mapping[str, Any]] | Mapping[str, Any]]
#: ``(sandbox_id, patch, check, workspace_id)``; ``None`` leaves the patch to a sandbox command.
SandboxPatchFn = Callable[
    [str, str, bool, str], Awaitable[Mapping[str, Any] | None] | Mapping[str, Any] | None
]
SandboxDiffFn = Callable[[str, str], Awaitable[Mapping[str, Any]] | Mapping[str, Any]]
SandboxPromoteFn = Callable[[str, Mapping[str, Any]], Awaitable[Any] | Any]
TaintCheckerFn = Callable[[str, dict[str, Any]], int]


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def git_apply(directory: str | Path, patch: str, check: bool, *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Apply ``patch`` in ``directory``, or with ``check`` only test it, without a shell."""
    return run_git_apply(directory, patch, ["--check" if check else "--whitespace=nowarn"], env=env)


def run_git_apply(
    directory: str | Path, patch: str, options: Sequence[str], *, env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run ``git apply`` with ``options`` in ``directory``, the patch on its standard input.

    Bytes that are no UTF-8 stand in ``patch`` as ``surrogateescape`` decodes them.
    A patch with LF lines that git refuses is tried with the CRLF of its files.
    """
    from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS
    from openprogram.state.files.patch_line_endings import with_crlf_of_files

    def run(text: str) -> subprocess.CompletedProcess:
        return run_with_deadline(
            ["git", *LONG_PATH_OPTIONS, "apply", *options, "-"],
            input=text.encode("utf-8", "surrogateescape"), cwd=str(directory), env=env,
            timeout=30,
        )

    done = run(patch)
    if done.returncode != 0 and (adapted := with_crlf_of_files(patch, directory)) is not None:
        again = run(adapted)
        done = again if again.returncode == 0 else done
    return {"exit_code": done.returncode, "stdout": done.stdout.decode("utf-8", "replace"),
            "stderr": done.stderr.decode("utf-8", "replace")}


async def _patch_sandbox(
    sandbox_id: str,
    patch: str,
    workspace_id: str,
    *,
    check: bool = False,
    exec_fn: SandboxExecFn,
    patch_fn: SandboxPatchFn | None,
    max_b64_chars: int | None = None,
) -> Mapping[str, Any]:
    """Apply a patch through ``patch_fn``, or with a command the sandbox's shell runs.

    ``max_b64_chars`` refuses a longer patch in that command; ``patch_fn`` has no such limit.
    """
    if patch_fn is not None:
        result = await _maybe_await(patch_fn(sandbox_id, patch, check, workspace_id))
        if result is not None:
            return result
    b64 = base64.b64encode(patch.encode("utf-8", "surrogateescape")).decode("ascii")
    if max_b64_chars is not None and len(b64) > max_b64_chars:
        return {"exit_code": 1, "stdout": "", "stderr": "patch is too long for a command line"}
    command = (
        "python3 -c 'import base64,subprocess,sys;"
        f'data=base64.b64decode("{b64}");'
        f'p=subprocess.run(["git","apply","{"--check" if check else "--whitespace=nowarn"}","-"],input=data);'
        "sys.exit(p.returncode)'"
    )
    return await _maybe_await(exec_fn(sandbox_id, command, workspace_id))


def _extract_patch(text: str, explicit_patch: Any) -> str:
    if isinstance(explicit_patch, str) and explicit_patch.strip():
        return explicit_patch
    match = _DIFF_BLOCK_RE.search(text or "")
    if match:
        return match.group(1).strip() + "\n"
    stripped = (text or "").lstrip()
    if stripped.startswith("--- ") and "\n+++ " in stripped and "\n@@ " in stripped:
        return stripped if stripped.endswith("\n") else f"{stripped}\n"
    return ""


def _parse_test_output(stdout: str, stderr: str, exit_code: int) -> tuple[dict[str, bool], bool, float]:
    combined = f"{stdout or ''}\n{stderr or ''}"
    per_test: dict[str, bool] = {}
    for m in _PYTEST_NODE_RE.finditer(combined):
        node, status = m.group(1), m.group(2)
        if status == "PASSED":
            per_test[node] = True
        elif status in {"FAILED", "ERROR"}:
            per_test[node] = False
    if per_test:
        passed_cnt = sum(1 for v in per_test.values() if v)
        rate = passed_cnt / float(len(per_test))
        all_ok = int(exit_code) == 0 and passed_cnt == len(per_test)
        return per_test, all_ok, round(rate if not all_ok else max(0.85, rate), 4)

    passed_sum = 0
    failed_sum = 0
    for m in _PYTEST_SUMMARY_RE.finditer(combined):
        if m.group(1):
            passed_sum += int(m.group(1))
        if m.group(2):
            failed_sum += int(m.group(2))
        if m.group(3):
            failed_sum += int(m.group(3))
    ok = int(exit_code) == 0 and failed_sum == 0
    total = passed_sum + failed_sum
    if total > 0:
        score = round(passed_sum / float(total), 4)
        return {"suite::summary": ok}, ok, score
    return {"command::exit_0": int(exit_code) == 0}, int(exit_code) == 0, (0.9 if int(exit_code) == 0 else 0.15)


def _count_secret_taints(text: str, *, workspace_id: str = "default") -> int:
    raw = text or ""
    if not raw:
        return 0
    hits = 0
    for pat in (*_SECRET_PATTERNS, *SECRET_PATTERNS, *SECRET_ASSIGNMENT_PATTERNS):
        hits += len(pat.findall(raw))
    try:
        from openprogram.state.safeguards import dlp as _dlp

        engine = getattr(_dlp, "_DEFAULT_DLP_ENGINE", None)
        if engine is not None:
            dec = engine.inspect_text(
                raw,
                direction="output",
                tool_name="speculative_executor",
                workspace_id=workspace_id,
                record_audit=False,
            )
            hits += len(getattr(dec, "findings", ()) or ())
    except Exception:
        _log.debug("speculative executor dlp taint inspection unavailable", exc_info=True)
    return hits


def _confine_verify_paths(
    paths: Sequence[Any],
    *,
    root: Path | None,
) -> list[str]:
    if root is None:
        return []
    base = root.resolve()
    confined: list[str] = []
    for raw in paths:
        s = str(raw or "").strip()
        if not s or "\x00" in s:
            continue
        p = Path(s)
        cand = p.resolve() if p.is_absolute() else (base / p).resolve()
        try:
            cand.relative_to(base)
        except ValueError:
            _log.warning("speculative verify path rejected outside workspace root: %s", s)
            continue
        confined.append(str(cand))
    return confined


async def _default_catalog_model_call(
    model_id: str,
    prompt: str,
    temperature: float,
    ctx: dict[str, Any],
) -> dict[str, Any]:
    from openprogram.models.providers.catalog.models import find_model_ref, get_models
    from openprogram.models.providers.streaming.stream import complete_simple
    from openprogram.models.providers.types import Context, SimpleStreamOptions, TextContent, UserMessage

    model = find_model_ref(model_id)
    if model is None:
        all_models = get_models()
        model = next((m for m in all_models if m.id == model_id), None)
    if model is None:
        raise LookupError(f"model {model_id!r} not in provider catalog")

    sys_prompt = str(ctx.get("system_prompt") or "") or None
    llm_ctx = Context(
        system_prompt=sys_prompt,
        messages=[UserMessage(content=prompt, timestamp=0)],
    )
    opts = SimpleStreamOptions(
        temperature=temperature,
        workspace_id=str(ctx.get("workspace_id") or "default"),
    )
    reply = await complete_simple(model, llm_ctx, opts)
    text = "\n".join(b.text for b in (reply.content or ()) if isinstance(b, TextContent))
    cost_obj = getattr(getattr(reply, "usage", None), "cost", None)
    cost = float(getattr(cost_obj, "total", 0.0) or 0.0)
    return {
        "output_text": text,
        "cost_usd": cost,
        "tokens_in": int(getattr(getattr(reply, "usage", None), "input", 0) or 0),
        "tokens_out": int(getattr(getattr(reply, "usage", None), "output", 0) or 0),
    }


def _build_branch_prompt(ctx: dict[str, Any]) -> str:
    prompt = str(ctx.get("prompt") or "")
    parent_out = str(ctx.get("parent_output") or "").strip()
    depth = int(ctx.get("depth") or 0)
    if depth > 0 and parent_out:
        return (
            f"{prompt}\n\n"
            f"Refine and verify this prior branch draft (depth {depth - 1}):\n"
            f"{parent_out[:8192]}"
        )
    return prompt


class SpeculativeAgentExecutor:
    """Real speculative rollout executor binding model generation, sandbox tests, verifiers & taint checks."""

    def __init__(
        self,
        *,
        model_caller: ModelCallerFn | None = None,
        sandbox_exec_fn: SandboxExecFn | None = None,
        sandbox_patch_fn: SandboxPatchFn | None = None,
        sandbox_diff_fn: SandboxDiffFn | None = None,
        test_command: str | None = None,
        verify_paths: Sequence[str] = (),
        workspace_root: str | Path | None = None,
        system_prompt: str = "",
        execution_mode: Literal["auto", "live", "dry_run"] = "auto",
        allow_patch_apply: bool = True,
        taint_checker: TaintCheckerFn | None = None,
    ) -> None:
        self.model_caller = model_caller
        self.sandbox_exec_fn = sandbox_exec_fn
        self.sandbox_patch_fn = sandbox_patch_fn
        self.sandbox_diff_fn = sandbox_diff_fn
        self.test_command = test_command
        self.verify_paths = tuple(str(p) for p in verify_paths if str(p).strip())
        self.workspace_root = Path(workspace_root).resolve() if workspace_root is not None else None
        self.system_prompt = system_prompt
        self.execution_mode = execution_mode
        self.allow_patch_apply = allow_patch_apply
        self.taint_checker = taint_checker

    async def __call__(self, ctx: dict[str, Any]) -> BranchExecutionResult:
        model_id = str(ctx.get("model_id") or "default")
        temp = float(ctx.get("temperature") or 0.7)
        depth = int(ctx.get("depth") or 0)
        workspace_id = str(ctx.get("workspace_id") or "default")
        sandbox_id = str(ctx.get("sandbox_id") or "") or None
        branch_prompt = _build_branch_prompt(ctx)

        if self.execution_mode == "dry_run":
            parent_out = str(ctx.get("parent_output") or "")
            prefix = f"{parent_out}\n" if parent_out else ""
            out = f"{prefix}[{model_id}@T={temp:.2f}:d={depth}] {ctx.get('prompt', '')}"
            return BranchExecutionResult(
                output_text=out,
                verifier_passed=True,
                verifier_score=round(max(0.5, min(0.95, 0.85 - abs(temp - 0.5) * 0.2)), 4),
                taint_violations=0,
                diff_lines_changed=max(1, len(out) // 32),
                impact_files_count=1,
                cost_usd=0.01,
                metadata={"execution_mode": "dry_run"},
            )

        call_ctx = {**ctx, "system_prompt": self.system_prompt}
        raw_reply: Any = None
        fallback_used = False
        caller = self.model_caller or _default_catalog_model_call
        try:
            raw_reply = await _maybe_await(caller(model_id, branch_prompt, temp, call_ctx))
        except Exception as exc:
            if self.execution_mode == "live" and self.sandbox_exec_fn is None:
                raise RuntimeError(f"live speculative branch execution failed for {model_id!r}: {exc}") from exc
            if self.model_caller is not None:
                return BranchExecutionResult(
                    output_text=f"error: {type(exc).__name__}: {exc}",
                    verifier_passed=False,
                    verifier_score=0.0,
                    irrecoverable_error=f"model_error:{type(exc).__name__}",
                    cost_usd=0.0,
                    metadata={"execution_mode": self.execution_mode},
                )
            fallback_used = True
            parent_out = str(ctx.get("parent_output") or "")
            prefix = f"{parent_out}\n" if parent_out else ""
            raw_reply = {
                "output_text": f"{prefix}[{model_id}@T={temp:.2f}:d={depth}] {ctx.get('prompt', '')}",
                "cost_usd": 0.01,
            }

        if isinstance(raw_reply, Mapping):
            output_text = str(raw_reply.get("output_text") or raw_reply.get("text") or "")
            cost_usd = max(0.0, float(raw_reply.get("cost_usd") or 0.0))
            explicit_patch = raw_reply.get("patch") or raw_reply.get("diff")
            raw_steps = list(raw_reply.get("trajectory_steps") or ())
            raw_files = list(raw_reply.get("edited_files") or ())
            irrec_err = raw_reply.get("irrecoverable_error")
            explicit_cp = raw_reply.get("checkpoint_id")
        else:
            output_text = str(raw_reply or "")
            cost_usd = 0.0
            explicit_patch = None
            raw_steps = []
            raw_files = []
            irrec_err = None
            explicit_cp = None

        patch_text = _extract_patch(output_text, explicit_patch)
        test_results: dict[str, bool] = {}
        verifier_scores: list[float] = []
        verifier_passed = True if output_text.strip() else False
        diff_lines = len([ln for ln in patch_text.splitlines() if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))])
        impact_files = len({ln[6:].strip() for ln in patch_text.splitlines() if ln.startswith("+++ b/")})
        exec_stdout = ""

        # Apply patch safely inside forked branch sandbox and run tests/diff inspection
        if sandbox_id and self.sandbox_exec_fn is not None:
            if patch_text and self.allow_patch_apply:
                apply_res = await _patch_sandbox(
                    sandbox_id, patch_text, workspace_id,
                    exec_fn=self.sandbox_exec_fn, patch_fn=self.sandbox_patch_fn,
                    max_b64_chars=_MAX_B64_PATCH_ARG_CHARS,
                )
                if int(apply_res.get("exit_code") or 0) != 0:
                    verifier_passed = False
                    test_results["patch::git_apply"] = False
                    verifier_scores.append(0.1)
                else:
                    test_results["patch::git_apply"] = True

            if self.test_command:
                t_res = await _maybe_await(self.sandbox_exec_fn(sandbox_id, self.test_command, workspace_id))
                exec_stdout = str(t_res.get("stdout") or "")
                parsed_tests, t_ok, t_score = _parse_test_output(
                    exec_stdout,
                    str(t_res.get("stderr") or ""),
                    int(t_res.get("exit_code") if t_res.get("exit_code") is not None else 1),
                )
                test_results.update(parsed_tests)
                verifier_passed = verifier_passed and t_ok
                verifier_scores.append(t_score)

            if self.sandbox_diff_fn is not None:
                d_res = await _maybe_await(self.sandbox_diff_fn(sandbox_id, workspace_id))
                if isinstance(d_res, Mapping):
                    if d_res.get("diff_text") and not patch_text:
                        patch_text = str(d_res["diff_text"])
                    if d_res.get("lines_changed") is not None:
                        diff_lines = max(0, int(d_res["lines_changed"]))
                    if d_res.get("files_changed") is not None:
                        impact_files = max(0, int(d_res["files_changed"]))

        # Mechanical AST/JSON/TOML verifiers across workspace/branch edited files.
        # Model-supplied ``raw_files`` must be confined inside ``workspace_root`` to prevent
        # probing host files outside the workspace.
        confined_raw = _confine_verify_paths(
            raw_files,
            root=self.workspace_root if self.workspace_root is not None else (None if sandbox_id else Path.cwd()),
        )
        all_verify_paths = list(dict.fromkeys([*self.verify_paths, *confined_raw]))
        if all_verify_paths:
            from openprogram.runtime.verification.gates import PostEditVerifierRegistry

            reports = await PostEditVerifierRegistry(register_builtin=True).verify_paths(all_verify_paths)
            if reports:  # None when no verifier covers these files.
                passed = all(report.passed for report in reports)
                test_results["verifier::mechanical"] = passed
                verifier_passed = verifier_passed and passed
                verifier_scores.append(0.92 if passed else 0.15)

        taint_count = _count_secret_taints(
            f"{output_text}\n{patch_text}\n{exec_stdout}",
            workspace_id=workspace_id,
        )
        if self.taint_checker is not None:
            taint_count += max(0, int(self.taint_checker(f"{output_text}\n{patch_text}", call_ctx)))

        if verifier_scores:
            v_score = sum(verifier_scores) / float(len(verifier_scores))
        elif fallback_used:
            v_score = max(0.5, min(0.95, 0.85 - abs(temp - 0.5) * 0.2))
        else:
            v_score = 0.85 if verifier_passed else 0.15
        if not math.isfinite(v_score):
            v_score = 0.0

        scrubbed_steps = [redact_secrets(dict(s)) for s in raw_steps if isinstance(s, Mapping)]
        return BranchExecutionResult(
            output_text=redact_secrets(output_text),
            verifier_passed=bool(verifier_passed and not irrec_err and taint_count == 0),
            verifier_score=round(max(0.0, min(1.0, v_score)), 4),
            taint_violations=int(taint_count),
            test_results=test_results,
            diff_lines_changed=max(0, diff_lines if diff_lines else (max(1, len(output_text) // 64) if output_text else 0)),
            impact_files_count=max(0, impact_files if impact_files else (1 if output_text else 0)),
            cost_usd=cost_usd,
            irrecoverable_error=str(irrec_err) if irrec_err else None,
            checkpoint_id=str(explicit_cp) if explicit_cp else None,
            metadata={
                "execution_mode": "dry_run" if fallback_used else self.execution_mode,
                "diff_text": redact_secrets(patch_text) if patch_text else "",
                "trajectory_steps": scrubbed_steps,
                "verify_paths": all_verify_paths,
            },
        )


def build_sandbox_winner_promoter(
    *,
    sandbox_exec_fn: SandboxExecFn | None = None,
    sandbox_patch_fn: SandboxPatchFn | None = None,
    sandbox_promote_fn: SandboxPromoteFn | None = None,
) -> Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]:
    """Promote the winning untainted speculative branch patch or snapshot back to base sandbox."""

    async def _promote(run: dict[str, Any], branch: dict[str, Any]) -> dict[str, Any]:
        if int(branch.get("taint_violations") or 0) > 0:
            raise ValueError("cannot promote tainted branch")
        cfg = run.get("config") or {}
        base_sbx = str(cfg.get("base_sandbox_id") or "")
        ws = str(run.get("workspace_id") or "default")
        if sandbox_promote_fn is not None:
            res = await _maybe_await(sandbox_promote_fn(base_sbx, branch))
            return {"promoted": True, "mode": "custom", "result": res}
        vrep = branch.get("verifier_report") or {}
        meta = vrep.get("metadata") if isinstance(vrep, Mapping) else {}
        diff_text = str(meta.get("diff_text") or "") if isinstance(meta, Mapping) else ""
        if base_sbx and diff_text and sandbox_exec_fn is not None:
            fns = {"exec_fn": sandbox_exec_fn, "patch_fn": sandbox_patch_fn}
            chk = await _patch_sandbox(base_sbx, diff_text, ws, check=True, **fns)
            if int(chk.get("exit_code") or 0) != 0:
                raise ValueError(f"winning diff conflict against base sandbox {base_sbx!r}")
            app = await _patch_sandbox(base_sbx, diff_text, ws, **fns)
            if int(app.get("exit_code") or 0) != 0:
                raise ValueError(f"winning diff apply failed on base sandbox {base_sbx!r}")
            return {"promoted": True, "mode": "git_apply", "base_sandbox_id": base_sbx}
        return {"promoted": True, "mode": "record_only", "branch_id": branch.get("branch_id")}

    return _promote


__all__ = [
    "SpeculativeAgentExecutor",
    "build_sandbox_winner_promoter",
    "git_apply",
    "run_git_apply",
]
