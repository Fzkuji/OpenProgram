"""Which service a remote's address is on, and the page of a branch there."""
from __future__ import annotations

import pytest

from openprogram.state.worktree import git_hosts
from openprogram.state.worktree.git_hosts import AZURE, BITBUCKET, GITHUB, GITLAB, host_of


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    kept = {"gitlab": {"servers": [
        {"address": "https://code.example.com/gitlab", "ssh_hosts": ["ssh.example.com"]}, {"address": "https://code.example.com:8443"},
        "not an address", {"address": "http://plain.example.com"}]}}
    monkeypatch.setattr(git_hosts.user_config, "read_config_value", lambda key: kept.get(key))
    monkeypatch.setattr(git_hosts, "glab_config", lambda: {"known.example.com": {}})


@pytest.mark.parametrize("remote,kind,project,page", [
    ("git@github.com:o/r.git", GITHUB, "o/r", "https://github.com/o/r/tree/f/x"),
    ("https://acme.ghe.com/o/r", GITHUB, "o/r", "https://acme.ghe.com/o/r/tree/f/x"),
    ("git@gitlab.com:g/s/p.git", GITLAB, "g/s/p", "https://gitlab.com/g/s/p/-/tree/f/x"),
    ("ssh://git@altssh.gitlab.com:443/g/p.git", GITLAB, "g/p", "https://gitlab.com/g/p/-/tree/f/x"),
    ("https://oauth2:secret@gitlab.com/g/p.git/", GITLAB, "g/p", "https://gitlab.com/g/p/-/tree/f/x"),
    ("https://code.example.com/gitlab/g/p.git", GITLAB, "g/p", "https://code.example.com/gitlab/g/p/-/tree/f/x"),
    ("ssh://git@ssh.example.com:2222/g/p.git", GITLAB, "g/p", "https://code.example.com/gitlab/g/p/-/tree/f/x"),
    ("https://code.example.com:8443/g/p", GITLAB, "g/p", "https://code.example.com:8443/g/p/-/tree/f/x"),
    ("git@gitlab.uni.example:g/p", GITLAB, "g/p", "https://gitlab.uni.example/g/p/-/tree/f/x"),
    ("git@known.example.com:g/p", GITLAB, "g/p", "https://known.example.com/g/p/-/tree/f/x"),
    ("git@bitbucket.org:t/r.git", BITBUCKET, "t/r", "https://bitbucket.org/t/r/branch/f/x"),
    ("https://bitbucket.example.com/scm/ab/r.git", BITBUCKET, "scm/ab/r",
     "https://bitbucket.example.com/projects/AB/repos/r/browse?at=refs%2Fheads%2Ff%2Fx"),
    ("git@ssh.dev.azure.com:v3/org/proj/repo", AZURE, "v3/org/proj/repo", "https://dev.azure.com/org/proj/_git/repo?version=GBf%2Fx"),
    ("https://org.visualstudio.com/proj/_git/repo", AZURE, "proj/_git/repo", "https://org.visualstudio.com/proj/_git/repo?version=GBf%2Fx"),
    ("git@plain.example.com:g/p.git", "", "g/p", "https://plain.example.com/g/p/tree/f/x"),
])
def test_a_remote_names_its_service_and_the_branchs_page(remote, kind, project, page) -> None:
    place = host_of(remote)
    assert (place.kind, place.project, place.branch_page("f/x")) == (kind, project, page)


@pytest.mark.parametrize("remote", ["C:\\repos\\x", "/srv/git/x.git", "../x", "file:///srv/x.git", "C:/repos/x"])
def test_a_folder_is_no_service(remote) -> None:
    assert host_of(remote).kind is None


def test_a_server_is_found_by_the_other_hosts_remotes_name(monkeypatch) -> None:
    server = git_hosts.GitLabServer("https://git.example.com/gitlab", ("old.example.com", "ssh.example.com", "git.example.com:8443"))
    monkeypatch.setattr(git_hosts, "servers", lambda: [server])
    for remote in ("https://old.example.com/g/p.git", "https://old.example.com/gitlab/g/p.git", "git@ssh.example.com:g/p.git",
                   "https://git.example.com:8443/g/p.git", "https://git.example.com/gitlab/g/p"):
        assert (found := git_hosts.host_of(remote)).server == server and found.project == "g/p", remote
    assert git_hosts.host_of("https://git.example.com/other/p.git").server is None


def test_glabs_settings_name_gitlab_com_before_anybody_signed_in(monkeypatch) -> None:
    for name in ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    rows = {"gitlab.com": {"api_protocol": "https", "token": None}, "git.example.com": {"git_protocol": "ssh"}}
    monkeypatch.setattr(git_hosts, "glab_config", lambda: rows)
    assert git_hosts.glab_hosts() == {"git.example.com"}
    rows["gitlab.com"]["user"] = "ann"
    assert git_hosts.glab_hosts() == {"git.example.com", "gitlab.com"}


def test_servers_never_share_a_name_in_the_credential_store() -> None:
    addresses = ("https://git.example.com/a", "https://git.example.com_a", "https://git.example.com/" + "a/" * 80 + "x",
                 "https://git.example.com/" + "a/" * 80 + "y")
    assert len({git_hosts.secret_name(git_hosts.GitLabServer(address)) for address in addresses}) == 4


def test_a_token_is_never_sent_to_an_address_without_https() -> None:
    with pytest.raises(ValueError, match="https"):
        git_hosts.server_at("http://plain.example.com")
    assert git_hosts.server_at("Code.Example.com/gitlab/api/v4/").address == "https://code.example.com/gitlab"
    assert git_hosts.server_at("https://code.example.com/gitlab").ssh_hosts == ("ssh.example.com",)
