"""What the windows ask for: the view settings with the first question, and the names to cover."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import pytest

from openprogram.interfaces.server.routes.settings import config as settings_routes
from openprogram.interfaces.server.routes.settings import interface_view
from tests.support.owner_client import owner_client


@pytest.fixture()
def install(monkeypatch):
    """An install without a stored choice, and the conversations it holds."""
    stored: dict = {}
    rows: list[dict] = []
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: stored)
    monkeypatch.setattr(interface_view, "_began_a_conversation", False)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db",
                        lambda: SimpleNamespace(list_sessions=lambda **_: rows))
    return stored, rows


def _settings() -> dict:
    app = FastAPI()
    settings_routes.register(app)
    answer = owner_client(app).get("/api/settings?scope=interface")
    assert answer.status_code == 200
    return answer.json()


def test_a_new_install_is_asked_and_an_imported_conversation_does_not_count(install):
    _stored, rows = install
    first = _settings()
    assert {row["key"]: row["value"] for row in first["settings"]} == {
        "interface.language": "auto", "interface.view": "full", "interface.hide_personal": False, "editor.vim_mode": False}
    assert first["offer"] is True
    rows.append({"id": "c", "imported_from": "claude-code"})
    assert _settings()["offer"] is True


def test_nobody_is_asked_after_a_choice_or_a_conversation_of_their_own(install):
    stored, rows = install
    stored["interface"] = {"view": "full"}
    assert _settings()["offer"] is False
    stored.clear()
    rows.append({"id": "own"})
    assert _settings()["offer"] is False
    rows.clear()
    assert _settings()["offer"] is False, "this process saw one and does not read the list again"


def test_only_the_owner_is_asked(install, monkeypatch):
    monkeypatch.setattr(settings_routes, "require_owner_route",
                        lambda request, scope: (None, JSONResponse({"error": "forbidden"}, status_code=403)))
    assert _settings()["offer"] is False


def test_names_are_cleaned_and_a_source_that_fails_leaves_out_only_its_own(monkeypatch):
    def broken():
        raise OSError("locked")
        yield ""

    monkeypatch.setattr(interface_view, "_SOURCES", (
        lambda: ["  Anna   Lee ", "ANNA-PC", "work", "ab", "12345", None, "x" * 200],
        broken,
        lambda: ["ANNA-PC", "anna@example.com", "李明", "本机"],
    ))
    assert interface_view.personal_names(lambda: ["Anna's phone"]) == [
        "anna@example.com", "Anna's phone", "Anna Lee", "ANNA-PC", "李明"]


def test_the_name_of_the_git_settings_is_read_from_the_file(monkeypatch, tmp_path):
    monkeypatch.setattr(interface_view.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    (tmp_path / ".gitconfig").write_text('[core]\n\tname = no\n[user]\n\tname = "Anna Lee"\n\temail = a@b.org\n',
                                         encoding="utf-8")
    assert list(interface_view._git_user()) == ["Anna Lee"]


def test_the_accounts_of_git_hosting_are_read_from_their_files(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("openprogram.state.worktree.gitlab_api.accounts",
                        lambda: {"https://gitlab.com": {"user": "anna-lab"}, "https://git.example.org": {}})
    assert list(interface_view._git_hosting()) == ["anna-lab", None]
    (tmp_path / "hosts.yml").write_text(
        "github.com:\n    git_protocol: https\n    users:\n        annalee:\n            oauth_token: x\n"
        "        lee-work:\n    user: annalee\n    oauth_token: x\nghe.example.org:\n    user: \"anna.l\"\n",
        encoding="utf-8")
    assert set(interface_view._git_hosting()) == {"annalee", "lee-work", "anna.l", "anna-lab", None}


def test_the_names_are_for_the_owner_and_are_not_kept_by_the_browser(monkeypatch):
    monkeypatch.setattr(interface_view, "_SOURCES", (lambda: ["ANNA-PC"],))
    app = FastAPI()
    interface_view.register(app)
    app.state.owner_auth = SimpleNamespace(devices=SimpleNamespace(list=lambda: [{"label": "Anna's phone"}, {}]))
    answer = owner_client(app).get("/api/personal-info")
    assert answer.json() == {"names": ["Anna's phone", "ANNA-PC"]}
    assert answer.headers["cache-control"] == "no-store"

    monkeypatch.setattr(interface_view, "require_owner_route",
                        lambda request, scope: (None, JSONResponse({"error": "forbidden"}, status_code=403)))
    assert owner_client(app).get("/api/personal-info").status_code == 403
