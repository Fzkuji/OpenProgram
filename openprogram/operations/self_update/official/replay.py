"""Carry the owner's own commits over to new official code.

The official line here is one local commit per update taken
(``repository.import_official``), so nothing needs GitHub's history: only the
new official commit and the commits on ``local`` that it does not contain.

1. Write the new base if the update brings one, and import the source tree as
   the next commit of ``refs/heads/release``.
2. Make the official version ready: built here from that commit with the
   update's prebuilt frontend, so only the Python copy and compile run.
3. With no commits of the owner's, that version goes to trial as it is.
4. Otherwise ``work/official-<name>`` starts at the official commit and picks
   each commit, oldest first. A commit that conflicts is saved under
   ``unreplayable/<name>/`` and the rest carry on.
5. The result is built on top of the official version, tried and activated.
6. If it fails before activation, the newest commit is saved and dropped and
   the rest are tried again, ending at the unmodified official version. After
   :data:`MAX_DROP_RETRIES` retries the remaining commits go at once.

The trial and the switch belong to the update controller and are passed in as
:class:`Lifecycle`. Nothing before ``activate`` touches what is running, so a
controller that dies part way simply starts this again.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
import shutil

from openprogram.host._platform.language import chinese_of
from openprogram.operations.self_update.versions import build as builder
from openprogram.operations.self_update.versions import store
from openprogram.operations.self_update.versions.build import (
    BuildError, BuildRequest, BuildResult, NotEnoughSpace,
)
from openprogram.operations.self_update.versions.removal import remove_tree
from openprogram.host._platform.runtime_layout import Layout

from . import assemble
from .assemble import Plan
from .repository import LOCAL_REF, OFFICIAL_REFS, ReleaseError, contains, git, git_output

MAX_DROP_RETRIES = 5
ACTIVATED = "activated"
ABORTED = "aborted"
ROLLED_BACK = "rolled_back"
WAITING_FOR_SHELL = "waiting_for_shell"
WAITING_FOR_RUNTIME = "waiting_for_runtime"
UP_TO_DATE = "up_to_date"
CONFLICT = "conflict"
FAILED_TRIAL = "failed_trial"


@dataclass(frozen=True)
class Verdict:
    passed: bool
    reason: str = ""


@dataclass(frozen=True)
class Lifecycle:
    """The update controller's part. Both receive a sealed version's id."""

    trial: Callable[[str], Verdict]
    activate: Callable[[str], Verdict]
    build: Callable[[Layout, BuildRequest], BuildResult] = builder.build_version


@dataclass(frozen=True)
class Release:
    """The official code an update brings: its name and the local commit holding it."""

    name: str
    commit: str


@dataclass(frozen=True)
class OwnCommit:
    sha: str
    subject: str


@dataclass(frozen=True)
class SavedCommit:
    sha: str
    subject: str
    reason: str
    patch: str


@dataclass
class ReplayResult:
    """What the conversation is told: ``message``, and in Chinese ``message_zh``."""

    outcome: str
    message: str
    release: str | None = None
    version: str | None = None
    replayed: list[OwnCommit] = field(default_factory=list)
    saved: list[SavedCommit] = field(default_factory=list)
    already_in_release: list[OwnCommit] = field(default_factory=list)
    attempts: int = 0
    # What the switch restarts (``versions.impact``), once that is known.
    impact: dict | None = None
    message_zh: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class _Picked:
    commit: OwnCommit
    tip: str  # The worktree's commit once this one is on it.


def _seed_bridge_base(layout: Layout, release_commit: str) -> str | None:
    """When ``local`` was left on a disconnected seed commit, return its ancestor mapped onto the official line."""
    for candidate in git_output(layout.repo, "rev-list", "--first-parent", LOCAL_REF).splitlines():
        mapped = git(layout.repo, "rev-parse", "--verify", "--quiet", f"{OFFICIAL_REFS}{candidate}^{{commit}}")
        if mapped.returncode == 0 and contains(layout, mapped.stdout.strip(), release_commit):
            return candidate
    return None


def own_commits(layout: Layout, release_commit: str) -> list[OwnCommit]:
    """Commits on ``local`` the release lacks, oldest first."""
    base = release_commit
    if not contains(layout, release_commit, LOCAL_REF) and git(layout.repo, "merge-base", release_commit, LOCAL_REF).returncode != 0:
        bridge = _seed_bridge_base(layout, release_commit)
        if bridge is None:
            raise ReleaseError("this installation has no history in common with the official line", "这一份与官方版本线没有共同的历史")
        base = bridge
    output = git_output(
        layout.repo, "log", "--reverse", "--topo-order", "--no-merges", "--format=%H%x00%s",
        f"{base}..{LOCAL_REF}",
    )
    return [OwnCommit(*line.split("\0", 1)) for line in output.splitlines() if line]


def _is_up_to_date(layout: Layout, release_commit: str) -> bool:
    if contains(layout, release_commit, LOCAL_REF):
        return True
    tip = git(layout.repo, "rev-parse", "--verify", "--quiet", f"{LOCAL_REF}^{{commit}}")
    if tip.returncode != 0:
        return False
    mapped = git(layout.repo, "rev-parse", "--verify", "--quiet", f"{OFFICIAL_REFS}{tip.stdout.strip()}^{{commit}}")
    return mapped.returncode == 0 and contains(layout, release_commit, mapped.stdout.strip())


def _save(layout: Layout, release: Release, commit: OwnCommit, reason: str) -> SavedCommit:
    directory = layout.unreplayable(release.name)
    directory.mkdir(parents=True, exist_ok=True)
    patch = directory / f"{commit.sha}.patch"
    result = git(layout.repo, "format-patch", "-1", "--binary", "--stdout", commit.sha, raw=True)
    if result.returncode != 0:
        why = result.stderr.decode("utf-8", "replace").strip()
        raise ReleaseError(f"could not save {commit.sha[:12]}: {why}", f"无法保存 {commit.sha[:12]}：{why}")
    patch.write_bytes(result.stdout)
    return SavedCommit(commit.sha, commit.subject, reason, str(patch))


def _remove_worktree(layout: Layout, worktree: Path) -> None:
    git(layout.repo, "worktree", "remove", "--force", str(worktree))
    remove_tree(worktree)
    git(layout.repo, "worktree", "prune")


def _pick(worktree: Path, sha: str) -> str:
    """``picked``, ``empty`` (the release already has it) or ``conflict``."""
    if git(worktree, "cherry-pick", sha).returncode == 0:
        return "picked"
    if not git_output(worktree, "status", "--porcelain"):
        git_output(worktree, "cherry-pick", "--skip")
        return "empty"
    git(worktree, "cherry-pick", "--abort")
    return CONFLICT


def _intact(layout: Layout, manifest: dict) -> bool:
    try:
        return not store.changed_files(layout.version(str(manifest["id"])), str(manifest["base"]))
    except (OSError, ValueError, KeyError):
        return False


def _ready_official(
    layout: Layout, release: Release, lifecycle: Lifecycle, *, update_id: str, parent: str | None, update: Plan,
) -> str:
    """The official version of ``update``: one already here, or built from its commit and frontend."""
    boundary = update.code.meta.get("migration_boundary")
    for manifest in store.list_versions(layout):
        if manifest.get("migration_boundary") != boundary:
            continue
        official = manifest.get("official") or {}
        if official.get("commit") == update.channel.commit and _intact(layout, manifest):
            return str(manifest["id"])
    frontend = layout.work / f".frontend-{update_id}"
    try:
        assemble.assemble_frontend(layout, update, frontend)
        built = lifecycle.build(layout, BuildRequest(
            update_id, release.commit, parent=parent, built_by=f"official {release.name}",
            frontend_dir=frontend, official=assemble.official_fields(update), migration_boundary=boundary,
        ))
    finally:
        remove_tree(frontend)
    return built.version


def went_back(name: str, detail: str, detail_zh: str = "") -> tuple[str, str]:
    """That an update was taken back, in English and Chinese."""
    return (f"{name} was returned to the previous version: {detail}", f"{name} 已退回到之前的版本：{detail_zh or detail}")


def not_applied(name: str, detail: str, detail_zh: str = "") -> tuple[str, str]:
    return (f"{name} was not applied, and the installation is unchanged: {detail}",
            f"没有应用 {name}，安装没有改变：{detail_zh or detail}")


def _message(result: ReplayResult, detail: str, detail_zh: str) -> tuple[str, str]:
    name = result.release or "the release"
    if result.outcome == ACTIVATED:
        replayed, saved = len(result.replayed), len(result.saved)
        return (f"Updated to {name}: {replayed} of your commits replayed, {saved} saved.",
                f"已更新到 {name}：重新应用了你的 {replayed} 个提交，另存了 {saved} 个。")
    return (went_back if result.outcome == ROLLED_BACK else not_applied)(name, detail, detail_zh)


def _finish(result: ReplayResult, outcome: str, detail: str = "", detail_zh: str = "") -> ReplayResult:
    result.outcome = outcome
    if outcome == ABORTED:
        result.replayed = []  # Nothing went live, so nothing was carried over.
    result.message, result.message_zh = _message(result, detail, detail_zh)
    return result


def replay_update(
    layout: Layout, update: Plan, lifecycle: Lifecycle, *, update_id: str, parent: str | None = None,
) -> ReplayResult:
    """Apply a downloaded update (:func:`assemble.download`). Failures come back in the result."""
    result = ReplayResult(outcome=ABORTED, message="", release=update.channel.name)
    try:
        if update.state == assemble.UP_TO_DATE:
            result.outcome, result.message, result.message_zh = UP_TO_DATE, update.detail, update.detail_zh
            return result
        if update.state == assemble.WAITING_FOR_SHELL:
            result.outcome = WAITING_FOR_SHELL
            result.message = f"{update.detail}; it applies once the shell update is installed."
            result.message_zh = f"{update.detail_zh}；安装 App 外壳的更新之后才会应用。"
            return result
        if update.state != assemble.AVAILABLE:
            result.outcome, result.message = update.state, f"{update.detail}. Nothing was changed."
            result.message_zh = f"{update.detail_zh}。没有任何更改。"
            return result
        # A newly assembled base has no reference until the official version is sealed.
        with store.build_lock(layout):
            builder.check_space(layout, new_base=update.runtime is not None and not layout.base(update.base).is_dir())
            assemble.assemble_base(layout, update)
            commit = assemble.import_source(layout, update)
            if _is_up_to_date(layout, commit):
                result.outcome = UP_TO_DATE
                result.message, result.message_zh = assemble.contained(update.channel.name)
                return result
            release = Release(update.channel.name, commit)
            commits = own_commits(layout, commit)
            version = _ready_official(layout, release, lifecycle, update_id=update_id, parent=parent, update=update)
        return _apply(layout, release, lifecycle, result, update_id=update_id, commits=commits, release_version=version)
    except (ReleaseError, BuildError, store.SealError, OSError) as exc:
        return _finish(result, ABORTED, str(exc), chinese_of(exc))


def _apply(
    layout: Layout, release: Release, lifecycle: Lifecycle, result: ReplayResult, *,
    update_id: str, commits: list[OwnCommit], release_version: str,
) -> ReplayResult:
    """Carry the owner's commits onto the sealed official version, then try it."""
    if not commits:
        return _try_unmodified(release_version, lifecycle, result)

    worktree = layout.work / f"official-{release.name}"
    layout.work.mkdir(parents=True, exist_ok=True)
    _remove_worktree(layout, worktree)
    git_output(layout.repo, "worktree", "add", "--detach", "--force", str(worktree), release.commit)
    try:
        stack = _pick_all(layout, release, worktree, commits, result)
        return _try_with_commits(
            layout, release, lifecycle, result, worktree, stack,
            update_id=update_id, release_version=release_version,
        )
    finally:
        _remove_worktree(layout, worktree)


def _pick_all(
    layout: Layout, release: Release, worktree: Path, commits: list[OwnCommit], result: ReplayResult,
) -> list[_Picked]:
    stack: list[_Picked] = []
    for commit in commits:
        state = _pick(worktree, commit.sha)
        if state == "picked":
            stack.append(_Picked(commit, git_output(worktree, "rev-parse", "HEAD")))
        elif state == "empty":
            result.already_in_release.append(commit)
        else:
            result.saved.append(_save(layout, release, commit, CONFLICT))
    return stack


def _settle(version: str, lifecycle: Lifecycle, result: ReplayResult, verdict: Verdict) -> ReplayResult | None:
    """Activate a version that passed its trial; ``None`` means it did not pass."""
    if not verdict.passed:
        return None
    result.version = version
    activation = lifecycle.activate(version)
    if activation.passed:
        return _finish(result, ACTIVATED)
    return _finish(result, ROLLED_BACK, activation.reason)


def _try_unmodified(version: str, lifecycle: Lifecycle, result: ReplayResult) -> ReplayResult:
    result.replayed = []
    result.attempts += 1
    verdict = lifecycle.trial(version)
    return _settle(version, lifecycle, result, verdict) or _finish(result, ABORTED, verdict.reason)


def _drop_newest(
    layout: Layout, release: Release, worktree: Path, stack: list[_Picked], result: ReplayResult, *, count: int,
) -> None:
    for _ in range(count):
        result.saved.append(_save(layout, release, stack.pop().commit, FAILED_TRIAL))
    tip = stack[-1].tip if stack else release.commit
    git_output(worktree, "reset", "--hard", "--quiet", tip)
    git_output(worktree, "clean", "-fdxq")


def _try_with_commits(
    layout: Layout, release: Release, lifecycle: Lifecycle, result: ReplayResult,
    worktree: Path, stack: list[_Picked], *, update_id: str, release_version: str,
) -> ReplayResult:
    retries = 0
    while stack:
        result.replayed = [entry.commit for entry in stack]
        result.attempts += 1
        try:
            built = lifecycle.build(layout, BuildRequest(
                update_id, stack[-1].tip, worktree=worktree, parent=release_version,
                built_by=f"official {release.name}",
            ))
        except NotEnoughSpace:
            raise  # No commit is to blame, so none is dropped.
        except BuildError as exc:
            verdict, version = Verdict(False, str(exc)), None
        else:
            version = built.version
            verdict = lifecycle.trial(version)
        if version is not None:
            settled = _settle(version, lifecycle, result, verdict)
            if settled is not None:
                return settled
        count = len(stack) if retries >= MAX_DROP_RETRIES else 1
        _drop_newest(layout, release, worktree, stack, result, count=count)
        retries += 1
    return _try_unmodified(release_version, lifecycle, result)
