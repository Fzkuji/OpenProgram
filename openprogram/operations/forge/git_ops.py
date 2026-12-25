"""Zero-leak ephemeral authenticated Git operations (clone, taint-guarded commit, push) for Forge Plane."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from openprogram.host.security.url_policy import URLPolicyError, evaluate_url
from openprogram.operations.forge.common import resolve_installation_secret, scrub_forge_text
from openprogram.operations.forge.github_app import GitHubAppClient
from openprogram.runtime.execution.speculative_agent_executor import _count_secret_taints
from openprogram.runtime.execution.trajectory import redact_secrets
from openprogram.state.files.git_line_endings import line_ending_options
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS, keep_long_paths
from openprogram.state.secrets.vault import SecretVaultStore
from openprogram.host._platform.environment import windows_system_environment
from openprogram.host._platform.lean_imports import on_use
from openprogram.host._platform.process_ownership import run_with_deadline

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_log = logging.getLogger(__name__)
_FORBIDDEN_REF_CHARS_RE = re.compile(r"[\x00-\x1f\x7f ~^:?*\[\\]")


def validate_git_ref(ref: str, label: str = "branch") -> str:
    """Validate branch/tag names against git ref injection and traversal patterns."""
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


def _validate_repo_segments(repo_full_name: str, *, allow_subgroups: bool) -> str:
    raw = str(repo_full_name or "").strip().strip("/")
    parts = [p for p in raw.split("/") if p]
    if len(parts) < 2 or (not allow_subgroups and len(parts) != 2):
        raise ValueError(f"invalid repository name: {repo_full_name!r}")
    for seg in parts:
        if (
            seg in {".", ".."}
            or "\x00" in seg
            or "@" in seg
            or "\\" in seg
            or any(ch.isspace() for ch in seg)
        ):
            raise ValueError(f"invalid repository path segment: {repo_full_name!r}")
    clean = "/".join(parts)
    if clean.endswith(".git"):
        clean = clean[:-4]
    return clean


def _validate_rel_paths(repo_dir: Path, paths: Sequence[str]) -> list[str]:
    base = repo_dir.resolve()
    clean: list[str] = []
    for raw in paths:
        item = str(raw or "").strip()
        if not item or "\x00" in item or "\\" in item or item.startswith("/"):
            raise ValueError(f"invalid file path: {raw!r}")
        parts = Path(item).parts
        if any(p in {"", ".", "..", ".git"} for p in parts):
            raise ValueError(f"unsafe file path: {raw!r}")
        resolved = (base / item).resolve()
        try:
            resolved.relative_to(base)
        except ValueError as exc:
            raise ValueError(f"path escapes repository root: {raw!r}") from exc
        clean.append(Path(*parts).as_posix())
    return clean


def derive_https_clone_url(
    installation: Mapping[str, Any],
    repo_full_name: str,
    *,
    check_ssrf: bool = True,
) -> str:
    """Derive canonical credential-free HTTPS `.git` clone/push URL with SSRF protection."""
    prov = str(installation.get("provider") or "").strip().lower()
    if prov not in {"github_app", "github", "gitlab"}:
        raise ValueError(f"git transport unsupported for forge provider: {prov!r}")

    clean_repo = _validate_repo_segments(repo_full_name, allow_subgroups=(prov == "gitlab"))
    default_api = "https://gitlab.com/api/v4" if prov == "gitlab" else "https://api.github.com"
    api_base = str(installation.get("api_base_url") or default_api).strip().rstrip("/")
    parsed = urlsplit(api_base)
    if parsed.scheme.lower() != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"installation api_base_url must be a clean https:// origin: {api_base!r}")

    host_port = parsed.netloc
    path_prefix = parsed.path.rstrip("/")
    if prov in {"github_app", "github"}:
        if (parsed.hostname or "").lower() == "api.github.com":
            host_port = "github.com"
            path_prefix = ""
        elif path_prefix.endswith("/api/v3"):
            path_prefix = path_prefix[:-7]
    else:
        if path_prefix.endswith("/api/v4"):
            path_prefix = path_prefix[:-7]

    url = f"https://{host_port}{path_prefix}/{clean_repo}.git"
    if check_ssrf:
        try:
            evaluate_url("forge_git", "GET", url, allowed_schemes=frozenset({"https"}))
        except URLPolicyError as exc:
            raise ValueError(f"SSRF blocked git URL {url!r}: {exc}") from exc
    return url


def _resolve_git_credentials(
    installation: Mapping[str, Any],
    *,
    vault: SecretVaultStore | None = None,
    transport: httpx.BaseTransport | None = None,
    optional: bool = False,
) -> tuple[str, str]:
    prov = str(installation.get("provider") or "").strip().lower()
    if optional and not str(installation.get("secret_ref_id") or "").strip():
        return "", ""
    if prov in {"github_app", "github"}:
        client = GitHubAppClient(installation, vault=vault, transport=transport)
        return "x-access-token", client._get_token()
    if prov == "gitlab":
        tok = resolve_installation_secret(installation, field="secret_ref_id", vault=vault)
        return "oauth2", tok
    raise ValueError(f"git credentials unsupported for provider: {prov!r}")


def _scrub_secret_bytes(text: str, secret: str, *, workspace_id: str) -> str:
    cleaned = str(text or "")
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return scrub_forge_text(cleaned, workspace_id=workspace_id, max_chars=2048)


def _run_git_ephemeral(
    cwd: Path,
    args: Sequence[str],
    *,
    username: str = "",
    password: str = "",
    workspace_id: str = "default",
    timeout_s: float = 60.0,
    allow_file_protocol: bool = False,
) -> subprocess.CompletedProcess[str]:
    git_flags = [
        *LONG_PATH_OPTIONS,
        *line_ending_options(cwd),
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
    ]
    if allow_file_protocol:
        git_flags.extend(["-c", "protocol.file.allow=always"])
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
        **windows_system_environment(),
    }
    if password:
        with tempfile.TemporaryDirectory(prefix="op_git_auth_") as tmp_dir:
            os.chmod(tmp_dir, 0o700)
            askpass = Path(tmp_dir) / "askpass.sh"
            askpass.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  *Username*|*username*) printf '%s\\n' \"$OPENPROGRAM_GIT_USERNAME\" ;;\n"
                "  *) printf '%s\\n' \"$OPENPROGRAM_GIT_PASSWORD\" ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            os.chmod(askpass, 0o700)
            env.update({
                "GIT_ASKPASS": str(askpass),
                "OPENPROGRAM_GIT_USERNAME": username or "x-access-token",
                "OPENPROGRAM_GIT_PASSWORD": password,
            })
            proc = run_with_deadline(
                ["git", *git_flags, *args],
                cwd=str(cwd),
                env=env,
                encoding="utf-8", errors="replace",
                text=True,
                timeout=timeout_s,
            )
    else:
        proc = run_with_deadline(
            ["git", *git_flags, *args],
            cwd=str(cwd),
            env=env,
            encoding="utf-8", errors="replace",
            text=True,
            timeout=timeout_s,
        )
    if proc.returncode != 0:
        err = _scrub_secret_bytes(proc.stderr or proc.stdout or f"git {args[0]} failed", password, workspace_id=workspace_id)
        raise RuntimeError(err)
    return proc


def commit_workspace_changes(
    repo_path: Path | str,
    *,
    message: str,
    paths: Sequence[str] | None = None,
    workspace_id: str = "default",
    author_name: str = "OpenProgram Forge",
    author_email: str = "forge@openprogram.local",
) -> dict[str, Any]:
    """Stage tracked/explicit files, verify staged diff is secret-free, and commit locally."""
    repo_dir = Path(repo_path)
    if not repo_dir.is_dir() or not (repo_dir / ".git").exists():
        raise FileNotFoundError(f"local git repository not found: {repo_path!r}")

    if paths is not None and len(paths) > 0:
        clean_paths = _validate_rel_paths(repo_dir, paths)
        _run_git_ephemeral(repo_dir, ["add", "--", *clean_paths], workspace_id=workspace_id)
    else:
        _run_git_ephemeral(repo_dir, ["add", "-u"], workspace_id=workspace_id)

    names_proc = _run_git_ephemeral(repo_dir, ["diff", "--cached", "--name-only"], workspace_id=workspace_id)
    changed_files = [ln.strip() for ln in names_proc.stdout.splitlines() if ln.strip()]
    if not changed_files:
        sha_p = _run_git_ephemeral(repo_dir, ["rev-parse", "HEAD"], workspace_id=workspace_id)
        return {"committed": False, "head_sha": sha_p.stdout.strip(), "changed_files": []}

    diff_proc = _run_git_ephemeral(repo_dir, ["diff", "--cached"], workspace_id=workspace_id)
    taints = _count_secret_taints(diff_proc.stdout, workspace_id=workspace_id)
    if taints > 0:
        _run_git_ephemeral(repo_dir, ["reset", "HEAD"], workspace_id=workspace_id)
        raise PermissionError(f"commit blocked: detected {taints} secret taint(s) in staged diff")

    clean_msg = redact_secrets(str(message or "chore(forge): apply automated changes")).strip()[:512]
    _run_git_ephemeral(
        repo_dir,
        [
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
            "commit",
            "-m",
            clean_msg,
        ],
        workspace_id=workspace_id,
    )
    sha_p = _run_git_ephemeral(repo_dir, ["rev-parse", "HEAD"], workspace_id=workspace_id)
    return {
        "committed": True,
        "head_sha": sha_p.stdout.strip(),
        "changed_files": changed_files,
        "message": clean_msg,
    }


def ephemeral_git_clone(
    installation: Mapping[str, Any],
    repo_full_name: str,
    dest_dir: Path | str,
    *,
    branch: str | None = None,
    depth: int = 1,
    local_remote_path: Path | str | None = None,
    vault: SecretVaultStore | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Clone a Forge repository branch using ephemeral GIT_ASKPASS without persisting credentials."""
    ws = str(installation.get("workspace_id") or "default")
    dest = Path(dest_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    clean_branch = validate_git_ref(branch, "branch") if branch else None

    if local_remote_path is not None:
        src_path = Path(local_remote_path).resolve()
        if not src_path.exists():
            raise FileNotFoundError(f"local remote repository not found: {local_remote_path!r}")
        remote_target = str(src_path)
        username, password = _resolve_git_credentials(installation, vault=vault, transport=transport, optional=True)
    else:
        remote_target = derive_https_clone_url(installation, repo_full_name, check_ssrf=True)
        username, password = _resolve_git_credentials(installation, vault=vault, transport=transport, optional=False)

    args = ["clone", "--no-tags", f"--depth={max(1, int(depth))}"]
    if clean_branch:
        args.extend(["--branch", clean_branch, "--single-branch"])
    args.extend(["--", remote_target, str(dest)])

    _run_git_ephemeral(
        dest.parent,
        args,
        username=username,
        password=password,
        workspace_id=ws,
        allow_file_protocol=(local_remote_path is not None),
    )

    def answer(*arguments: str) -> tuple[int, str]:
        try:
            return 0, _run_git_ephemeral(dest, arguments, workspace_id=ws).stdout
        except RuntimeError:
            return 1, ""

    keep_long_paths(str(dest), answer)
    sha_p = _run_git_ephemeral(dest, ["rev-parse", "HEAD"], workspace_id=ws)
    br_p = _run_git_ephemeral(dest, ["rev-parse", "--abbrev-ref", "HEAD"], workspace_id=ws)
    return {
        "ok": True,
        "repo_path": str(dest),
        "branch": clean_branch or br_p.stdout.strip(),
        "head_sha": sha_p.stdout.strip(),
    }


def ephemeral_git_push(
    installation: Mapping[str, Any],
    repo_path: Path | str,
    *,
    repo_full_name: str,
    branch: str,
    base_branch: str = "main",
    local_remote_path: Path | str | None = None,
    vault: SecretVaultStore | None = None,
    transport: httpx.BaseTransport | None = None,
    allow_protected_branch: bool = False,
) -> dict[str, Any]:
    """Non-force-push HEAD to `refs/heads/<branch>` via ephemeral GIT_ASKPASS without mutating `.git/config`."""
    ws = str(installation.get("workspace_id") or "default")
    repo_dir = Path(repo_path)
    if not repo_dir.is_dir() or not (repo_dir / ".git").exists():
        raise FileNotFoundError(f"local git repository not found: {repo_path!r}")

    clean_branch = validate_git_ref(branch, "branch")
    clean_base = validate_git_ref(base_branch or "main", "base_branch")
    allow_prot = bool(allow_protected_branch or ((installation.get("policy") or {}).get("allow_push_protected")))
    if not allow_prot and clean_branch.lower() in {"main", "master", clean_base.lower()}:
        raise PermissionError(f"refusing to push directly to protected branch {clean_branch!r}")

    if local_remote_path is not None:
        src_path = Path(local_remote_path).resolve()
        if not src_path.exists():
            raise FileNotFoundError(f"local remote repository not found: {local_remote_path!r}")
        remote_target = str(src_path)
        username, password = _resolve_git_credentials(installation, vault=vault, transport=transport, optional=True)
    else:
        remote_target = derive_https_clone_url(installation, repo_full_name, check_ssrf=True)
        username, password = _resolve_git_credentials(installation, vault=vault, transport=transport, optional=False)

    head_sha = _run_git_ephemeral(repo_dir, ["rev-parse", "HEAD"], workspace_id=ws).stdout.strip()
    _run_git_ephemeral(
        repo_dir,
        ["push", "--", remote_target, f"HEAD:refs/heads/{clean_branch}"],
        username=username,
        password=password,
        workspace_id=ws,
        allow_file_protocol=(local_remote_path is not None),
    )
    return {
        "ok": True,
        "branch": clean_branch,
        "head_sha": head_sha,
        "remote": remote_target,
    }


__all__ = [
    "commit_workspace_changes",
    "derive_https_clone_url",
    "ephemeral_git_clone",
    "ephemeral_git_push",
    "validate_git_ref",
]
