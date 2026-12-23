"""The Codex used is the one the user installed: the setting, else PATH."""
import os
import sys

from openprogram.runtime.harnesses.claude_code import client as claude
from openprogram.runtime.harnesses.codex import client


def _fake(path, version):
    if sys.platform == "win32":
        path = path.with_name(path.name + ".cmd")
        path.write_text(f"@echo codex-cli {version}\n")
        return str(path)
    path.write_text(f"#!/bin/sh\necho 'codex-cli {version}'\n")
    path.chmod(0o755)
    return str(path)


def test_codex_on_path_is_used(tmp_path, monkeypatch):
    found = _fake(tmp_path / "codex", "0.172.0")
    monkeypatch.delenv("OPENPROGRAM_CODEX_BINARY", raising=False)
    monkeypatch.setattr("openprogram.state.user.config.read_config_value", lambda _key: None)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert os.path.normcase(client.binary_path()) == os.path.normcase(found)
    assert client.binary_version(found) == "0.172.0"


def test_setting_overrides_path(tmp_path, monkeypatch):
    chosen = _fake(tmp_path / "mine", "0.1.0")
    monkeypatch.setenv("OPENPROGRAM_CODEX_BINARY", chosen)
    assert client.binary_path() == chosen


def test_nothing_installed_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENPROGRAM_CODEX_BINARY", raising=False)
    monkeypatch.setattr("openprogram.state.user.config.read_config_value", lambda _key: None)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr(claude, "_login_dirs", lambda: [])  # what is installed on this computer
    monkeypatch.setattr(claude, "_tool_dirs", lambda: [])
    assert client.binary_path() is None
