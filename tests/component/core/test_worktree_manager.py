"""Unit tests for ``openprogram.state.worktree.manager.WorktreeManager``.

Exercise the state machine, safety guards, and the actual ``git
worktree`` lifecycle against a throwaway repo in pytest's tmp_path.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from openprogram.state.worktree.manager import (
    WorktreeError,
    WorktreeManager,
    _reset_manager_for_tests,
)
from openprogram.state.worktree.store import _store_path, load_worktree
from openprogram.state.worktree.types import WorktreeStatus, can_transition


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "a.txt").write_text("hello\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    """Route ~/.agentic/ to a tmp dir so worktrees.json + the
    worktrees/ directory don't leak between tests / pollute the
    user's real profile."""
    state = tmp_path / "agentic"
    state.mkdir()
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "")
    monkeypatch.setattr(
        "openprogram.state.paths.get_state_dir",
        lambda: state,
    )
    monkeypatch.setattr(
        "openprogram.state.paths.ensure_state_dir",
        lambda: state,
    )
    # ``manager`` imports this symbol by-name at module load — we have
    # to rebind it too or the sessions-git check uses the user's real
    # ~/.agentic.
    monkeypatch.setattr(
        "openprogram.state.paths.get_state_dir",
        lambda: state,
    )
    _reset_manager_for_tests()
    yield state
    _reset_manager_for_tests()


@pytest.fixture
def repo(tmp_path):
    p = tmp_path / "src"
    _init_repo(p)
    return p


def test_create_then_merge_ff_only_lands_files(isolated_state, repo):
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="feat-x")
    assert wt.status == WorktreeStatus.ACTIVE
    assert Path(wt.worktree_path).exists()
    assert wt.branch_name.startswith("op/wt/")
    # Make a change + commit inside the worktree
    new_file = Path(wt.worktree_path) / "b.txt"
    new_file.write_text("new\n")
    subprocess.run(["git", "add", "-A"], cwd=wt.worktree_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "b"],
        cwd=wt.worktree_path, check=True,
    )
    # Merge
    res = mgr.merge_worktree(wt.id, strategy="ff-only", delete_branch=True)
    assert res.status == WorktreeStatus.MERGED
    assert res.merge_sha
    assert (repo / "b.txt").exists()
    # Worktree dir is gone
    assert not Path(wt.worktree_path).exists()


def test_create_worktree_syncs_worktreeinclude(isolated_state, repo):
    (repo / ".worktreeinclude").write_text(".env\n")
    (repo / ".env").write_text("SECRET=1\n")

    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="feat-env")

    assert wt.include_synced == [".env"]
    assert wt.include_failed == []
    assert (Path(wt.worktree_path) / ".env").read_text() == "SECRET=1\n"


def test_create_worktree_without_manifest_has_empty_include_fields(
    isolated_state, repo
):
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="feat-plain")

    assert wt.include_synced == []
    assert wt.include_failed == []


def test_create_rejects_non_git_repo(isolated_state, tmp_path):
    mgr = WorktreeManager()
    bare = tmp_path / "not-a-repo"
    bare.mkdir()
    with pytest.raises(WorktreeError, match="not_a_git_repo"):
        mgr.create_worktree(str(bare))


@pytest.mark.parametrize("own", ["conversations", "projects", "conversations-before"])
def test_create_rejects_a_repository_in_our_own_storage(isolated_state, own):
    sessions_root = isolated_state / own / "sess1"
    sessions_root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=sessions_root, check=True)
    mgr = WorktreeManager()
    with pytest.raises(WorktreeError, match="worktree_in_sessions_dir"):
        mgr.create_worktree(str(sessions_root))


def test_discard_clean_worktree(isolated_state, repo):
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="discard-test")
    res = mgr.discard_worktree(wt.id)
    assert res.status == WorktreeStatus.DISCARDED
    assert not Path(wt.worktree_path).exists()
    # branch is gone too
    rc = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/heads/{wt.branch_name}"],
        cwd=repo, capture_output=True,
    ).returncode
    assert rc != 0


def test_discard_refuses_dirty_without_force(isolated_state, repo):
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="dirty")
    (Path(wt.worktree_path) / "dirty.txt").write_text("uncommitted\n")
    with pytest.raises(WorktreeError, match="worktree_dirty"):
        mgr.discard_worktree(wt.id)
    # force=True succeeds
    res = mgr.discard_worktree(wt.id, force=True)
    assert res.status == WorktreeStatus.DISCARDED


def test_merge_dirty_worktree_refused(isolated_state, repo):
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="dirty-merge")
    (Path(wt.worktree_path) / "x.txt").write_text("uncommitted\n")
    with pytest.raises(WorktreeError, match="worktree_dirty"):
        mgr.merge_worktree(wt.id)
    # Still active, untouched
    cur = mgr.get_worktree(wt.id)
    assert cur is not None
    assert cur.status == WorktreeStatus.ACTIVE
    assert Path(wt.worktree_path).exists()


def test_merge_failure_keeps_worktree_alive(isolated_state, repo):
    """Part 5 #3 invariant: merge failure must NOT destroy the
    worktree. We force a not-fast-forward by committing on main
    *and* on the worktree branch."""
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="ff-conflict")
    # Commit on main (source repo)
    (repo / "main_change.txt").write_text("on main\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "main"],
        cwd=repo, check=True,
    )
    # Commit on worktree
    (Path(wt.worktree_path) / "wt_change.txt").write_text("on wt\n")
    subprocess.run(["git", "add", "-A"], cwd=wt.worktree_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "wt"],
        cwd=wt.worktree_path, check=True,
    )
    with pytest.raises(WorktreeError):
        mgr.merge_worktree(wt.id, strategy="ff-only")
    cur = mgr.get_worktree(wt.id)
    assert cur is not None
    # State machine: committing → back to active on failure
    assert cur.status == WorktreeStatus.ACTIVE
    assert cur.error
    assert Path(wt.worktree_path).exists()


def test_keep_worktree_preserves_dir_and_branch(isolated_state, repo):
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="kept")
    res = mgr.keep_worktree(wt.id)
    assert res.status == WorktreeStatus.KEPT
    assert Path(wt.worktree_path).exists()
    # branch still resolvable
    rc = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/heads/{wt.branch_name}"],
        cwd=repo, capture_output=True,
    ).returncode
    assert rc == 0


def test_state_transition_rejects_illegal_moves():
    # COMPLETED-style states are absorbing in our state machine.
    assert not can_transition(WorktreeStatus.MERGED, WorktreeStatus.ACTIVE)
    assert not can_transition(WorktreeStatus.DISCARDED, WorktreeStatus.MERGED)
    assert not can_transition(WorktreeStatus.KEPT, WorktreeStatus.ACTIVE)
    # Legal moves
    assert can_transition(WorktreeStatus.ACTIVE, WorktreeStatus.COMMITTING)
    assert can_transition(WorktreeStatus.COMMITTING, WorktreeStatus.MERGED)
    assert can_transition(WorktreeStatus.COMMITTING, WorktreeStatus.ACTIVE)
    assert can_transition(WorktreeStatus.ACTIVE, WorktreeStatus.DISCARDED)
    assert can_transition(WorktreeStatus.ACTIVE, WorktreeStatus.KEPT)


def test_list_and_get_worktree(isolated_state, repo):
    mgr = WorktreeManager()
    wt1 = mgr.create_worktree(str(repo), label="one")
    wt2 = mgr.create_worktree(str(repo), label="two", parent_session="sess-A")
    rows = mgr.list_worktrees()
    ids = {w.id for w in rows}
    assert wt1.id in ids and wt2.id in ids
    # parent_session filter
    sess_rows = mgr.list_worktrees(parent_session="sess-A")
    assert [w.id for w in sess_rows] == [wt2.id]
    # find_active_for_session
    assert mgr.find_active_for_session("sess-A").id == wt2.id
    # get by id
    g = mgr.get_worktree(wt1.id)
    assert g is not None and g.id == wt1.id


def test_a_job_bound_worktree_is_not_the_session_working_tree(isolated_state, repo):
    mgr = WorktreeManager()
    own = mgr.create_worktree(str(repo), label="own", parent_session="sess-A")
    repair = mgr.create_worktree(str(repo), label="repair", parent_session="sess-A",
                                 parent_job="self-update:su_x:repair:1")
    assert {w.id for w in mgr.list_worktrees(parent_session="sess-A")} == {own.id, repair.id}
    assert mgr.find_active_for_session("sess-A").id == own.id


def test_persistence_round_trip(isolated_state, repo):
    """Worktree state should survive a fresh manager instance, as
    long as the same store path is in play."""
    mgr1 = WorktreeManager()
    wt = mgr1.create_worktree(str(repo), label="persist")
    # Construct a new manager — singleton bypass.
    mgr2 = WorktreeManager()
    found = mgr2.get_worktree(wt.id)
    assert found is not None
    assert found.id == wt.id
    assert found.worktree_path == wt.worktree_path
    # The worktrees.json lives in the isolated state dir.
    assert _store_path().exists()
    blob = _store_path().read_text()
    assert wt.id in blob


def test_legacy_parent_task_field_is_migrated(isolated_state):
    path = _store_path()
    path.write_text(json.dumps({
        "version": 1,
        "worktrees": {
            "w_legacy": {
                "id": "w_legacy",
                "source_repo": "/repo",
                "worktree_path": "/repo-wt",
                "branch_name": "legacy",
                "parent_task": "t_legacy",
            },
        },
    }))

    worktree = load_worktree("w_legacy")

    assert worktree is not None
    assert worktree.parent_job == "t_legacy"
    migrated = json.loads(path.read_text())
    assert migrated["worktrees"]["w_legacy"]["parent_job"] == "t_legacy"
    assert "parent_task" not in migrated["worktrees"]["w_legacy"]


# create_worktree(pr=...) — PR-number worktree creation


def _stub_fetch_pr_branch(monkeypatch, *, source_repo: Path):
    """Replace ``fetch_pr_branch`` with a fake that creates a real
    local branch on the tmp repo (pointing at HEAD), so the subsequent
    real ``git worktree add`` in the manager succeeds. Records calls
    for assertions."""
    calls: list[dict] = []

    def fake(pr_number, *, source_repo: str, local_branch: str, remote: str = "origin"):
        calls.append({
            "pr_number": pr_number, "source_repo": source_repo,
            "local_branch": local_branch,
        })
        subprocess.run(
            ["git", "branch", local_branch], cwd=source_repo, check=True,
        )
        from openprogram.state.worktree.pull_request_reference import PrInfo
        return PrInfo(
            number=pr_number, head_ref_name="feature",
            is_cross_repository=False, head_owner=None,
        )

    monkeypatch.setattr("openprogram.state.worktree.manager.fetch_pr_branch", fake)
    return calls


def test_create_worktree_from_pr_number(isolated_state, repo, monkeypatch):
    calls = _stub_fetch_pr_branch(monkeypatch, source_repo=repo)
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), pr="123")
    assert wt.pr_number == 123
    assert wt.branch_name.startswith("op/wt/pr-123-")
    assert Path(wt.worktree_path).exists()
    assert calls == [{
        "pr_number": 123, "source_repo": str(repo),
        "local_branch": wt.base_ref,
    }]


def test_create_worktree_from_pr_hash_and_url_forms_parse_same_number(
    isolated_state, repo, monkeypatch,
):
    _stub_fetch_pr_branch(monkeypatch, source_repo=repo)
    mgr = WorktreeManager()
    wt_hash = mgr.create_worktree(str(repo), pr="#124")
    assert wt_hash.pr_number == 124
    wt_url = mgr.create_worktree(
        str(repo), pr="https://github.com/o/r/pull/125",
    )
    assert wt_url.pr_number == 125


def test_create_worktree_duplicate_pr_returns_existing_path_error(
    isolated_state, repo, monkeypatch,
):
    _stub_fetch_pr_branch(monkeypatch, source_repo=repo)
    mgr = WorktreeManager()
    first = mgr.create_worktree(str(repo), pr="7")
    with pytest.raises(WorktreeError, match="pr_worktree_exists") as exc:
        mgr.create_worktree(str(repo), pr="7")
    assert first.id in str(exc.value)
    assert first.worktree_path in str(exc.value)


def test_create_worktree_pr_ref_error_surfaces_as_worktree_error(
    isolated_state, repo, monkeypatch,
):
    def boom(*args, **kwargs):
        from openprogram.state.worktree.pull_request_reference import PrRefError
        raise PrRefError("gh_not_found: the GitHub CLI (`gh`) is required")

    monkeypatch.setattr("openprogram.state.worktree.manager.fetch_pr_branch", boom)
    mgr = WorktreeManager()
    with pytest.raises(WorktreeError, match="pr_ref_error.*gh_not_found"):
        mgr.create_worktree(str(repo), pr="1")


def test_create_worktree_rejects_invalid_pr_ref(isolated_state, repo):
    mgr = WorktreeManager()
    with pytest.raises(WorktreeError, match="pr_ref_error"):
        mgr.create_worktree(str(repo), pr="not-a-pr")


def test_create_worktree_rolls_back_git_artifacts_on_save_failure(isolated_state, repo, monkeypatch):
    from openprogram.state.worktree import manager as wt_mgr

    mgr = WorktreeManager()
    monkeypatch.setattr(wt_mgr, "save_worktree", lambda _wt: (_ for _ in ()).throw(RuntimeError("disk full")))

    with pytest.raises(RuntimeError, match="disk full"):
        mgr.create_worktree(str(repo), label="rollback-probe", branch_name="op/wt/rollback-probe")

    rc, branches, _ = wt_mgr._run_git("branch", "--list", "op/wt/rollback-probe", cwd=str(repo))
    assert rc == 0 and branches.strip() == ""
    rc_wt, wt_list, _ = wt_mgr._run_git("worktree", "list", "--porcelain", cwd=str(repo))
    assert rc_wt == 0 and "rollback-probe" not in wt_list


@pytest.fixture
def long_repo(tmp_path):
    """A repository that fits in its own folder and holds a path of 221 characters."""
    source = tmp_path / "s"
    _init_repo(source)
    name = "/".join(["directory-of-thirty-six-characters-x"] * 5 + ["file-with-a-name-of-thirty.txt"])
    # Put in the index alone: the folder of this test run may itself be long.
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=source, input=b"long\n",
                          capture_output=True, check=True).stdout.decode().strip()
    subprocess.run(["git", "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}"], cwd=source, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "long"], cwd=source, check=True)
    return source, name


def _config(repo: Path) -> str:
    return subprocess.run(["git", "config", "--local", "--get", "core.longpaths"], cwd=repo,
                          capture_output=True, text=True).stdout.strip()


def test_a_worktree_checks_out_files_with_long_paths(isolated_state, long_repo, tmp_path):
    from openprogram.host._platform.filesystem import deep_directory

    source, name = long_repo
    folder = tmp_path / "worktrees" / ("w" * 60)
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(source), label="long", destination=str(folder))
    file = deep_directory(folder) / Path(name)
    assert len(str(folder / name)) > 260 and file.read_text() == "long\n"
    assert mgr.summarize(wt)["dirty"] is False

    # A command typed there, without the option, reaches the file as well.
    file.write_text("changed\n")
    subprocess.run(["git", "commit", "-q", "-a", "-m", "change"], cwd=folder, check=True)
    assert mgr.summarize(wt)["commits"] == 1
    mgr.discard_worktree(wt.id, force=True, delete_branch=True)
    assert not deep_directory(folder).exists()


def test_long_paths_are_configured_only_for_a_worktree_that_needs_them(isolated_state, repo, long_repo, tmp_path):
    WorktreeManager().create_worktree(str(repo), label="short")
    assert _config(repo) == ""
    source, _name = long_repo
    subprocess.run(["git", "config", "core.longpaths", "false"], cwd=source, check=True)
    WorktreeManager().create_worktree(str(source), label="set", destination=str(tmp_path / ("x" * 80)))
    assert _config(source) == "false", "what the user set stays"


# What Git ignores in a worktree that is removed


def _with_results(mgr, repo, **files):
    """A clean worktree with files Git ignores, some of which are made again."""
    (repo / ".gitignore").write_text("runs/\nnode_modules/\n.env\n*.csv\n__pycache__/\n")
    (repo / ".worktreeinclude").write_text(".env\n")
    (repo / ".env").write_text("SECRET=1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "ignore"], cwd=repo, check=True)
    wt = mgr.create_worktree(str(repo), label="results")
    for name, text in {"node_modules/a/index.js": "1", "pkg/__pycache__/a.pyc": "1", **files}.items():
        path = Path(wt.worktree_path, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return wt


@pytest.mark.parametrize("end", ["merge", "discard", "discard for a person"])
def test_what_git_ignores_goes_to_the_trash_and_is_named(isolated_state, repo, monkeypatch, end):
    from openprogram.host.sandbox import recoverable_delete

    base = isolated_state / "trash"
    monkeypatch.setattr(recoverable_delete, "trash_base", lambda: base)
    mgr = WorktreeManager()
    wt = _with_results(mgr, repo, **{"runs/one/loss.txt": "0.1", "pkg/scores.csv": "7"})
    assert mgr.holds_work(wt)
    if end == "merge":
        done = mgr.merge_worktree(wt.id)
    elif end == "discard":
        done = mgr.discard_worktree(wt.id)
    else:
        (Path(wt.worktree_path) / "dirty.txt").write_text("dropped")
        done = mgr.discard_worktree(wt.id, force=True, keep_results=True)
    assert not Path(wt.worktree_path).exists()
    kept = load_worktree(wt.id)
    assert kept.results == done.results == ["pkg/scores.csv", "runs"] and kept.results_at == "trash"
    rows = recoverable_delete.list_deleted(trash_base=base)
    assert {Path(row["original_path"]).name for row in rows} == {"scores.csv", "runs"}
    assert all(row["origin"]["worktree_id"] == wt.id for row in rows)
    back = recoverable_delete.restore_deleted_anywhere(
        next(row["id"] for row in rows if row["original_path"].endswith("runs")), trash_base=base)
    assert back == repo / "runs" and (back / "one" / "loss.txt").read_text() == "0.1"


def test_the_folder_stays_when_the_trash_cannot_hold_the_results(isolated_state, repo, monkeypatch):
    from openprogram.host.sandbox import recoverable_delete

    def full(*_args, **_options):
        raise OSError("no room")

    monkeypatch.setattr(recoverable_delete, "move_to_trash", full)
    mgr = WorktreeManager()
    wt = _with_results(mgr, repo, **{"runs/loss.txt": "0.1"})
    done = mgr.merge_worktree(wt.id, delete_branch=True)
    assert done.status == WorktreeStatus.MERGED
    assert done.results == ["runs"] and done.results_at == wt.worktree_path
    assert (Path(wt.worktree_path) / "runs" / "loss.txt").read_text() == "0.1"


def test_what_was_moved_before_one_failed_is_named_as_in_the_trash(isolated_state, repo, monkeypatch):
    from openprogram.host.sandbox import recoverable_delete
    from openprogram.state.worktree import results

    base = isolated_state / "trash"
    monkeypatch.setattr(recoverable_delete, "trash_base", lambda: base)
    move = recoverable_delete.move_to_trash

    def second_fails(path, **options):
        if Path(path).name == "runs":
            raise OSError("in use")
        return move(path, **options)

    monkeypatch.setattr(recoverable_delete, "move_to_trash", second_fails)
    mgr = WorktreeManager()
    wt = _with_results(mgr, repo, **{"runs/loss.txt": "0.1", "pkg/scores.csv": "7"})
    done = mgr.merge_worktree(wt.id)
    assert load_worktree(wt.id).results_in_trash == done.results_in_trash == ["pkg/scores.csv"]
    assert done.results == ["runs", "pkg/scores.csv"] and done.results_at == wt.worktree_path
    kept, moved = results.told(done).split("because of them.")
    assert "runs" in kept and wt.worktree_path in kept and "scores.csv" not in kept
    assert "pkg/scores.csv" in moved and "trash" in moved
    assert (Path(wt.worktree_path) / "runs" / "loss.txt").exists()
    assert [row["origin"]["worktree_id"] for row in recoverable_delete.list_deleted(trash_base=base)] == [wt.id]


def test_only_what_is_made_again_holds_no_work(isolated_state, repo):
    mgr = WorktreeManager()
    wt = _with_results(mgr, repo)
    assert not mgr.holds_work(wt)
    done = mgr.discard_worktree(wt.id)
    assert done.results == [] and not Path(wt.worktree_path).exists()


def test_the_snapshots_of_a_worktree_go_with_it(isolated_state, repo):
    from openprogram.state.store.snapshot import project_snapshots

    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="snapshots")
    project_snapshots.drop(project_snapshots.take(wt.worktree_path, "s", "t", wait=60))
    store = project_snapshots.open_store(wt.worktree_path)
    assert (store.folder / "folder.json").exists()
    mgr.discard_worktree(wt.id)
    assert not (store.folder / "folder.json").exists()


def test_prepare_and_open_pr_commits_without_git_identity(isolated_state, repo, monkeypatch):
    """``prepare_and_open_pr`` passes fallback identity to ``git commit`` in clean environments."""
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="pr-clean-env")
    (Path(wt.worktree_path) / "feature.py").write_text("x = 42\n", encoding="utf-8")

    # Remove local repo identity, disallow OS GECOS synthesis, and block global/system config.
    subprocess.run(["git", "config", "--unset-all", "user.name"], cwd=repo, check=False)
    subprocess.run(["git", "config", "--unset-all", "user.email"], cwd=repo, check=False)
    subprocess.run(["git", "config", "user.useConfigOnly", "true"], cwd=repo, check=True)
    for var in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(isolated_state / "empty-home"))
    (isolated_state / "empty-home").mkdir(exist_ok=True)

    # Confirm git truly lacks committer identity in this worktree.
    ident_check = subprocess.run(
        ["git", "var", "GIT_COMMITTER_IDENT"],
        cwd=wt.worktree_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert ident_check.returncode != 0

    gh_calls: list[list[str]] = []

    def fake_gh(cmd, **_kwargs):
        gh_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/o/r/pull/99\n", stderr="")

    res = mgr.prepare_and_open_pr(
        wt.id,
        title="Add feature",
        body="Auto-committed in clean env",
        commit_message="feat: add feature",
        push=False,
        gh_runner=fake_gh,
    )

    assert res["opened"] is True
    assert res["pr_url"] == "https://github.com/o/r/pull/99"
    assert gh_calls and gh_calls[0][:3] == ["gh", "pr", "create"]
    log_out = subprocess.run(
        ["git", "log", "-1", "--format=%s|%an|%ae"],
        cwd=wt.worktree_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.strip()
    assert log_out == "feat: add feature|OpenProgram|agent@openprogram.local"
