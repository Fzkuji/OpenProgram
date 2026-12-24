"""The git commands of the Forge reach the network and sign in, with an environment of their own."""
from __future__ import annotations

import base64
import os
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

import pytest

from openprogram.operations.forge import git_ops
from openprogram.runtime.execution.forge_solver import DefaultForgeRepairRunner


@pytest.fixture
def remote():
    """An HTTP server on this computer that asks for a password and has no repository."""
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.headers.get("Authorization"))
            self.send_response(404 if asked[-1] else 401)
            if not asked[-1]:
                self.send_header("WWW-Authenticate", 'Basic realm="r"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/o/r.git", asked
    server.shutdown()
    server.server_close()


def test_git_connects_and_answers_with_the_credential(remote, tmp_path) -> None:
    url, asked = remote
    # The flags allow https alone; the last value of an option holds.
    with pytest.raises(RuntimeError, match="not found"):
        git_ops._run_git_ephemeral(tmp_path, ["-c", "protocol.http.allow=always", "ls-remote", url],
                                   username="user", password="fixture value")
    assert asked[-1] == "Basic " + base64.b64encode(b"user:fixture value").decode()


def test_the_repair_runners_git_connects(remote, tmp_path) -> None:
    url, asked = remote
    done = DefaultForgeRepairRunner._git(tmp_path, "-c", "protocol.http.allow=always", "ls-remote", url)
    assert done.returncode != 0 and asked, done.stderr


@pytest.mark.skipif(os.name != "nt", reason="Git for Windows writes a checkout with CRLF lines")
def test_a_commit_in_a_checkout_with_crlf_lines_holds_what_changed_and_nothing_else(tmp_path, monkeypatch) -> None:
    (tmp_path / "gitconfig").write_text("[core]\n\tautocrlf = true\n[user]\n\tname = t\n\temail = t@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    repo = tmp_path / "repo"

    def git(*arguments: str) -> bytes:
        return subprocess.run(["git", "-C", str(repo), *arguments], check=True, capture_output=True).stdout

    repo.mkdir()
    git("init", "-q")
    for name in ("changed.txt", "same.txt"):
        (repo / name).write_bytes(b"one\r\ntwo\r\n")
    git("add", ".")
    git("commit", "-q", "-m", "first")
    (repo / "changed.txt").write_bytes(b"one\r\nthree\r\n")
    os.utime(repo / "same.txt", (1, 1))  # so git compares its content
    done = git_ops.commit_workspace_changes(repo, message="second")
    assert done["changed_files"] == ["changed.txt"]
    assert git("show", "HEAD:changed.txt") == b"one\nthree\n"
