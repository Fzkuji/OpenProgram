"""Local signing across changed builds: one identity, and no other one takes over.

``codesign`` and ``security`` are stand-ins, as the real ones reach the
person's keychains. The certificate is a real one, made by ``openssl``.
"""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

import pytest

from tests.support.copies import unregister_macos_bundles
from tests.support.signing_stand_ins import Mac

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/release/local-macos-signing.py"


def fixture_app(tmp_path, mac):
    app = tmp_path / "OpenProgram.app"
    for bundle, identifier in ((app, "ai.openprogram.desktop"),
            (app / "Contents/Resources/runtime/OpenProgram.app", "ai.openprogram.runtime")):
        contents = bundle / "Contents"
        (contents / "MacOS").mkdir(parents=True)
        (contents / "Resources").mkdir(exist_ok=True)
        (contents / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": identifier, "CFBundleExecutable": "OpenProgram",
            "CFBundlePackageType": "APPL"}))
        shutil.copyfile("/usr/bin/true", contents / "MacOS/OpenProgram")
        assert mac.tool("codesign", "--force", "--sign", "-", bundle).returncode == 0
    return app


@pytest.mark.skipif(os.name != "posix", reason="file locks and signals of macOS")
def test_local_builds_keep_identity_and_refuse_rotation(tmp_path):
    tmp_path = tmp_path.resolve()
    try:
        _run_local_builds_keep_identity_and_refuse_rotation(tmp_path)
    finally:
        unregister_macos_bundles(tmp_path)


def _run_local_builds_keep_identity_and_refuse_rotation(tmp_path):
    mac = Mac(tmp_path)
    app = fixture_app(tmp_path, mac)
    state = tmp_path / "signing"

    def invoke(action, check=True, state=state):
        return mac.run(SCRIPT, action, "--app", app, "--state-dir", state, check=check)

    invoke("prepare")
    identity = (state / "identity.json").read_bytes()
    invoke("sign")
    requirement = mac.tool("codesign", "-d", "-r-", app).stdout.strip()
    assert requirement.startswith("designated => identifier")
    assert "certificate leaf" in requirement and "cdhash" not in requirement
    for index in range(2):
        invoke("prepare")
        assert (state / "identity.json").read_bytes() == identity
        (app / "Contents/Resources/value").write_text(str(index))
        invoke("sign")
        verification = mac.tool("codesign", "--verify", "--deep", "--strict",
                                "-R", "=" + requirement.partition("=> ")[2], app)
        assert verification.returncode == 0, verification.stderr
    # What each bundle was allowed to do stays in its signature.
    signed = [call["args"] for call in mac.signed() if "--requirements" in call["args"]]
    assert {call[-1] for call in signed} == {str(app), str(app / "Contents/Resources/runtime/OpenProgram.app")}
    assert all("--preserve-metadata=entitlements,flags" in call for call in signed)
    # A second local state cannot take over an already signed application.
    other = tmp_path / "foreign"
    before = (app / "Contents/MacOS/OpenProgram").read_bytes()
    refused = invoke("prepare", check=False, state=other)
    assert refused.returncode != 0 and "foreign" in refused.stderr
    assert (app / "Contents/MacOS/OpenProgram").read_bytes() == before
    assert not (other / "identity.json").exists()
    executable = app / "Contents/MacOS/OpenProgram"
    saved = tmp_path / "external-executable"
    executable.rename(saved)
    executable.symlink_to(saved)
    assert "symlink" in invoke("sign", check=False).stderr
    assert saved.read_bytes() == before
    executable.unlink()
    saved.rename(executable)
    info = app / "Contents/Info.plist"
    original_info = info.read_bytes()
    metadata = plistlib.loads(original_info)
    metadata["CFBundleExecutable"] = "Alternate"
    info.write_bytes(plistlib.dumps(metadata))
    alternate = executable.with_name("Alternate")
    saved.write_bytes(before)
    os.link(saved, alternate)
    assert "executable" in invoke("sign", check=False).stderr
    assert saved.read_bytes() == before
    assert executable.read_bytes() == before
    alternate.unlink()
    info.write_bytes(original_info)
    # Missing key material fails before a new certificate can be generated.
    password = state / "password"
    backup = password.read_bytes()
    password.unlink()
    assert invoke("prepare", check=False).returncode != 0
    assert (state / "identity.json").read_bytes() == identity
    password.write_bytes(backup)
    password.chmod(0o600)
    # Losing the receipt must not create a different identity over a signed App.
    (state / "identity.json").unlink()
    refused = invoke("prepare", check=False)
    assert refused.returncode != 0 and "identity" in refused.stderr.lower()
    assert not (state / "identity.json").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec")
@pytest.mark.parametrize("folder", ["local-signing", "developer-id/TEAM"])
def test_candidate_sandbox_cannot_read_signing_material(tmp_path, monkeypatch, folder):
    from openprogram.operations.self_update.trial.sandbox import _sandbox_profile
    owner = tmp_path / "owner"
    secret = owner / "Library/Application Support/OpenProgram" / folder / "password"
    secret.parent.mkdir(parents=True)
    secret.write_text("fixture-keychain-password")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: owner))
    roots = [tmp_path / name for name in ("candidate", "artifact", "home", "tmp")]
    for root in roots:
        root.mkdir()
    profile = _sandbox_profile(*roots)
    result = subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, "/bin/cat", str(secret)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "fixture-keychain-password" not in result.stdout
