"""Which folders an API key may use the git and the pull request actions in."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host import machines
from openprogram.interfaces.server import rbac
from openprogram.interfaces.server.websocket_actions import folder_git, pull_requests
from openprogram.state.store import project as project_package
from openprogram.state.store.project import project_store
from openprogram.state.worktree import manager

FOLDER_ACTIONS = sorted({*folder_git.ACTIONS, *pull_requests.ACTIONS})


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """Two projects here, one on an SSH host, and the home folder that holds them all."""
    home = tmp_path / "home"
    for name in ("mine/pkg", "other", "unregistered", "worktrees/agent"):
        (home / name).mkdir(parents=True)
    projects = [
        project_store.Project(id="mine", name="mine", path=str(home / "mine")),
        project_store.Project(id="other", name="other", path=str(home / "other")),
        project_store.Project(id="far", name="far", path="/srv/app", machine_id="box"),
        project_store.Project(id="default", name="home", path=str(home), is_default=True),
    ]
    monkeypatch.setattr(project_store, "list_projects", lambda: projects)
    monkeypatch.setattr(project_store, "folder_is_here", lambda project: project.machine_id == "local")
    for place in (project_store, project_package):
        monkeypatch.setattr(place, "project_for_session",
                            lambda session: next((item for item in projects if item.id == session), None))
    monkeypatch.setattr(machines, "get_machine", lambda name, cfg=None: SimpleNamespace(id=name, remote_files=True))
    monkeypatch.setattr(manager.get_manager(), "list_worktrees", lambda **_kw: [
        SimpleNamespace(worktree_path=str(home / "worktrees/agent"), parent_session="mine")])
    return home


def may(action, path, machine_id="", **key):
    authority = {"speaker_kind": "api_key", "scopes": ["ws:connect", "chat:read", "files:write"], **key}
    bound = authority.pop("bound", None)
    scope = {"state": {"authority": authority, **({"session_id": bound} if bound else {})}}
    return rbac.authorize_ws_action(scope, action, cmd={"action": action, "path": path, "machine_id": machine_id})[0]


@pytest.mark.parametrize("action", FOLDER_ACTIONS)
def test_a_key_acts_only_in_the_folders_of_its_workspace(folders, action):
    mine = {"workspace_id": "mine"}
    assert may(action, str(folders / "mine"), **mine) and may(action, str(folders / "mine" / "pkg"), **mine)
    for path in ("other", "unregistered", "mine/../other", ""):
        assert not may(action, str(folders / path), **mine), path
    assert not may(action, None, **mine) and not may(action, "mine", **mine)
    # The same folder name on another machine is another folder.
    assert not may(action, "/srv/app", "box", **mine) and may(action, "/srv/app/pkg", "box", workspace_id="far")
    assert not may(action, "/srv/app/../secret", "box", workspace_id="far")
    assert not may(action, "/srv/app", workspace_id="far")


def test_the_owner_acts_in_every_folder(folders):
    owner = {"state": {"authority": {"speaker_kind": "owner"}}}
    assert rbac.authorize_ws_action(owner, "git_pull_request_merge", cmd={"path": str(folders / "other")})[0]


def test_the_home_folder_does_not_give_the_projects_below_it(folders):
    default = {"workspace_id": "default"}
    assert may("git_folder_status", str(folders), **default)
    assert not may("git_folder_status", str(folders / "mine"), **default)
    assert not may("git_folder_status", str(folders / "unregistered"), **default)


def test_an_agents_worktree_goes_with_its_conversation(folders):
    path = str(folders / "worktrees" / "agent" / "src")
    assert may("git_folder_status", path, workspace_id="mine")
    assert not may("git_folder_status", path, workspace_id="other")


def test_a_key_for_one_conversation_acts_in_its_project(folders):
    assert may("git_pull_requests", str(folders / "mine"), session_ids=["mine"])
    assert not may("git_pull_requests", str(folders / "other"), session_ids=["mine"])
    assert not may("git_pull_requests", str(folders / "other"), workspace_id="other", bound="mine")
    assert not may("git_pull_requests", str(folders / "mine"))


def test_a_link_out_of_the_project_leads_nowhere(folders):
    link = Path(folders / "mine" / "link")
    try:
        link.symlink_to(folders / "other", target_is_directory=True)
    except OSError:
        pytest.skip("this account makes no links")
    assert not may("git_pull_requests", str(link), workspace_id="mine")
