"""Autonomous CI failure, flaky-quarantine & PR review comment solver for Forge Plane."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
import inspect
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
from typing import Any, Callable, Mapping, Sequence

from openprogram.host._platform.environment import windows_system_environment
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.runtime.execution.speculative_agent_executor import (
    _count_secret_taints,
    _extract_patch,
)
from openprogram.runtime.execution.speculative_search import SpeculativeSearchOrchestrator
from openprogram.runtime.execution.trajectory import redact_secrets
from openprogram.runtime.verification.gates import verify_repo_for_pr
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS
from openprogram.state.files.patch_line_endings import with_crlf_of_files

_log = logging.getLogger(__name__)
_PYTEST_NODE_RE = re.compile(r"([A-Za-z0-9_./-]+::[A-Za-z0-9_.\[\]-]+)")
_DEFAULT_RUNNER_LOCK = threading.Lock()
_DEFAULT_REPAIR_RUNNER: Callable[..., Any] | None = None
_FORBIDDEN_REF_CHARS_RE = re.compile(r"[\x00-\x1f\x7f ~^:?*\[\\]")


def _is_safe_git_ref(ref: str) -> bool:
    clean = str(ref or "").strip()
    return bool(
        clean
        and not clean.startswith("-")
        and not clean.startswith("/")
        and not clean.endswith("/")
        and not clean.endswith(".lock")
        and ".." not in clean
        and "//" not in clean
        and "@{" not in clean
        and _FORBIDDEN_REF_CHARS_RE.search(clean) is None
    )


_DISALLOWED_DIFF_MODES = (
    "GIT binary patch",
    "new file mode 120000",
    "old mode 120000",
    "new mode 120000",
    "deleted file mode 120000",
    "new file mode 160000",
    "old mode 160000",
    "new mode 160000",
)


def _record_validated_diff_path(
    raw: str,
    *,
    repo_dir: Path | None,
    seen: set[str],
    paths: list[str],
) -> None:
    if (
        not raw
        or raw.startswith('"')
        or raw.endswith('"')
        or "\x00" in raw
        or "\\" in raw
        or raw.startswith("/")
    ):
        raise ValueError(f"invalid diff target path: {raw!r}")
    parts = Path(raw).parts
    if any(p in {"", ".", ".."} or p.lower() == ".git" for p in parts):
        raise ValueError(f"unsafe diff target path: {raw!r}")
    if repo_dir is not None:
        root = repo_dir.resolve()
        cur = repo_dir
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"symlink in diff target path: {raw!r}")
        try:
            (repo_dir / raw).resolve().relative_to(root)
        except ValueError as exc:
            raise ValueError(f"diff target escapes repository root: {raw!r}") from exc
    norm = Path(*parts).as_posix()
    if norm not in seen:
        seen.add(norm)
        paths.append(norm)


def _validate_unified_diff_paths(diff_text: str, *, repo_dir: Path | None = None) -> list[str]:
    """Extract and validate relative file paths from a unified diff (no symlinks, binary, or escapes)."""
    paths: list[str] = []
    seen: set[str] = set()
    for line in (diff_text or "").splitlines():
        if any(line.startswith(prefix) for prefix in _DISALLOWED_DIFF_MODES):
            raise ValueError(f"unsupported diff mode or binary patch: {line!r}")
        if line.startswith("diff --git "):
            tokens = line[len("diff --git "):].strip().split()
            if len(tokens) != 2 or not tokens[0].startswith("a/") or not tokens[1].startswith("b/"):
                raise ValueError(f"malformed diff header: {line!r}")
            _record_validated_diff_path(tokens[0][2:], repo_dir=repo_dir, seen=seen, paths=paths)
            _record_validated_diff_path(tokens[1][2:], repo_dir=repo_dir, seen=seen, paths=paths)
            continue
        for pfx in ("rename from ", "rename to ", "copy from ", "copy to "):
            if line.startswith(pfx):
                raw_mv = line[len(pfx):].strip()
                _record_validated_diff_path(raw_mv, repo_dir=repo_dir, seen=seen, paths=paths)
                break
        if not (line.startswith("--- ") or line.startswith("+++ ")):
            continue
        raw = line[4:].split("\t", 1)[0].strip()
        if not raw or raw == "/dev/null":
            continue
        if line.startswith("--- ") and raw.startswith("a/"):
            raw = raw[2:]
        elif line.startswith("+++ ") and raw.startswith("b/"):
            raw = raw[2:]
        _record_validated_diff_path(raw, repo_dir=repo_dir, seen=seen, paths=paths)
    return paths


def _extract_diff_and_meta(raw: Any) -> tuple[str, str, str, str, float, dict[str, Any]]:
    """Normalize arbitrary model caller output into patch text and structured metadata."""
    if isinstance(raw, ForgeRepairResult):
        return (
            raw.diff_text,
            raw.summary,
            raw.review_reply,
            raw.commit_message,
            float(raw.cost_usd),
            dict(raw.metadata),
        )
    if isinstance(raw, Mapping):
        text_hint = str(raw.get("text") or raw.get("output_text") or raw.get("content") or "")
        explicit = raw.get("diff_text") if isinstance(raw.get("diff_text"), str) else raw.get("patch")
        diff_text = _extract_patch(text_hint, explicit)
        summary = str(raw.get("summary") or ("Applied autonomous repair" if diff_text else text_hint or "Prepared response"))
        reply = str(raw.get("review_reply") or summary)
        commit_msg = str(raw.get("commit_message") or "")
        cost_usd = max(0.0, float(raw.get("cost_usd") or 0.0))
        meta = dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), Mapping) else {}
        return diff_text, summary, reply, commit_msg, cost_usd, meta
    text = str(raw or "")
    diff_text = _extract_patch(text, None)
    summary = "Applied autonomous repair" if diff_text else (text or "Prepared response")
    return diff_text, summary, summary, "", 0.0, {}


@dataclass(frozen=True)
class ForgeRepairRequest:
    """Normalized CI failure, review comment, or issue payload handed to :class:`ForgeSolver`."""

    workspace_id: str = "default"
    repo_full_name: str = ""
    repo_path: str = ""
    branch: str = ""
    base_branch: str = "main"
    pr_number: int | None = None
    attempt: int = 0
    failed_checks: tuple[dict[str, Any], ...] = ()
    pr_issues: tuple[dict[str, Any], ...] = ()
    review_comment: str = ""
    issue_context: str = ""
    sandbox_id: str | None = None
    max_cost_usd: float = 2.0
    use_speculative: bool = False
    n_branches: int = 2
    candidate_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class ForgeRepairResult:
    """Outcome of a bounded autonomous repair or review response."""

    healed: bool
    summary: str
    cost_usd: float = 0.0
    diff_text: str = ""
    taint_violations: int = 0
    ignored_flaky: tuple[str, ...] = ()
    verification_passed: bool = False
    commit_message: str = ""
    review_reply: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_quarantine_store(quarantine_store: Any = None) -> Any | None:
    if quarantine_store is not None:
        return quarantine_store
    try:
        from openprogram.state import test_quarantine
        from openprogram.state.paths import get_state_dir
        from openprogram.state.relational import configured_relational_dialect

        has_db = (
            getattr(test_quarantine, "_DEFAULT_QUAR_STORE", None) is not None
            or (get_state_dir() / "evals" / "test_quarantine.sqlite").exists()
            or configured_relational_dialect() == "postgres"
        )
        if has_db:
            return test_quarantine.get_flaky_test_quarantine_store()
    except Exception:
        _log.debug("quarantine store lookup skipped", exc_info=True)
    return None


def filter_quarantined_ci_failures(
    failed_checks: Sequence[Mapping[str, Any]],
    *,
    workspace_id: str = "default",
    quarantine_store: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separate actionable CI failures from known quarantined flaky tests."""
    qstore = _resolve_quarantine_store(quarantine_store)
    actionable: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []

    for check in failed_checks:
        cdict = dict(check)
        if qstore is None:
            actionable.append(cdict)
            continue
        name = str(cdict.get("name") or "").strip()
        excerpt = f"{cdict.get('summary') or ''}\n{cdict.get('log_excerpt') or ''}"
        node_ids = _PYTEST_NODE_RE.findall(excerpt)
        matched_q: list[str] = []
        if name:
            try:
                if qstore.is_quarantined(name, workspace_id=workspace_id):
                    matched_q.append(name)
            except Exception:
                _log.debug("quarantine check lookup failed for %s", name, exc_info=True)
        if not matched_q and node_ids:
            all_q = True
            for nid in node_ids:
                try:
                    if qstore.is_quarantined(nid, workspace_id=workspace_id):
                        matched_q.append(nid)
                    else:
                        all_q = False
                        break
                except Exception:
                    all_q = False
                    break
            if not all_q:
                matched_q = []
        if matched_q:
            cdict["quarantined_matches"] = matched_q
            quarantined.append(cdict)
        else:
            actionable.append(cdict)
    return actionable, quarantined


def _build_repair_prompt(req: ForgeRepairRequest, actionable_checks: Sequence[Mapping[str, Any]]) -> str:
    parts: list[str] = [
        f"Repository: {req.repo_full_name or req.repo_path} (branch={req.branch} base={req.base_branch})",
    ]
    if req.pr_number is not None:
        parts.append(f"PR #{req.pr_number} (repair attempt {req.attempt + 1})")
    if req.issue_context:
        parts.append(f"Issue Context:\n{redact_secrets(req.issue_context)[:4096]}")
    if req.review_comment:
        parts.append(f"Reviewer Request:\n{redact_secrets(req.review_comment)[:4096]}")
    if req.pr_issues:
        parts.append("Local PR Gate Failures:")
        for issue in req.pr_issues[:10]:
            parts.append(f"- {redact_secrets(str(issue))[:512]}")
    if actionable_checks:
        parts.append("Failing CI Checks:")
        for chk in actionable_checks[:10]:
            name = str(chk.get("name") or "check")
            concl = str(chk.get("conclusion") or "failure")
            excerpt = redact_secrets(str(chk.get("log_excerpt") or chk.get("summary") or ""))[:4096]
            parts.append(f"### {name} ({concl})\n{excerpt}")
    return "\n".join(parts)


def _run_coro_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class DefaultForgeRepairRunner:
    """Bounded local-git repair runner invoking an LLM caller with path, secret-taint & rollback guards."""

    def __init__(
        self,
        model_caller: Callable[..., Any] | None = None,
        *,
        auto_commit: bool = True,
        max_context_bytes: int = 8192,
        git_author_name: str = "OpenProgram Forge",
        git_author_email: str = "forge@openprogram.local",
    ) -> None:
        self._model_caller = model_caller
        self._auto_commit = bool(auto_commit)
        self._max_context_bytes = max(512, int(max_context_bytes))
        self._git_author_name = str(git_author_name or "OpenProgram Forge").strip()
        self._git_author_email = str(git_author_email or "forge@openprogram.local").strip()

    @staticmethod
    def _line_ending_options(repo_dir: Path) -> list[str]:
        """The user's ``core.autocrlf`` as options, on Windows.

        The other commands ignore the user's and the system's configuration,
        where Git for Windows sets it. Without it git would commit the CRLF
        lines it wrote into the checkout itself.
        """
        if os.name != "nt":
            return []
        found = run_with_deadline(["git", "config", "--get", "core.autocrlf"], cwd=str(repo_dir),
                                  text=True, encoding="utf-8", errors="replace", timeout=30.0)
        value = found.stdout.strip().lower()
        return ["-c", f"core.autocrlf={value}"] if value in ("true", "false", "input") else []

    @staticmethod
    def _git(repo_dir: Path, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
            "HOME": "/nonexistent",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
            **windows_system_environment(),
        }
        return run_with_deadline(
            [
                "git",
                *LONG_PATH_OPTIONS,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.symlinks=false",
                "-c",
                "http.followRedirects=false",
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.https.allow=always",
                *DefaultForgeRepairRunner._line_ending_options(repo_dir),
                *args,
            ],
            cwd=str(repo_dir),
            env=env,
            input=input_text,
            encoding="utf-8", errors="replace",
            text=True,
            timeout=30.0,
        )

    def _gather_repo_context(self, repo_dir: Path, base_branch: str) -> str:
        parts: list[str] = []
        st = self._git(repo_dir, "status", "--short")
        if st.returncode == 0 and st.stdout.strip():
            parts.append(f"Git Status:\n{st.stdout.strip()}")
        if _is_safe_git_ref(base_branch):
            diff_stat = self._git(repo_dir, "diff", "--stat", f"{base_branch}...HEAD")
            if diff_stat.returncode == 0 and diff_stat.stdout.strip():
                parts.append(f"Diff vs {base_branch}:\n{diff_stat.stdout.strip()}")
        ctx = "\n\n".join(parts)
        return redact_secrets(ctx)[: self._max_context_bytes] if ctx else ""

    def _rollback_patch(
        self,
        repo_dir: Path,
        diff_text: str,
        changed_files: Sequence[str],
        newly_created: set[str],
    ) -> None:
        rev = self._git(repo_dir, "apply", "-R", "--whitespace=nowarn", "-", input_text=diff_text)
        if rev.returncode != 0:
            tracked = [p for p in changed_files if p not in newly_created]
            if tracked:
                self._git(repo_dir, "checkout", "--", *tracked)
        for rel in newly_created:
            target = (repo_dir / rel).resolve()
            try:
                target.relative_to(repo_dir.resolve())
            except ValueError:
                continue
            if target.exists() and target.is_file():
                target.unlink()

    def __call__(
        self,
        req: ForgeRepairRequest,
        prompt: str,
        *,
        verifier_fn: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    ) -> ForgeRepairResult:
        if self._model_caller is None:
            return ForgeRepairResult(
                healed=False,
                summary="default forge repair runner has no model_caller configured",
                verification_passed=False,
            )

        repo_dir = Path(req.repo_path) if req.repo_path else None
        is_git_repo = bool(repo_dir is not None and repo_dir.is_dir() and (repo_dir / ".git").exists())
        full_prompt = prompt
        if is_git_repo and repo_dir is not None:
            repo_ctx = self._gather_repo_context(repo_dir, req.base_branch)
            if repo_ctx:
                full_prompt = f"{prompt}\n\n{repo_ctx}"

        system_prompt = (
            "You are OpenProgram's autonomous Forge CI repair engineer. "
            "Produce either a minimal, clean unified diff patching only the affected repository files "
            "or a concise technical review response. Never include secrets or credentials."
        )
        raw_out = self._model_caller(system_prompt, full_prompt, req)
        if inspect.isawaitable(raw_out):
            raw_out = _run_coro_sync(raw_out)

        diff_text, summary, reply, commit_msg, cost_usd, meta = _extract_diff_and_meta(raw_out)
        taints = _count_secret_taints(
            f"{summary}\n{diff_text}\n{reply}\n{commit_msg}",
            workspace_id=req.workspace_id,
        )
        if taints > 0:
            return ForgeRepairResult(
                healed=False,
                summary=redact_secrets("Repair blocked: detected potential secret leak(s) before patch apply"),
                cost_usd=cost_usd,
                taint_violations=taints,
                verification_passed=False,
                metadata=meta,
            )

        if diff_text and is_git_repo and repo_dir is not None:
            try:
                changed_files = _validate_unified_diff_paths(diff_text, repo_dir=repo_dir)
            except ValueError as exc:
                return ForgeRepairResult(
                    healed=False,
                    summary=redact_secrets(f"Repair blocked: {exc}"),
                    cost_usd=cost_usd,
                    verification_passed=False,
                )
            if not changed_files:
                return ForgeRepairResult(
                    healed=False,
                    summary="patch contained no valid target file paths",
                    cost_usd=cost_usd,
                    verification_passed=False,
                )
            newly_created = {p for p in changed_files if not (repo_dir / p).exists()}
            patch = diff_text
            chk = self._git(repo_dir, "apply", "--check", "--whitespace=nowarn", "-", input_text=patch)
            if chk.returncode != 0 and (adapted := with_crlf_of_files(patch, repo_dir)) is not None:
                again = self._git(repo_dir, "apply", "--check", "--whitespace=nowarn", "-", input_text=adapted)
                if again.returncode == 0:
                    chk, patch = again, adapted
            if chk.returncode != 0:
                err_txt = redact_secrets(chk.stderr.strip() or chk.stdout.strip() or "git apply --check failed")
                return ForgeRepairResult(
                    healed=False,
                    summary=f"patch failed git apply --check: {err_txt[:512]}",
                    cost_usd=cost_usd,
                    verification_passed=False,
                )
            app = self._git(repo_dir, "apply", "--whitespace=nowarn", "-", input_text=patch)
            if app.returncode != 0:
                err_txt = redact_secrets(app.stderr.strip() or app.stdout.strip() or "git apply failed")
                self._rollback_patch(repo_dir, patch, changed_files, newly_created)
                return ForgeRepairResult(
                    healed=False,
                    summary=f"patch apply failed: {err_txt[:512]}",
                    cost_usd=cost_usd,
                    verification_passed=False,
                )

            if verifier_fn is not None:
                v_rep = verifier_fn(
                    {
                        "repo_path": req.repo_path,
                        "branch": req.branch,
                        "base_branch": req.base_branch,
                    }
                )
            else:
                v_rep = verify_repo_for_pr(req.repo_path, base_branch=req.base_branch)
            ver_passed = bool(v_rep.get("passed", False))
            if not ver_passed:
                self._rollback_patch(repo_dir, patch, changed_files, newly_created)
                return ForgeRepairResult(
                    healed=False,
                    summary="Repair patch reverted after failed verification",
                    cost_usd=cost_usd,
                    diff_text=diff_text,
                    verification_passed=False,
                    metadata={**meta, "reverted": True, "changed_files": changed_files},
                )

            out_meta = {**meta, "changed_files": changed_files}
            eff_msg = redact_secrets(commit_msg or f"fix(forge): {summary}")[:512]
            if self._auto_commit:
                staged = self._git(repo_dir, "add", "--", *changed_files)
                if staged.returncode != 0:
                    self._rollback_patch(repo_dir, patch, changed_files, newly_created)
                    return ForgeRepairResult(
                        healed=False,
                        summary="Repair patch reverted after git add failure",
                        cost_usd=cost_usd,
                        verification_passed=False,
                    )
                committed = self._git(
                    repo_dir,
                    "-c",
                    f"user.name={self._git_author_name}",
                    "-c",
                    f"user.email={self._git_author_email}",
                    "commit",
                    "--no-verify",
                    "-m",
                    eff_msg,
                )
                if committed.returncode != 0:
                    self._rollback_patch(repo_dir, patch, changed_files, newly_created)
                    return ForgeRepairResult(
                        healed=False,
                        summary="Repair patch reverted after git commit failure",
                        cost_usd=cost_usd,
                        verification_passed=False,
                    )
                sha_p = self._git(repo_dir, "rev-parse", "HEAD")
                if sha_p.returncode == 0 and sha_p.stdout.strip():
                    out_meta["commit_sha"] = sha_p.stdout.strip()

            out_meta["already_verified"] = True
            return ForgeRepairResult(
                healed=True,
                summary=redact_secrets(summary)[:4096],
                cost_usd=cost_usd,
                diff_text=diff_text,
                verification_passed=True,
                commit_message=eff_msg,
                review_reply=redact_secrets(reply)[:8192],
                metadata=out_meta,
            )

        if diff_text:
            return ForgeRepairResult(
                healed=False,
                summary=redact_secrets(summary)[:4096] or "non-git workspace cannot apply or verify diff",
                cost_usd=cost_usd,
                diff_text=diff_text,
                verification_passed=False,
                commit_message=redact_secrets(commit_msg)[:512],
                review_reply=redact_secrets(reply)[:8192],
                metadata={**meta, "error": "non_git_workspace_cannot_apply_or_verify_diff"},
            )

        return ForgeRepairResult(
            healed=True,
            summary=redact_secrets(summary)[:4096],
            cost_usd=cost_usd,
            diff_text=diff_text,
            verification_passed=True,
            commit_message=redact_secrets(commit_msg)[:512],
            review_reply=redact_secrets(reply)[:8192],
            metadata=meta,
        )


def register_default_forge_repair_runner(runner: Callable[..., Any] | None) -> None:
    """Register or clear the process-wide default repair runner used by ``ForgeSolver``."""
    global _DEFAULT_REPAIR_RUNNER
    with _DEFAULT_RUNNER_LOCK:
        _DEFAULT_REPAIR_RUNNER = runner


def get_default_forge_repair_runner() -> Callable[..., Any] | None:
    """Return the configured default forge repair runner, if any."""
    with _DEFAULT_RUNNER_LOCK:
        return _DEFAULT_REPAIR_RUNNER


def reset_default_forge_repair_runner() -> None:
    """Clear the configured default forge repair runner (primarily for tests)."""
    register_default_forge_repair_runner(None)


class ForgeSolver:
    """Orchestrates flaky-check triage, bounded repair execution & post-repair verification."""

    def solve_ci_failure(
        self,
        req: ForgeRepairRequest,
        *,
        repair_runner: Callable[[ForgeRepairRequest, str], Any] | None = None,
        verifier_fn: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
        quarantine_store: Any = None,
        speculative_executor: Any = None,
    ) -> ForgeRepairResult:
        """Diagnose failures, apply a repair when configured, and verify cleanly without secret leaks."""
        actionable, quarantined = filter_quarantined_ci_failures(
            req.failed_checks,
            workspace_id=req.workspace_id,
            quarantine_store=quarantine_store,
        )
        ignored_names = tuple(
            str(item.get("name") or ",".join(item.get("quarantined_matches") or ()))
            for item in quarantined
            if item.get("name") or item.get("quarantined_matches")
        )

        if req.failed_checks and not actionable and not req.pr_issues and not req.review_comment and not req.issue_context:
            msg = f"Ignored {len(quarantined)} quarantined flaky check(s): {', '.join(ignored_names)}"
            return ForgeRepairResult(
                healed=True,
                summary=redact_secrets(msg),
                cost_usd=0.0,
                taint_violations=0,
                ignored_flaky=ignored_names,
                verification_passed=True,
                review_reply=redact_secrets(msg),
            )

        prompt = _build_repair_prompt(req, actionable)
        eff_runner = repair_runner if repair_runner is not None else get_default_forge_repair_runner()
        raw_out: Any = None
        if eff_runner is not None:
            if isinstance(eff_runner, DefaultForgeRepairRunner):
                raw_out = eff_runner(req, prompt, verifier_fn=verifier_fn)
            else:
                raw_out = eff_runner(req, prompt)
            if inspect.isawaitable(raw_out):
                raw_out = _run_coro_sync(raw_out)
        elif req.use_speculative and speculative_executor is not None:
            orch = SpeculativeSearchOrchestrator()
            sres = _run_coro_sync(
                orch.run_search(
                    {
                        "prompt": prompt,
                        "strategy": "best_of_n",
                        "n_branches": max(1, min(int(req.n_branches), 4)),
                        "candidate_models": list(req.candidate_models),
                        "max_budget_usd": max(0.0, float(req.max_cost_usd)),
                        "base_sandbox_id": req.sandbox_id,
                        "auto_apply_winner": bool(req.sandbox_id),
                    },
                    workspace_id=req.workspace_id,
                    executor=speculative_executor,
                )
            )
            win_id = (sres.get("run") or {}).get("winning_branch_id")
            win_b = next((b for b in sres.get("branches") or () if b.get("branch_id") == win_id), None)
            if win_b is None:
                return ForgeRepairResult(
                    healed=False,
                    summary="speculative search produced no passing candidate",
                    cost_usd=float((sres.get("run") or {}).get("spent_usd") or 0.0),
                    ignored_flaky=ignored_names,
                    verification_passed=False,
                )
            meta = (win_b.get("verifier_report") or {}).get("metadata") or {}
            raw_out = {
                "healed": True,
                "summary": str(win_b.get("output_text") or "Speculative repair applied"),
                "cost_usd": float((sres.get("run") or {}).get("spent_usd") or 0.0),
                "diff_text": str(meta.get("diff_text") or ""),
                "taint_violations": int(win_b.get("taint_violations") or 0),
                "verification_passed": bool((win_b.get("verifier_report") or {}).get("passed", False)),
            }
        else:
            return ForgeRepairResult(
                healed=False,
                summary=redact_secrets("no repair runner configured for autonomous fix"),
                cost_usd=0.0,
                ignored_flaky=ignored_names,
                verification_passed=False,
            )

        if isinstance(raw_out, ForgeRepairResult):
            res_dict = raw_out.to_dict()
        elif isinstance(raw_out, Mapping):
            res_dict = dict(raw_out)
        else:
            res_dict = {"healed": bool(raw_out), "summary": str(raw_out or "")}

        summary_raw = str(res_dict.get("summary") or "Repair executed")
        diff_raw = str(res_dict.get("diff_text") or "")
        reply_raw = str(res_dict.get("review_reply") or summary_raw)
        cost_usd = max(0.0, float(res_dict.get("cost_usd") or 0.0))
        taints = int(res_dict.get("taint_violations") or 0) + _count_secret_taints(
            f"{summary_raw}\n{diff_raw}\n{reply_raw}",
            workspace_id=req.workspace_id,
        )

        ver_passed = bool(res_dict.get("verification_passed", res_dict.get("healed", False)))
        already_verified = bool((res_dict.get("metadata") or {}).get("already_verified"))
        if verifier_fn is not None and not already_verified:
            v_rep = verifier_fn({"repo_path": req.repo_path, "branch": req.branch, "base_branch": req.base_branch})
            ver_passed = bool(v_rep.get("passed", False))
        elif not already_verified and res_dict.get("verification_passed") is None and req.repo_path and Path(req.repo_path).is_dir():
            v_rep = verify_repo_for_pr(req.repo_path, base_branch=req.base_branch)
            ver_passed = bool(v_rep.get("passed", False))

        healed = bool(res_dict.get("healed", False)) and ver_passed and taints == 0
        if taints > 0:
            summary_clean = redact_secrets(
                f"Repair blocked: detected {taints} potential secret leak(s) in generated output"
            )
            reply_clean = summary_clean
            diff_clean = ""
        else:
            summary_clean = redact_secrets(summary_raw)[:4096]
            reply_clean = redact_secrets(reply_raw)[:8192]
            diff_clean = redact_secrets(diff_raw)[:65536] if diff_raw else ""

        return ForgeRepairResult(
            healed=healed,
            summary=summary_clean,
            cost_usd=round(cost_usd, 6),
            diff_text=diff_clean,
            taint_violations=taints,
            ignored_flaky=ignored_names,
            verification_passed=ver_passed and taints == 0,
            commit_message=redact_secrets(str(res_dict.get("commit_message") or ""))[:512],
            review_reply=reply_clean,
            metadata=redact_secrets(dict(res_dict.get("metadata") or {})),
        )


__all__ = [
    "DefaultForgeRepairRunner",
    "ForgeRepairRequest",
    "ForgeRepairResult",
    "ForgeSolver",
    "filter_quarantined_ci_failures",
    "get_default_forge_repair_runner",
    "register_default_forge_repair_runner",
    "reset_default_forge_repair_runner",
]
