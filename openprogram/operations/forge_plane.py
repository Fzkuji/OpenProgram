"""Autonomous Git-Forge & Issue-Tracker Control Plane orchestrating PRWatchdog, stacked PRs & webhooks."""
from __future__ import annotations

from collections import deque
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
from typing import Any, Callable, Mapping

from openprogram.host._platform.lean_imports import on_use
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host.security.webhook_signatures import verify_provider_signature
from openprogram.operations.forge import (
    GitHubAppClient,
    GitLabClient,
    LinearClient,
    commit_workspace_changes,
    ephemeral_git_push,
    is_repo_allowed,
    resolve_installation_secret,
    scrub_forge_text,
    strip_preview_url_secrets,
)
from openprogram.operations.pr_watchdog import PRWatchdogService, get_pr_watchdog_service
from openprogram.runtime.execution.forge_solver import ForgeRepairRequest, ForgeSolver
from openprogram.state.forge_connections import (
    ForgeConnectionStore,
    get_forge_connection_store,
    has_initialized_forge_store,
)
from openprogram.state.secrets.vault import SecretVaultStore

pull_request_repair = on_use("openprogram.operations.pull_request_repair")

_log = logging.getLogger(__name__)
_PLANE_LOCK = threading.Lock()
_DEFAULT_PLANE: ForgeControlPlaneService | None = None
_FORBIDDEN_REF_CHARS_RE = re.compile(r"[\x00-\x1f\x7f ~^:?*\[\\]")


def _validate_git_ref(ref: str, label: str = "branch") -> str:
    cleaned = str(ref or "").strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or cleaned.endswith(".lock")
        or ".." in cleaned
        or "//" in cleaned
        or "@{" in cleaned
        or _FORBIDDEN_REF_CHARS_RE.search(cleaned)
    ):
        raise ValueError(f"invalid git {label}: {ref!r}")
    return cleaned


def _validate_local_repo_path(
    repo_path: str,
    *,
    workspace_id: str | None = None,
    is_scoped: bool = False,
) -> str:
    raw = str(repo_path or "").strip()
    if not raw or raw.startswith("remote://"):
        return raw
    if "\x00" in raw:
        raise ValueError("invalid repo_path")
    parts = Path(raw).parts
    if ".." in parts:
        raise ValueError(f"repo_path must not contain traversal segments: {repo_path!r}")
    resolved = Path(raw).resolve()
    allowed_root = os.environ.get("OPENPROGRAM_FORGE_REPO_ROOT", "").strip()
    if allowed_root:
        root_base = Path(allowed_root).resolve()
        target_base = (root_base / workspace_id).resolve() if (is_scoped and workspace_id) else root_base
        try:
            resolved.relative_to(target_base)
            return raw
        except ValueError as exc:
            if not is_scoped:
                raise PermissionError(f"repo_path outside allowed forge root: {repo_path!r}") from exc
    if is_scoped:
        ws = str(workspace_id or "").strip() or "default"
        matched_sandbox = False
        try:
            from openprogram.operations.sandbox_manager import get_sandbox_manager

            for sb in get_sandbox_manager().list_sandboxes(workspace_id=ws, limit=200):
                wd = str(sb.get("workdir") or "").strip()
                if not wd:
                    continue
                try:
                    resolved.relative_to(Path(wd).resolve())
                    matched_sandbox = True
                    break
                except ValueError:
                    continue
        except Exception:
            matched_sandbox = False
        if not matched_sandbox:
            raise PermissionError(
                f"scoped caller repo_path must reside inside workspace sandbox or OPENPROGRAM_FORGE_REPO_ROOT: {repo_path!r}"
            )
    return raw


def _lower_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in headers.items()}


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run_with_deadline(
        ["git", *args],
        cwd=str(cwd),
        encoding="utf-8", errors="replace",
        text=True,
        timeout=30.0,
    )


class ForgeControlPlaneService:
    """High-level coordinator uniting Forge APIs, webhook triggers, PRWatchdog & stacked PRs."""

    def __init__(
        self,
        store: ForgeConnectionStore | None = None,
        watchdog: PRWatchdogService | None = None,
        vault: SecretVaultStore | None = None,
    ) -> None:
        self._store = store
        self._watchdog = watchdog
        self._vault = vault

    def store(self) -> ForgeConnectionStore:
        return self._store if self._store is not None else get_forge_connection_store()

    def watchdog(self) -> PRWatchdogService:
        return self._watchdog if self._watchdog is not None else get_pr_watchdog_service()

    def attach_pr_watchdog(
        self,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        installation_id: str,
        repo_full_name: str,
        pr_number: int,
        branch: str,
        base_branch: str = "main",
        head_sha: str = "",
        repo_path: str = "",
        sandbox_id: str | None = None,
        session_id: str | None = None,
        preview_url: str = "",
        parent_binding_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
        auto_heal_ci: bool = True,
        is_scoped: bool = False,
    ) -> dict[str, Any]:
        """Bind a remote GitHub/GitLab PR to a durable ``PRWatchdogService`` run & optional stack parent."""
        fstore = self.store()
        inst = fstore.get_installation(installation_id, workspace_id=workspace_id)
        if inst is None:
            raise FileNotFoundError(f"forge installation {installation_id!r} not found")
        if inst.get("status") != "active":
            raise ValueError(f"forge installation {installation_id!r} is not active")
        if not is_repo_allowed(inst, repo_full_name):
            raise PermissionError(f"repository {repo_full_name!r} blocked by installation allowlist")
        if parent_binding_id is not None:
            parent = fstore.get_pr_binding(parent_binding_id, workspace_id=workspace_id)
            if parent is None:
                raise FileNotFoundError(f"parent binding {parent_binding_id!r} not found")

        clean_branch = _validate_git_ref(branch, "branch")
        clean_base = _validate_git_ref(base_branch or "main", "base_branch")
        eff_repo_path = (
            _validate_local_repo_path(repo_path, workspace_id=workspace_id, is_scoped=is_scoped)
            or f"remote://{inst['provider']}/{repo_full_name}"
        )
        clean_preview_url = strip_preview_url_secrets(preview_url)
        wd_run = self.watchdog().create_run(
            repo_path=eff_repo_path,
            branch=clean_branch,
            base_branch=clean_base,
            pr_number=pr_number,
            workspace_id=workspace_id,
            org_id=org_id,
            max_repair_attempts=max_repair_attempts,
            max_cost_usd=max_cost_usd,
        )
        binding = fstore.upsert_pr_binding(
            workspace_id=workspace_id,
            org_id=org_id,
            installation_id=installation_id,
            provider=str(inst["provider"]),
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            branch=clean_branch,
            base_branch=clean_base,
            head_sha=head_sha,
            repo_path=eff_repo_path,
            session_id=session_id,
            sandbox_id=sandbox_id,
            watchdog_run_id=str(wd_run["run_id"]),
            preview_url=clean_preview_url,
            parent_binding_id=parent_binding_id,
            status="active",
            metadata={"auto_heal_ci": bool(auto_heal_ci)},
        )
        return {"binding": binding, "watchdog_run": wd_run}

    def heal_binding(
        self,
        binding_id: str,
        *,
        workspace_id: str | None = None,
        ci_fetcher: Callable[..., Any] | None = None,
        repair_callback: Callable[..., Any] | None = None,
        verifier_fn: Callable[..., Any] | None = None,
        transport: Any = None,
        repair_runner: Callable[..., Any] | None = None,
        post_comment: bool = True,
        update_check_run: bool = True,
        auto_push: bool | None = None,
        local_remote_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Run CI check + quarantine triage + bounded repair loop & publish results back to Forge."""
        fstore = self.store()
        binding = fstore.get_pr_binding(binding_id, workspace_id=workspace_id)
        if binding is None:
            raise FileNotFoundError(f"PR binding {binding_id!r} not found")
        ws = str(binding["workspace_id"])
        inst = fstore.get_installation(str(binding["installation_id"]), workspace_id=ws)
        if inst is None:
            raise FileNotFoundError(f"forge installation {binding['installation_id']!r} not found")
        if not is_repo_allowed(inst, str(binding["repo_full_name"])):
            raise PermissionError(f"repository {binding['repo_full_name']!r} blocked by installation allowlist")

        wd = self.watchdog()
        wd_id = str(binding.get("watchdog_run_id") or "")
        if not wd_id or wd.get_run(wd_id, workspace_id=ws) is None:
            wd_run = wd.create_run(
                repo_path=str(binding.get("repo_path") or f"remote://{binding['provider']}/{binding['repo_full_name']}"),
                branch=str(binding["branch"]),
                base_branch=str(binding["base_branch"]),
                pr_number=int(binding["pr_number"]),
                workspace_id=ws,
                org_id=binding.get("org_id"),
            )
            wd_id = str(wd_run["run_id"])
            fstore.update_pr_binding(binding_id, workspace_id=ws, watchdog_run_id=wd_id)

        evaluated = wd.evaluate_and_heal(
            wd_id,
            ci_fetcher=ci_fetcher,
            verifier_fn=verifier_fn,
            repair_callback=repair_callback,
            workspace_id=ws,
            auto_wire_forge=True,
            forge_transport=transport,
            forge_repair_runner=repair_runner,
        )

        st_map = {
            "passed": "passed",
            "pending": "healing",
            "escalated": "escalated",
            "failed": "escalated",
        }
        new_status = st_map.get(str(evaluated.get("status") or ""), "active")
        forge_updates: dict[str, Any] = {}
        check_run_id = binding.get("check_run_id")
        repo = str(binding["repo_full_name"])
        prov = str(binding["provider"])
        preview_url = strip_preview_url_secrets(str(binding.get("preview_url") or ""))
        head_sha = str(binding.get("head_sha") or "")

        should_push = (
            auto_push is True
            or (
                auto_push is None
                and (
                    bool((binding.get("metadata") or {}).get("auto_push"))
                    or bool((inst.get("policy") or {}).get("auto_push"))
                )
            )
        )
        raw_rp = str(binding.get("repo_path") or "")
        if (
            evaluated.get("status") == "passed"
            and int(evaluated.get("repair_attempts") or 0) > 0
            and should_push
            and raw_rp
            and not raw_rp.startswith("remote://")
        ):
            rpath = Path(_validate_local_repo_path(raw_rp))
            if rpath.is_dir() and (rpath / ".git").exists():
                try:
                    push_res = ephemeral_git_push(
                        inst,
                        rpath,
                        repo_full_name=repo,
                        branch=str(binding["branch"]),
                        base_branch=str(binding.get("base_branch") or "main"),
                        local_remote_path=local_remote_path,
                        vault=self._vault,
                        transport=transport,
                    )
                    forge_updates["git_push"] = push_res
                    if push_res.get("head_sha"):
                        head_sha = str(push_res["head_sha"])
                except Exception as exc:
                    _log.debug("forge auto_push failed for binding %s", binding_id, exc_info=True)
                    forge_updates["git_push_error"] = scrub_forge_text(
                        f"{type(exc).__name__}: {exc}", workspace_id=ws, max_chars=512
                    )

        summary_lines = [
            f"**OpenProgram Watchdog Status:** `{evaluated['status']}` (`ready_to_merge={evaluated['ready_to_merge']}`)",
            f"- Repair attempts: {evaluated['repair_attempts']}/{evaluated['max_repair_attempts']} | Cost: ${float(evaluated['cost_usd']):.4f}",
        ]
        if preview_url:
            summary_lines.append(f"- Signed Live Preview: {preview_url}")
        if evaluated.get("last_report"):
            summary_lines.append(f"- Summary: {evaluated['last_report'].get('summary', '')}")
        comment_body = scrub_forge_text("\n".join(summary_lines), workspace_id=ws)

        try:
            if prov == "github_app":
                gh = GitHubAppClient(inst, vault=self._vault, transport=transport)
                if update_check_run and head_sha:
                    gh_status = "in_progress" if evaluated["status"] == "pending" else "completed"
                    gh_concl = (
                        "success"
                        if evaluated["status"] == "passed"
                        else ("failure" if gh_status == "completed" else None)
                    )
                    chk_res = gh.create_or_update_check_run(
                        repo,
                        name="openprogram/watchdog",
                        head_sha=head_sha,
                        status=gh_status,
                        conclusion=gh_concl,
                        title=f"PR Watchdog ({evaluated['status']})",
                        summary=comment_body,
                        details_url=preview_url or None,
                    )
                    if chk_res.get("id") is not None:
                        check_run_id = str(chk_res["id"])
                    forge_updates["check_run"] = chk_res
                if post_comment:
                    forge_updates["comment"] = gh.post_pr_comment(repo, int(binding["pr_number"]), comment_body)
            elif prov == "gitlab":
                gl = GitLabClient(inst, vault=self._vault, transport=transport)
                if update_check_run and head_sha:
                    gl_state = "running" if evaluated["status"] == "pending" else (
                        "success" if evaluated["status"] == "passed" else "failed"
                    )
                    forge_updates["commit_status"] = gl.set_commit_status(
                        repo,
                        head_sha,
                        state=gl_state,
                        name="openprogram/watchdog",
                        description=f"Watchdog {evaluated['status']}",
                        target_url=preview_url or None,
                    )
                if post_comment:
                    forge_updates["comment"] = gl.post_mr_note(repo, int(binding["pr_number"]), comment_body)
        except Exception as exc:
            _log.debug("forge outbound update error for binding %s", binding_id, exc_info=True)
            forge_updates["error"] = scrub_forge_text(f"{type(exc).__name__}: {exc}", workspace_id=ws, max_chars=512)

        updated = fstore.update_pr_binding(
            binding_id,
            workspace_id=ws,
            head_sha=head_sha or None,
            status=new_status,
            check_run_id=check_run_id,
        )
        return {"binding": updated or binding, "watchdog_run": evaluated, "forge_updates": forge_updates}

    def rebase_stack(
        self,
        binding_id: str,
        *,
        workspace_id: str | None = None,
        rebase_fn: Callable[[dict[str, Any], dict[str, Any]], Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Propagate parent branch commits down stacked descendant PR bindings safely."""
        fstore = self.store()
        root = fstore.get_pr_binding(binding_id, workspace_id=workspace_id)
        if root is None:
            raise FileNotFoundError(f"PR binding {binding_id!r} not found")
        ws = str(root["workspace_id"])

        rebased: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        visited: set[str] = {str(root["binding_id"])}
        queue: deque[tuple[dict[str, Any], int]] = deque([(root, 0)])

        while queue:
            parent, depth = queue.popleft()
            if depth >= 16:
                break
            children = fstore.list_child_bindings(str(parent["binding_id"]), workspace_id=ws)
            for child in children:
                cid = str(child["binding_id"])
                if cid in visited:
                    continue
                visited.add(cid)

                ok = False
                new_sha = str(child.get("head_sha") or "")
                err_msg = ""
                if rebase_fn is not None:
                    res = rebase_fn(parent, child)
                    ok = bool(res.get("ok", False))
                    if res.get("head_sha"):
                        new_sha = str(res["head_sha"])
                    err_msg = str(res.get("error") or "")
                else:
                    raw_rp = _validate_local_repo_path(str(child.get("repo_path") or ""))
                    rpath = Path(raw_rp) if raw_rp else Path("")
                    if not raw_rp or not rpath.is_dir() or not (rpath / ".git").exists():
                        err_msg = f"missing local repo_path {str(rpath)!r}"
                    else:
                        child_br = _validate_git_ref(str(child["branch"]), "branch")
                        parent_br = _validate_git_ref(str(parent["branch"]), "base_branch")
                        co = _run_git(rpath, "checkout", child_br)
                        if co.returncode != 0:
                            err_msg = co.stderr.strip() or "git checkout failed"
                        else:
                            rb = _run_git(rpath, "rebase", parent_br)
                            if rb.returncode == 0:
                                ok = True
                                sha_p = _run_git(rpath, "rev-parse", "HEAD")
                                if sha_p.returncode == 0:
                                    new_sha = sha_p.stdout.strip()
                            else:
                                _run_git(rpath, "rebase", "--abort")
                                err_msg = rb.stderr.strip() or rb.stdout.strip() or "rebase conflict"

                if ok:
                    upd = fstore.update_pr_binding(
                        cid,
                        workspace_id=ws,
                        head_sha=new_sha,
                        base_branch=str(parent["branch"]),
                        status="active",
                    )
                    assert upd is not None
                    rebased.append({"binding_id": cid, "branch": child["branch"], "head_sha": new_sha})
                    queue.append((upd, depth + 1))
                else:
                    fstore.update_pr_binding(cid, workspace_id=ws, status="escalated")
                    conflicts.append({"binding_id": cid, "branch": child["branch"], "error": err_msg})

        return {
            "root_binding_id": binding_id,
            "rebased": rebased,
            "conflicts": conflicts,
        }

    def sync_linear_issue_run(
        self,
        installation_id: str,
        issue_id: str,
        *,
        workspace_id: str = "default",
        prompt: str = "",
        preview_url: str = "",
        update_state_id: str | None = None,
        transport: Any = None,
        repair_runner: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch a Linear issue, execute a bounded solver run & post scrubbed update/state back."""
        fstore = self.store()
        inst = fstore.get_installation(installation_id, workspace_id=workspace_id)
        if inst is None:
            raise FileNotFoundError(f"forge installation {installation_id!r} not found")
        if str(inst["provider"]) != "linear":
            raise ValueError(f"installation {installation_id!r} is not a linear connector")
        lc = LinearClient(inst, vault=self._vault, transport=transport)
        issue = lc.get_issue(issue_id)

        req = ForgeRepairRequest(
            workspace_id=workspace_id,
            issue_context=f"[{issue['identifier']}] {issue['title']}\n{issue['description']}\n{prompt}".strip(),
        )
        res = ForgeSolver().solve_ci_failure(req, repair_runner=repair_runner)
        comment_lines = [f"OpenProgram Run (`healed={res.healed}`): {res.review_reply or res.summary}"]
        clean_preview = strip_preview_url_secrets(preview_url)
        if clean_preview:
            comment_lines.append(f"Preview: {clean_preview}")
        comment = lc.post_issue_comment(issue["id"], "\n".join(comment_lines))
        state_update = lc.update_issue_state(issue["id"], update_state_id) if update_state_id else None
        return {
            "issue": issue,
            "solver_result": res.to_dict(),
            "comment": comment,
            "state_update": state_update,
        }

    def publish_pr(
        self,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        installation_id: str,
        repo_full_name: str,
        repo_path: str,
        branch: str,
        base_branch: str = "main",
        title: str,
        body: str = "",
        commit_message: str = "",
        auto_commit: bool = True,
        attach_watchdog: bool = True,
        auto_push: bool = True,
        preview_url: str = "",
        parent_binding_id: str | None = None,
        sandbox_id: str | None = None,
        session_id: str | None = None,
        local_remote_path: Path | str | None = None,
        transport: Any = None,
        is_scoped: bool = False,
    ) -> dict[str, Any]:
        """Validate branch, taint-check & commit/push changes, open PR/MR, and attach PRWatchdog."""
        fstore = self.store()
        inst = fstore.get_installation(installation_id, workspace_id=workspace_id)
        if inst is None:
            raise FileNotFoundError(f"forge installation {installation_id!r} not found")
        if inst.get("status") != "active":
            raise ValueError(f"forge installation {installation_id!r} is not active")
        if not is_repo_allowed(inst, repo_full_name):
            raise PermissionError(f"repository {repo_full_name!r} blocked by installation allowlist")

        clean_branch = _validate_git_ref(branch, "branch")
        clean_base = _validate_git_ref(base_branch or "main", "base_branch")
        eff_repo = _validate_local_repo_path(repo_path, workspace_id=workspace_id, is_scoped=is_scoped)
        if not eff_repo:
            raise ValueError("repo_path is required to publish a PR")
        rpath = Path(eff_repo)
        if not rpath.is_dir() or not (rpath / ".git").exists():
            raise FileNotFoundError(f"local git repository not found: {repo_path!r}")

        commit_res: dict[str, Any] = {"committed": False, "changed_files": []}
        if auto_commit:
            commit_res = commit_workspace_changes(
                rpath,
                message=commit_message or f"feat(forge): {title or clean_branch}",
                workspace_id=workspace_id,
            )

        push_res: dict[str, Any] | None = None
        if auto_push:
            push_res = ephemeral_git_push(
                inst,
                rpath,
                repo_full_name=repo_full_name,
                branch=clean_branch,
                base_branch=clean_base,
                local_remote_path=local_remote_path,
                vault=self._vault,
                transport=transport,
            )

        head_sha = ""
        if push_res and push_res.get("head_sha"):
            head_sha = str(push_res["head_sha"])
        elif commit_res.get("head_sha"):
            head_sha = str(commit_res["head_sha"])
        else:
            sha_p = _run_git(rpath, "rev-parse", "HEAD")
            if sha_p.returncode == 0:
                head_sha = sha_p.stdout.strip()

        prov = str(inst["provider"]).lower()
        clean_title = scrub_forge_text(title or f"Autonomous update on {clean_branch}", workspace_id=workspace_id, max_chars=256)
        clean_body = scrub_forge_text(body or "", workspace_id=workspace_id, max_chars=16_384)
        pr_number = 0
        if prov in {"github_app", "github"}:
            gh = GitHubAppClient(inst, vault=self._vault, transport=transport)
            pr_doc = gh.create_pull_request(
                repo_full_name,
                title=clean_title,
                head=clean_branch,
                base=clean_base,
                body=clean_body,
            )
            pr_number = int(pr_doc.get("number") or 0)
        elif prov == "gitlab":
            gl = GitLabClient(inst, vault=self._vault, transport=transport)
            pr_doc = gl.create_merge_request(
                repo_full_name,
                title=clean_title,
                source_branch=clean_branch,
                target_branch=clean_base,
                description=clean_body,
            )
            pr_number = int(pr_doc.get("iid") or pr_doc.get("number") or 0)
        else:
            raise ValueError(f"publish_pr unsupported for provider: {prov!r}")

        binding = None
        watchdog_run = None
        if attach_watchdog and pr_number > 0:
            attached = self.attach_pr_watchdog(
                workspace_id=workspace_id,
                org_id=org_id,
                installation_id=installation_id,
                repo_full_name=repo_full_name,
                pr_number=pr_number,
                branch=clean_branch,
                base_branch=clean_base,
                head_sha=head_sha,
                repo_path=eff_repo,
                sandbox_id=sandbox_id,
                session_id=session_id,
                preview_url=preview_url,
                parent_binding_id=parent_binding_id,
            )
            binding = attached["binding"]
            watchdog_run = attached["watchdog_run"]

        return {
            "pr": pr_doc,
            "commit": commit_res,
            "git_push": push_res,
            "binding": binding,
            "watchdog_run": watchdog_run,
        }

    def _verify_and_dedup_webhook(
        self,
        provider: str,
        headers: Mapping[str, str],
        body: bytes,
        *,
        installation_id: str | None = None,
    ) -> tuple[
        dict[str, Any] | None,
        str,
        str,
        str,
        dict[str, str],
        dict[str, Any],
        dict[str, Any] | None,
    ]:
        prov = str(provider or "").strip().lower()
        lowered = _lower_headers(headers)
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except ValueError as exc:
            raise ValueError(f"invalid webhook JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("webhook payload must be a JSON object")

        fstore = self.store()
        candidates: list[dict[str, Any]] = []
        if installation_id:
            one = fstore.get_installation(installation_id)
            if one is not None and one.get("status") == "active" and one.get("provider") == prov:
                candidates.append(one)
        else:
            offset = 0
            while offset < 2000:
                page = fstore.list_installations(provider=prov, status="active", limit=200, offset=offset)
                candidates.extend(page)
                if len(page) < 200:
                    break
                offset += 200

        matches: list[dict[str, Any]] = []
        for inst in candidates:
            if not inst.get("webhook_secret_ref_id"):
                continue
            try:
                sec = resolve_installation_secret(inst, field="webhook_secret_ref_id", vault=self._vault)
            except Exception:
                continue
            ok, _reason = verify_provider_signature(prov, sec, lowered, body)
            if ok:
                matches.append(inst)

        if not matches:
            raise PermissionError(f"invalid {prov} webhook signature")
        if len(matches) > 1 or len({str(m.get("workspace_id") or "") for m in matches}) > 1:
            raise PermissionError("ambiguous_webhook_secret_specify_installation_id")
        matched_inst = matches[0]

        ws = str(matched_inst["workspace_id"])
        event_type = (
            lowered.get("x-github-event")
            or lowered.get("x-gitlab-event")
            or str(payload.get("type") or "event")
        )
        body_sha = hashlib.sha256(body).hexdigest()
        header_deliv = (
            lowered.get("x-github-delivery")
            or lowered.get("x-gitlab-event-uuid")
            or lowered.get("linear-delivery")
        )
        raw_deliv = header_deliv or body_sha
        delivery_key = f"{prov}:{ws}:{raw_deliv}"
        if not fstore.claim_delivery(delivery_key, workspace_id=ws, provider=prov, event_type=event_type):
            return matched_inst, ws, event_type, delivery_key, lowered, payload, {
                "accepted": True,
                "duplicate": True,
                "delivery_key": delivery_key,
                "event_type": event_type,
            }
        if header_deliv:
            body_key = f"{prov}:{ws}:sha256:{body_sha}"
            if not fstore.claim_delivery(body_key, workspace_id=ws, provider=prov, event_type=event_type):
                return matched_inst, ws, event_type, body_key, lowered, payload, {
                    "accepted": True,
                    "duplicate": True,
                    "delivery_key": body_key,
                    "event_type": event_type,
                }

        repo_name = ""
        if prov in {"github_app", "github"}:
            repo_name = str((payload.get("repository") or {}).get("full_name") or "")
        elif prov == "gitlab":
            repo_name = str((payload.get("project") or {}).get("path_with_namespace") or "")
        if repo_name and not is_repo_allowed(matched_inst, repo_name):
            raise PermissionError(f"repository {repo_name!r} rejected by installation allowlist")

        return matched_inst, ws, event_type, delivery_key, lowered, payload, None

    def _dispatch_verified_webhook(
        self,
        matched_inst: Mapping[str, Any],
        *,
        prov: str,
        ws: str,
        event_type: str,
        payload: Mapping[str, Any],
        delivery_key: str,
        transport: Any = None,
        repair_runner: Callable[..., Any] | None = None,
        verifier_fn: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        fstore = self.store()
        repo_name = ""
        if prov in {"github_app", "github"}:
            repo_name = str((payload.get("repository") or {}).get("full_name") or "")
        elif prov == "gitlab":
            repo_name = str((payload.get("project") or {}).get("path_with_namespace") or "")

        action_taken = "ignored"
        detail: dict[str, Any] = {}

        if prov in {"github_app", "github"}:
            gh = GitHubAppClient(matched_inst, vault=self._vault, transport=transport)
            if event_type in {"check_run", "workflow_run"}:
                pr_list = (
                    (payload.get("check_run") or {}).get("pull_requests")
                    or (payload.get("workflow_run") or {}).get("pull_requests")
                    or ()
                )
                concl = str(
                    (payload.get("check_run") or {}).get("conclusion")
                    or (payload.get("workflow_run") or {}).get("conclusion")
                    or ""
                ).lower()
                if concl in {"failure", "timed_out"} and repo_name and pr_list:
                    pr_num = int(pr_list[0].get("number") or 0)
                    binding = fstore.find_pr_binding_by_pr(matched_inst["installation_id"], repo_name, pr_num, workspace_id=ws)
                    if binding is not None:
                        detail = self.heal_binding(
                            binding["binding_id"],
                            workspace_id=ws,
                            transport=transport,
                            repair_runner=repair_runner,
                            verifier_fn=verifier_fn,
                        )
                        action_taken = "healed_pr"
            elif event_type in {"issue_comment", "pull_request_review_comment"}:
                comment_obj = payload.get("comment") or {}
                body_text = str(comment_obj.get("body") or "")
                pr_num = int((payload.get("issue") or payload.get("pull_request") or {}).get("number") or 0)
                if "@openprogram" in body_text.lower() and repo_name and pr_num > 0:
                    allowed_assocs = {
                        str(a).strip().upper()
                        for a in ((matched_inst.get("policy") or {}).get("allowed_author_associations") or ("OWNER", "MEMBER", "COLLABORATOR"))
                        if str(a).strip()
                    }
                    assoc = str(comment_obj.get("author_association") or "").strip().upper()
                    if assoc not in allowed_assocs:
                        action_taken = "ignored_untrusted_author"
                    else:
                        binding = fstore.find_pr_binding_by_pr(matched_inst["installation_id"], repo_name, pr_num, workspace_id=ws)
                        req = ForgeRepairRequest(
                            workspace_id=ws,
                            repo_full_name=repo_name,
                            repo_path=str(binding.get("repo_path") or "") if binding else "",
                            branch=str(binding.get("branch") or "") if binding else "",
                            base_branch=str(binding.get("base_branch") or "main") if binding else "main",
                            pr_number=pr_num,
                            review_comment=body_text,
                        )
                        res = ForgeSolver().solve_ci_failure(req, repair_runner=repair_runner, verifier_fn=verifier_fn)
                        reply = res.review_reply or res.summary
                        if event_type == "pull_request_review_comment" and comment_obj.get("id"):
                            detail["reply"] = gh.reply_review_comment(repo_name, pr_num, comment_obj["id"], reply)
                        else:
                            detail["reply"] = gh.post_pr_comment(repo_name, pr_num, reply)
                        detail["solver_result"] = res.to_dict()
                        action_taken = "replied_mention"
        elif prov == "gitlab":
            if event_type == "Pipeline Hook":
                attrs = payload.get("object_attributes") or {}
                mr_iid = int((payload.get("merge_request") or {}).get("iid") or 0)
                if str(attrs.get("status") or "").lower() == "failed" and repo_name and mr_iid > 0:
                    binding = fstore.find_pr_binding_by_pr(matched_inst["installation_id"], repo_name, mr_iid, workspace_id=ws)
                    if binding is not None:
                        detail = self.heal_binding(
                            binding["binding_id"],
                            workspace_id=ws,
                            transport=transport,
                            repair_runner=repair_runner,
                            verifier_fn=verifier_fn,
                        )
                        action_taken = "healed_mr"
            elif event_type == "Note Hook":
                note_obj = payload.get("object_attributes") or {}
                note_text = str(note_obj.get("note") or "")
                mr_iid = int((payload.get("merge_request") or {}).get("iid") or 0)
                if "@openprogram" in note_text.lower() and repo_name and mr_iid > 0:
                    policy = matched_inst.get("policy") or {}
                    allowed_assocs = {
                        str(a).strip().upper()
                        for a in (policy.get("allowed_author_associations") or ("OWNER", "MEMBER", "COLLABORATOR"))
                        if str(a).strip()
                    }
                    allowed_gl_users = {
                        str(u).strip().lower()
                        for u in (policy.get("allowed_gitlab_usernames") or ())
                        if str(u).strip()
                    }
                    user_obj = payload.get("user") or {}
                    username = str(user_obj.get("username") or "").strip().lower()
                    assoc = str(note_obj.get("author_association") or user_obj.get("author_association") or "").strip().upper()
                    raw_access = user_obj.get("access_level") if user_obj.get("access_level") is not None else note_obj.get("access_level")
                    try:
                        access_level = int(raw_access) if raw_access is not None and not isinstance(raw_access, bool) else None
                    except (TypeError, ValueError):
                        access_level = None
                    trusted = (
                        (username and username in allowed_gl_users)
                        or (access_level is not None and access_level >= 30)
                        or (assoc in allowed_assocs)
                    )
                    if not trusted:
                        action_taken = "ignored_untrusted_author"
                    else:
                        binding = fstore.find_pr_binding_by_pr(matched_inst["installation_id"], repo_name, mr_iid, workspace_id=ws)
                        res = ForgeSolver().solve_ci_failure(
                            ForgeRepairRequest(
                                workspace_id=ws,
                                repo_full_name=repo_name,
                                repo_path=str(binding.get("repo_path") or "") if binding else "",
                                branch=str(binding.get("branch") or "") if binding else "",
                                base_branch=str(binding.get("base_branch") or "main") if binding else "main",
                                pr_number=mr_iid,
                                review_comment=note_text,
                            ),
                            repair_runner=repair_runner,
                            verifier_fn=verifier_fn,
                        )
                        detail["note"] = GitLabClient(matched_inst, vault=self._vault, transport=transport).post_mr_note(
                            repo_name, mr_iid, res.review_reply or res.summary
                        )
                        detail["solver_result"] = res.to_dict()
                        action_taken = "replied_mention"
        elif prov == "linear":
            data_obj = payload.get("data") or {}
            issue_id = str(data_obj.get("id") or data_obj.get("issueId") or "")
            text = f"{data_obj.get('title') or ''} {data_obj.get('description') or ''} {data_obj.get('body') or ''}"
            if issue_id and ("@openprogram" in text.lower() or data_obj.get("auto_solve")):
                res = ForgeSolver().solve_ci_failure(
                    ForgeRepairRequest(workspace_id=ws, issue_context=text),
                    repair_runner=repair_runner,
                    verifier_fn=verifier_fn,
                )
                detail["comment"] = LinearClient(matched_inst, vault=self._vault, transport=transport).post_issue_comment(
                    issue_id, res.review_reply or res.summary
                )
                action_taken = "linear_replied"

        return {
            "accepted": True,
            "duplicate": False,
            "delivery_key": delivery_key,
            "workspace_id": ws,
            "event_type": event_type,
            "action": action_taken,
            "detail": detail,
        }

    def handle_webhook(
        self,
        provider: str,
        headers: Mapping[str, str],
        body: bytes,
        *,
        installation_id: str | None = None,
        transport: Any = None,
        repair_runner: Callable[..., Any] | None = None,
        verifier_fn: Callable[..., Any] | None = None,
        async_mode: bool | None = None,
    ) -> dict[str, Any]:
        """Verify provider signature, deduplicate replay delivery, and execute or enqueue webhook processing."""
        prov = str(provider or "").strip().lower()
        matched_inst, ws, event_type, delivery_key, lowered, payload, dup = self._verify_and_dedup_webhook(
            prov,
            headers,
            body,
            installation_id=installation_id,
        )
        if dup is not None:
            return dup
        assert matched_inst is not None

        use_async = (
            async_mode
            if async_mode is not None
            else bool((matched_inst.get("policy") or {}).get("async_webhooks"))
        )
        if use_async:
            job = self.store().enqueue_webhook_job(
                delivery_key=delivery_key,
                workspace_id=ws,
                installation_id=str(matched_inst["installation_id"]),
                provider=prov,
                event_type=event_type,
                headers=lowered,
                payload=payload,
            )
            return {
                "accepted": True,
                "queued": True,
                "duplicate": False,
                "job_id": job["job_id"],
                "delivery_key": delivery_key,
                "workspace_id": ws,
                "event_type": event_type,
                "action": "queued",
            }

        return self._dispatch_verified_webhook(
            matched_inst,
            prov=prov,
            ws=ws,
            event_type=event_type,
            payload=payload,
            delivery_key=delivery_key,
            transport=transport,
            repair_runner=repair_runner,
            verifier_fn=verifier_fn,
        )

    def process_webhook_job(
        self,
        job: Mapping[str, Any],
        *,
        transport: Any = None,
        repair_runner: Callable[..., Any] | None = None,
        verifier_fn: Callable[..., Any] | None = None,
        retry_delay_s: float = 30.0,
    ) -> dict[str, Any]:
        """Execute one leased durable webhook job, completing or requeueing/dead-lettering it."""
        fstore = self.store()
        job_id = str(job["job_id"])
        ws = str(job["workspace_id"])
        inst_id = str(job["installation_id"])
        prov = str(job["provider"]).lower()
        event_type = str(job["event_type"])
        delivery_key = str(job["delivery_key"])
        payload = job.get("payload") if isinstance(job.get("payload"), Mapping) else {}
        wid = str(job.get("worker_id") or "") or None
        raw_att = job.get("attempts")
        exp_att = int(raw_att) if isinstance(raw_att, int) and not isinstance(raw_att, bool) and raw_att > 0 else None

        try:
            inst = fstore.get_installation(inst_id, workspace_id=ws)
            if inst is None or inst.get("status") != "active":
                raise FileNotFoundError(f"active forge installation {inst_id!r} not found")
            result = self._dispatch_verified_webhook(
                inst,
                prov=prov,
                ws=ws,
                event_type=event_type,
                payload=payload,
                delivery_key=delivery_key,
                transport=transport,
                repair_runner=repair_runner,
                verifier_fn=verifier_fn,
            )
            completed = fstore.complete_webhook_job(
                job_id,
                result=result,
                worker_id=wid,
                expected_attempts=exp_att,
            )
            if completed is None:
                return {"ok": False, "job_id": job_id, "job": None, "error": "stale_webhook_lease"}
            return {"ok": True, "job_id": job_id, "job": completed, "result": result}
        except Exception as exc:
            err_txt = scrub_forge_text(f"{type(exc).__name__}: {exc}", workspace_id=ws, max_chars=512)
            updated = fstore.fail_webhook_job(
                job_id,
                error=err_txt,
                retry_delay_s=retry_delay_s,
                worker_id=wid,
                expected_attempts=exp_att,
            )
            return {"ok": False, "job_id": job_id, "job": updated, "error": err_txt}

    def drain_webhook_queue(
        self,
        *,
        worker_id: str = "worker-local",
        limit: int = 5,
        lease_s: float = 120.0,
        transport: Any = None,
        repair_runner: Callable[..., Any] | None = None,
        verifier_fn: Callable[..., Any] | None = None,
        retry_delay_s: float = 30.0,
    ) -> list[dict[str, Any]]:
        """Claim and execute up to ``limit`` due async webhook jobs."""
        fstore = self.store()
        outcomes: list[dict[str, Any]] = []
        for _ in range(max(1, int(limit))):
            job = fstore.claim_next_webhook_job(worker_id, lease_s=lease_s)
            if job is None:
                break
            outcomes.append(
                self.process_webhook_job(
                    job,
                    transport=transport,
                    repair_runner=repair_runner,
                    verifier_fn=verifier_fn,
                    retry_delay_s=retry_delay_s,
                )
            )
        return outcomes

    def poll_active_bindings(
        self,
        *,
        limit: int = 10,
        transport: Any = None,
        repair_runner: Callable[..., Any] | None = None,
    ) -> int:
        """Poll active PR bindings with ``auto_heal_ci`` enabled during control-plane daemon ticks."""
        if not has_initialized_forge_store():
            return 0
        fstore = self.store()
        polled = 0
        for binding in fstore.list_pr_bindings(status="active", limit=limit):
            meta = binding.get("metadata") or {}
            if not meta.get("auto_heal_ci"):
                continue
            if binding["installation_id"] == pull_request_repair.INSTALLATION_ID:
                try:
                    polled += pull_request_repair.check(binding)
                except Exception:
                    _log.debug("pull request %s was not checked", binding.get("binding_id"), exc_info=True)
                continue
            try:
                self.heal_binding(
                    str(binding["binding_id"]),
                    workspace_id=str(binding["workspace_id"]),
                    transport=transport,
                    repair_runner=repair_runner,
                    post_comment=False,
                    update_check_run=False,
                )
                polled += 1
            except Exception:
                _log.debug("poll_active_bindings skipped %s", binding.get("binding_id"), exc_info=True)
        return polled


def get_forge_control_plane() -> ForgeControlPlaneService:
    global _DEFAULT_PLANE
    with _PLANE_LOCK:
        if _DEFAULT_PLANE is None:
            _DEFAULT_PLANE = ForgeControlPlaneService()
        return _DEFAULT_PLANE


def reset_forge_control_plane() -> None:
    global _DEFAULT_PLANE
    with _PLANE_LOCK:
        _DEFAULT_PLANE = None


__all__ = [
    "ForgeControlPlaneService",
    "get_forge_control_plane",
    "reset_forge_control_plane",
]
