"""The local signer runs without an openprogram package, and its failures
cannot publish private keychain arguments."""
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.operations.self_update.delivery import local_signing

ROOT = Path(__file__).resolve().parents[4]


def test_the_signing_script_needs_no_openprogram_package(tmp_path):
    # -I and -S: neither the working folder nor site-packages is on the path,
    # as with the system Python that scripts/local-instances/install-dev-app.sh uses.
    bare = [sys.executable, "-I", "-S"]
    probe = subprocess.run([*bare, "-c", "import openprogram"], cwd=tmp_path, capture_output=True, timeout=60)
    assert probe.returncode, "openprogram is importable here, so this test shows nothing"
    result = subprocess.run([*bare, str(ROOT / "scripts/release/local-macos-signing.py"), "--help"],
                            cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "prepare" in result.stdout and "sign" in result.stdout


@pytest.mark.parametrize("failure", ["timeout", "exit"])
def test_imported_signer_redacts_private_arguments(monkeypatch, failure):
    secret = "fixture-private-keychain-password"

    def fail(args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 60, stderr=secret)
        return subprocess.CompletedProcess(args, 1, "", secret)

    monkeypatch.setattr(local_signing.subprocess, "run", fail)
    with pytest.raises(RuntimeError) as error:
        local_signing.run("/usr/bin/security", "unlock-keychain", "-p", secret, "/tmp/keychain")
    assert str(error.value) == "local signing failed: security unlock-keychain"
    assert secret not in str(error.value)
    if failure == "timeout":
        assert error.value.__suppress_context__
