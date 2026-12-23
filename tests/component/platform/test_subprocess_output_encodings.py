"""Output of another program that is not UTF-8 is read, not lost.

In Python's UTF-8 mode a text pipe decodes strictly: on Windows one byte of
the code page leaves the whole output ``None``, elsewhere the call raises.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from openprogram.host._platform import processes


def _writes(data: bytes, *, stream: str = "stdout", code: int = 0) -> list[str]:
    return [sys.executable, "-I", "-c",
            f"import sys; sys.{stream}.buffer.write({data!r}); sys.{stream}.flush(); sys.exit({code})"]


def test_git_output_in_another_encoding_is_kept(tmp_path):
    from openprogram.state.worktree import manager

    code, out, _err = manager._run_git("-c", "alias.say=!printf 'done \\262\\342'", "say", cwd=str(tmp_path))
    assert code == 0 and out.startswith("done ")


def test_a_failed_web_build_shows_what_npm_said(tmp_path):
    from openprogram.interfaces.server import frontend

    with pytest.raises(RuntimeError, match="no such module"):
        frontend._run(_writes(b"no such module: \xb2\xe2", stream="stderr", code=1), tmp_path, "npm run build")


def test_a_failed_build_step_is_told_in_the_code_page_of_powershell(tmp_path, monkeypatch):
    import os

    from openprogram.operations.self_update.versions import build
    from openprogram.state.files import text_encoding

    monkeypatch.setattr(text_encoding, "_FALLBACK", "cp936")
    command = _writes("找不到路径".encode("cp936"), stream="stderr", code=1)
    with pytest.raises(build.BuildError, match="找不到路径"):
        build._run(command, environment=dict(os.environ), cwd=tmp_path, what="building the base")


def test_a_credential_helper_may_write_a_byte_order_mark():
    from openprogram.models.auth.methods import credential_process as helpers

    config = helpers.CredentialProcessConfig(command=_writes(b"\xef\xbb\xbftoken"))
    assert asyncio.run(helpers._run_helper(config)) == "token"


@pytest.mark.skipif(sys.platform != "win32", reason="the OEM code page")
def test_a_credential_helper_may_write_in_the_consoles_code_page():
    from openprogram.models.auth.methods import credential_process as helpers

    config = helpers.CredentialProcessConfig(command=_writes("Zoé token".encode("oem")))
    assert asyncio.run(helpers._run_helper(config)) == "Zoé token"


@pytest.mark.parametrize("module", ["host.security.remote_access", "models.gateway.agents.wsl_net"])
def test_ipconfig_is_read_in_the_oem_code_page(monkeypatch, module):
    """The bytes of this adapter name in code page 936 are also valid UTF-8."""
    import importlib

    reader = importlib.import_module(f"openprogram.{module}")
    answer = subprocess.CompletedProcess(["ipconfig"], 0, "Ethernet adapter 学习:\r\n".encode("cp936"), b"")
    monkeypatch.setattr(reader.subprocess, "run", lambda *args, **options: answer)
    monkeypatch.setattr(processes, "_oem_codec", lambda: "cp936")
    if module.endswith("wsl_net"):
        monkeypatch.setattr(reader, "on", lambda: True)
        monkeypatch.setattr(reader, "_ipconfig_state", {"at": 0.0, "text": ""})
    with monkeypatch.context() as patched:
        patched.setattr(sys, "platform", "win32")
        text = reader._ipconfig() if module.endswith("wsl_net") else reader._windows_ipconfig_text()
    assert "学习" in text
