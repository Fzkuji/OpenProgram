"""Project menu actions preserve files, ownership, and the source Git checkout."""
import asyncio
import subprocess
import pytest
from openprogram.state.store.project import project_store as store
from openprogram.interfaces.server.websocket_actions import project as actions
from tests.support.conversations import put_in_project, use_state
from .test_project_metadata import WS


def invoke(action, project_id, **payload):
    ws = WS()
    asyncio.run(actions.ACTIONS[action](ws, {"action": action, "project_id": project_id, **payload}))
    return ws.sent[-1]["data"]


def test_hide_restore_preserves_files_and_bindings(tmp_path, monkeypatch):
    use_state(monkeypatch, tmp_path / "state")
    source = tmp_path / "project"
    source.mkdir()
    (source / "file").write_text("keep")
    p = store.resolve_project(source)
    put_in_project("chat", p.id)
    assert invoke("remove_project", p.id)["ok"]
    assert store.get_project(p.id).hidden
    assert store.project_for_session("chat").id == p.id
    assert (source / "file").read_text() == "keep"
    assert invoke("restore_project", p.id)["ok"]
    assert not store.get_project(p.id).hidden
    invoke("remove_project", p.id)
    assert not store.resolve_project(source).hidden
    assert not invoke("remove_project", store.get_default_project().id)["ok"]
    assert not invoke("remove_project", "missing")["ok"]


def test_archive_persists_only_project_sessions_and_reports_partial_failure(tmp_path, monkeypatch):
    from openprogram.runtime.context import session_database
    kept = use_state(monkeypatch, tmp_path / "state")
    p = store.resolve_project(tmp_path)
    for updated_at, sid in enumerate(("gone", "b", "a"), 1):    # the newest is archived first
        put_in_project(sid, p.id)
        kept.update_session(sid, updated_at=updated_at)
    rows = {sid:{"id":sid} for sid in ("a", "b", "outside")}
    class DB:
        fail = False
        conversations_path = tmp_path / "state" / "conversations"
        def get_session(self, sid): return rows.get(sid)
        def update_session(self, sid, **fields):
            if self.fail and sid == "b": raise OSError("disk failure")
            rows[sid].update(fields)
    db=DB()
    monkeypatch.setattr(session_database, "default_db", lambda:db)
    db.fail=True
    result=invoke("archive_project_chats", p.id)
    assert not result["ok"] and result["session_ids"]==["a"]
    assert "archived" not in rows["b"]
    db.fail=False
    assert invoke("archive_project_chats", p.id)["ok"]
    assert rows["a"]["archived"] and rows["b"]["archived"]
    assert "archived" not in rows["outside"]


def test_worktree_real_git_and_retry(tmp_path, monkeypatch):
    use_state(monkeypatch, tmp_path / "state")
    source=tmp_path / "source"; source.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(source), *args],check=True,capture_output=True,text=True).stdout.strip()
    git("init");git("-c","user.name=Test","-c","user.email=test@example.test","commit","--allow-empty","-m","initial")
    (source / "dirty").write_text("untouched")
    before=git("status","--porcelain")
    p=store.resolve_project(source)
    target=tmp_path / "new worktree"
    result=invoke("create_project_worktree",p.id,path=str(target),branch="codex/sidebar-test")
    assert result["ok"],result
    assert (target / ".git").is_file()
    assert not (target / "dirty").exists()
    assert git("status","--porcelain")==before
    again=invoke("create_project_worktree",p.id,path=str(target),branch="codex/sidebar-test")
    assert again["ok"] and again["project"]["id"]==result["project"]["id"]
    assert not invoke("create_project_worktree",p.id,path=str(target),branch="other")["ok"]
    for path,branch in ((str(source / "nested"),"nested"),("relative","relative"),(str(tmp_path / "invalid"),"--detach")):
        assert not invoke("create_project_worktree",p.id,path=path,branch=branch)["ok"]
    assert store.get_project(p.id).path==str(source)


def test_archiving_the_home_project_includes_chats_without_a_project(tmp_path, monkeypatch):
    from openprogram.runtime.context import session_database
    use_state(monkeypatch, tmp_path / "state")
    home=store.get_default_project()
    project=store.resolve_project(tmp_path)
    put_in_project("other", project.id)
    put_in_project("unbound", "a-project-that-is-gone")
    rows={sid:{"id":sid} for sid in ("unbound", "other")}
    class DB:
        conversations_path = tmp_path / "state" / "conversations"
        def list_sessions(self, **kw): return list(rows.values())
        def get_session(self, sid): return rows.get(sid)
        def update_session(self, sid, **fields): rows[sid].update(fields)
    monkeypatch.setattr(session_database, "default_db", lambda:DB())
    stopped=[]
    monkeypatch.setattr("openprogram.runtime.conversation.always_on.runtime.archive_changed", lambda sid, archived: stopped.append((sid, archived)))
    result=invoke("archive_project_chats", home.id)
    assert result["ok"] and result["session_ids"]==["unbound"]
    assert rows["unbound"]["archived"] and "archived" not in rows["other"]
    assert stopped == [("unbound", True)]


def test_archiving_a_project_again_does_not_stop_a_goal_someone_resumed(tmp_path, monkeypatch):
    from openprogram.runtime.context import session_database
    use_state(monkeypatch, tmp_path / "state")
    home=store.get_default_project()
    put_in_project("done", home.id)
    rows={"done":{"id":"done","archived":True}}
    class DB:
        conversations_path = tmp_path / "state" / "conversations"
        def list_sessions(self, **kw): return list(rows.values())
        def get_session(self, sid): return rows.get(sid)
        def update_session(self, sid, **fields): rows[sid].update(fields)
    monkeypatch.setattr(session_database, "default_db", lambda:DB())
    stopped=[]
    monkeypatch.setattr("openprogram.runtime.conversation.always_on.runtime.archive_changed", lambda sid, archived: stopped.append((sid, archived)))
    assert invoke("archive_project_chats", home.id)["ok"]
    assert stopped == []


def test_subfolder_project_worktree_cannot_modify_containing_checkout(tmp_path, monkeypatch):
    use_state(monkeypatch, tmp_path / "state")
    repo=tmp_path / "repo";repo.mkdir()
    def git(*args):
        return subprocess.run(["git","-C",str(repo),*args],check=True,capture_output=True,text=True).stdout.strip()
    git("init");git("-c","user.name=Test","-c","user.email=test@example.test","commit","--allow-empty","-m","initial")
    sub=repo / "sub";sub.mkdir()
    p=store.resolve_project(sub)
    before=git("status","--porcelain")
    result=invoke("create_project_worktree",p.id,path=str(repo / "new-worktree"),branch="codex/nested")
    assert not result["ok"] and "outside" in result["error"]
    assert not (repo / "new-worktree").exists()
    assert not git("branch", "--list", "codex/nested")
    assert git("status","--porcelain")==before


def _repo_with_files(root):
    root.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init")
    for i in range(20):
        (root / f"f{i}").write_text(str(i))
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "initial")
    return git


def test_worktree_reports_its_stages(tmp_path, monkeypatch):
    use_state(monkeypatch, tmp_path / "state")
    _repo_with_files(tmp_path / "source")
    p = store.resolve_project(tmp_path / "source")
    seen = []
    store.create_project_worktree(p.id, str(tmp_path / "copy"), "op/copy", progress=lambda stage, pct: seen.append((stage, pct)))
    assert seen[0] == ("branch", None) and seen[-1] == ("open", None)
    assert ("checkout", 0) in seen and ("checkout", 100) in seen
    assert (tmp_path / "copy" / "f19").read_text() == "19"


def test_stopping_a_worktree_removes_the_folder_and_branch(tmp_path, monkeypatch):
    import threading
    use_state(monkeypatch, tmp_path / "state")
    git = _repo_with_files(tmp_path / "source")
    p = store.resolve_project(tmp_path / "source")
    cancel = threading.Event()

    def progress(stage, pct):
        if stage == "checkout":
            cancel.set()

    with pytest.raises(store.WorktreeStopped):
        store.create_project_worktree(p.id, str(tmp_path / "copy"), "op/stopped", progress=progress, cancel=cancel)
    assert not (tmp_path / "copy").exists()
    assert not git("branch", "--list", "op/stopped")
    assert "copy" not in git("worktree", "list")


def test_a_worktree_with_a_long_or_non_ascii_path_is_checked_out_and_recognized(tmp_path, monkeypatch):
    from openprogram.host._platform.filesystem import deep_directory

    use_state(monkeypatch, tmp_path / "state")
    git = _repo_with_files(tmp_path / "s")
    name = "/".join(["directory-of-thirty-six-characters-x"] * 5 + ["file.txt"])
    git("update-index", "--add", "--cacheinfo", f"100644,{git('rev-parse', 'HEAD:f7')},{name}")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "long")
    p = store.resolve_project(tmp_path / "s")
    target = tmp_path / ("\u5de5\u4f5c " + "w" * 60)
    created = store.create_project_worktree(p.id, str(target), "op/long")
    assert (deep_directory(target) / name).read_text() == "7"
    assert store.create_project_worktree(p.id, str(target), "op/long").id == created.id
