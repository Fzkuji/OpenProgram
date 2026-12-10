"""Multi-worktree merge train: overlap matrix, isolated integration worktree, and 3-way conflict extraction."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Literal

from openprogram.host._platform.process_ownership import no_window_creation_flags


@dataclass(frozen=True)
class OverlapPair:
    branch_a: str
    branch_b: str
    files: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"branch_a": self.branch_a, "branch_b": self.branch_b, "files": list(self.files)}


@dataclass(frozen=True)
class ConflictHunk:
    path: str
    base: str
    ours: str
    theirs: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConflictPackage:
    branch: str
    base_sha: str
    ours_sha: str
    theirs_sha: str
    conflicted_files: tuple[str, ...]
    hunks: tuple[ConflictHunk, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch": self.branch,
            "base_sha": self.base_sha,
            "ours_sha": self.ours_sha,
            "theirs_sha": self.theirs_sha,
            "conflicted_files": list(self.conflicted_files),
            "hunks": [h.to_dict() for h in self.hunks],
        }


@dataclass(frozen=True)
class MergeStepResult:
    branch: str
    status: Literal["merged", "conflict", "gate_failed", "error"]
    merge_sha: str | None = None
    changed_files: tuple[str, ...] = ()
    conflict: ConflictPackage | None = None
    gate_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch": self.branch,
            "status": self.status,
            "merge_sha": self.merge_sha,
            "changed_files": list(self.changed_files),
            "conflict": self.conflict.to_dict() if self.conflict is not None else None,
            "gate_error": self.gate_error,
        }


@dataclass(frozen=True)
class MergeTrainResult:
    integration_branch: str
    base_sha: str
    head_sha: str
    overlaps: tuple[OverlapPair, ...]
    steps: tuple[MergeStepResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "integration_branch": self.integration_branch,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "overlaps": [o.to_dict() for o in self.overlaps],
            "steps": [s.to_dict() for s in self.steps],
        }


def _git(cwd: Path, *args: str, timeout: float = 60.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=no_window_creation_flags(),
    )
    return int(proc.returncode), proc.stdout, proc.stderr


def analyze_worktree_overlaps(
    repo_path: Path | str,
    branches: list[str] | tuple[str, ...],
    *,
    base_ref: str = "HEAD",
) -> tuple[dict[str, tuple[str, ...]], tuple[OverlapPair, ...]]:
    """Compute per-branch touched file lists relative to ``base_ref`` and pairwise overlap pairs."""
    root = Path(repo_path).resolve()
    branch_files: dict[str, tuple[str, ...]] = {}
    for br in branches:
        rc, out, _ = _git(root, "diff", "--name-only", f"{base_ref}...{br}")
        if rc == 0:
            files = tuple(sorted({line.strip() for line in out.splitlines() if line.strip()}))
        else:
            files = ()
        branch_files[br] = files

    overlaps: list[OverlapPair] = []
    br_list = list(branches)
    for i in range(len(br_list)):
        for j in range(i + 1, len(br_list)):
            b1, b2 = br_list[i], br_list[j]
            shared = sorted(set(branch_files.get(b1, ())) & set(branch_files.get(b2, ())))
            if shared:
                overlaps.append(OverlapPair(branch_a=b1, branch_b=b2, files=tuple(shared)))
    return branch_files, tuple(overlaps)


class MergeTrain:
    """Executes ordered multi-branch integration in an isolated temporary git worktree."""

    def __init__(self, repo_path: Path | str) -> None:
        self.repo_path = Path(repo_path).resolve()

    def _capture_conflict_hunk(self, wt_dir: Path, relpath: str) -> ConflictHunk:
        stages: dict[int, str] = {}
        for stage in (1, 2, 3):
            rc, out, _ = _git(wt_dir, "show", f":{stage}:{relpath}")
            stages[stage] = out if rc == 0 else ""
        return ConflictHunk(
            path=relpath,
            base=stages[1],
            ours=stages[2],
            theirs=stages[3],
        )

    def run(
        self,
        branches: list[str] | tuple[str, ...],
        *,
        base_ref: str = "HEAD",
        integration_branch: str = "merge-train/integration",
        post_merge_check: Callable[[Path, str, tuple[str, ...]], tuple[bool, str]] | None = None,
    ) -> MergeTrainResult:
        br_list = [str(b).strip() for b in branches if str(b).strip()]
        rc_top, top_out, top_err = _git(self.repo_path, "rev-parse", "--show-toplevel")
        if rc_top != 0 or not top_out.strip():
            raise ValueError(f"not a git repository: {self.repo_path} ({top_err.strip()})")

        rc_base, base_out, base_err = _git(self.repo_path, "rev-parse", base_ref)
        if rc_base != 0:
            raise ValueError(f"invalid base_ref {base_ref!r}: {base_err.strip()}")
        base_sha = base_out.strip()

        branch_files, overlaps = analyze_worktree_overlaps(self.repo_path, br_list, base_ref=base_sha)

        tmp_parent = Path(tempfile.mkdtemp(prefix="op-merge-train-"))
        wt_dir = tmp_parent / "wt"
        steps: list[MergeStepResult] = []
        head_sha = base_sha
        try:
            rc_wt, _, err_wt = _git(
                self.repo_path,
                "worktree",
                "add",
                "-B",
                integration_branch,
                str(wt_dir),
                base_sha,
            )
            if rc_wt != 0:
                raise RuntimeError(f"failed to create integration worktree: {err_wt.strip()}")

            for br in br_list:
                _, prev_out, _ = _git(wt_dir, "rev-parse", "HEAD")
                prev_sha = prev_out.strip() or head_sha

                rc_m, m_out, m_err = _git(
                    wt_dir,
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    "-m",
                    f"merge-train: {br}",
                    br,
                )
                if rc_m != 0:
                    _, conf_out, _ = _git(wt_dir, "diff", "--name-only", "--diff-filter=U")
                    conf_files = tuple(line.strip() for line in conf_out.splitlines() if line.strip())
                    if conf_files:
                        _, theirs_out, _ = _git(self.repo_path, "rev-parse", br)
                        hunks = tuple(self._capture_conflict_hunk(wt_dir, rel) for rel in conf_files)
                        _git(wt_dir, "merge", "--abort")
                        steps.append(
                            MergeStepResult(
                                branch=br,
                                status="conflict",
                                changed_files=branch_files.get(br, ()),
                                conflict=ConflictPackage(
                                    branch=br,
                                    base_sha=base_sha,
                                    ours_sha=prev_sha,
                                    theirs_sha=theirs_out.strip(),
                                    conflicted_files=conf_files,
                                    hunks=hunks,
                                ),
                            )
                        )
                    else:
                        _git(wt_dir, "merge", "--abort")
                        _git(wt_dir, "reset", "--hard", prev_sha)
                        steps.append(
                            MergeStepResult(
                                branch=br,
                                status="error",
                                changed_files=branch_files.get(br, ()),
                                gate_error=(m_err or m_out or "git merge failed").strip(),
                            )
                        )
                    continue

                touched = branch_files.get(br, ())
                if post_merge_check is not None:
                    ok, msg = post_merge_check(wt_dir, br, touched)
                    if not ok:
                        _git(wt_dir, "reset", "--hard", prev_sha)
                        steps.append(
                            MergeStepResult(
                                branch=br,
                                status="gate_failed",
                                changed_files=touched,
                                gate_error=msg or "post-merge verification failed",
                            )
                        )
                        continue

                _, cur_out, _ = _git(wt_dir, "rev-parse", "HEAD")
                head_sha = cur_out.strip() or prev_sha
                steps.append(
                    MergeStepResult(
                        branch=br,
                        status="merged",
                        merge_sha=head_sha,
                        changed_files=touched,
                    )
                )

            _, final_out, _ = _git(wt_dir, "rev-parse", "HEAD")
            head_sha = final_out.strip() or head_sha
            return MergeTrainResult(
                integration_branch=integration_branch,
                base_sha=base_sha,
                head_sha=head_sha,
                overlaps=overlaps,
                steps=tuple(steps),
            )
        finally:
            _git(self.repo_path, "worktree", "remove", "--force", str(wt_dir))
            shutil.rmtree(tmp_parent, ignore_errors=True)


__all__ = [
    "ConflictHunk",
    "ConflictPackage",
    "MergeStepResult",
    "MergeTrain",
    "MergeTrainResult",
    "OverlapPair",
    "analyze_worktree_overlaps",
]
