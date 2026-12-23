"""Release signing has its keychain on the keychain search list only while codesign signs."""
from __future__ import annotations

import base64
import os
from pathlib import Path
import plistlib
import signal

import pytest

from tests.support.signing_stand_ins import WAITS_FOR_NOTHING, Mac

pytestmark = pytest.mark.skipif(os.name != "posix", reason="file locks and signals of macOS")
ROOT = Path(__file__).resolve().parents[4]
CI, RELEASE = ROOT / "scripts/release/ci-sign-macos.py", ROOT / "scripts/release/sign-macos-release.py"
SECRETS = {"MAC_CSC_LINK": base64.b64encode(b"identity").decode(), "MAC_CSC_KEY_PASSWORD": "fixture-csc-password",
           "APPLE_ID": "release@example.invalid", "APPLE_APP_SPECIFIC_PASSWORD": "fixture-app-password",
           "APPLE_TEAM_ID": "TEAM123456"}
IDENTITY = "Developer ID Application: Example"


@pytest.fixture
def mac(tmp_path) -> Mac:
    return Mac(tmp_path.resolve())


@pytest.fixture
def runner(tmp_path) -> dict[str, str]:
    (tmp_path / "runner").mkdir()
    return {"RUNNER_TEMP": str(tmp_path.resolve() / "runner")}


@pytest.fixture
def app(tmp_path) -> Path:
    app = tmp_path.resolve() / "staged" / "OpenProgram.app"
    (app / "Contents/MacOS").mkdir(parents=True)
    (app / "Contents/MacOS/OpenProgram").write_bytes(bytes.fromhex("cffaedfe") + b"\0" * 60)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "ai.openprogram.desktop", "CFBundleShortVersionString": "1.2.3"}))
    return app


def keychain(runner: dict[str, str]) -> str:
    return runner["RUNNER_TEMP"] + "/openprogram-ci-signing/signing.keychain-db"


def test_a_job_has_it_on_the_list_only_for_codesign(mac, runner, app, tmp_path) -> None:
    before, ours = mac.list, keychain(runner)
    mac.run(CI, "setup", **runner, **SECRETS)
    assert mac.list == before and not mac.read()["keychains"][ours]["locks_itself"]

    mac.run(CI, "sign", "--app", app, "--output", tmp_path / "out", "--arch", "arm64", **runner,
            OPENPROGRAM_SIGNING_IDENTITY=IDENTITY)
    signed = mac.signed()
    assert len(signed) >= 2, "the App and the DMG"
    assert all(call["list"] == [*before, ours] and ours in call["args"] for call in signed)
    notarized = mac.calls("xcrun", "notarytool")
    assert notarized and all(call["list"] == before and ours in call["args"] for call in notarized)

    # The list is changed while the job runs; no step writes an earlier copy over it.
    mac.write(list=["/new.keychain", *before])
    mac.run(CI, "cleanup", **runner)
    assert mac.list == ["/new.keychain", *before] and mac.read()["keychains"] == {}
    assert not Path(ours).parent.exists()


@pytest.mark.parametrize("step", ["create-keychain", "import", "set-key-partition-list", "store-credentials"])
def test_a_setup_that_fails_leaves_the_list_and_no_key(mac, runner, step) -> None:
    before = mac.list
    mac.fail(step, "refused for fixture-csc-password and fixture-app-password")
    # The last one is tried again after 20 and 40 seconds.
    failed = mac.run(CI, "setup", check=False, **runner, **SECRETS, **{WAITS_FOR_NOTHING: "1"})
    assert failed.returncode == 1 and "fixture-" not in failed.stderr
    assert mac.list == before and mac.read()["keychains"] == {}
    assert not Path(keychain(runner)).parent.exists()


def test_a_cancelled_job_leaves_neither(mac, runner) -> None:
    before = mac.list
    mac.hold("store-credentials")
    setup = mac.start(CI, "setup", **runner, **SECRETS)
    mac.held()
    os.killpg(setup.pid, signal.SIGTERM)
    setup.communicate(timeout=60)
    assert setup.returncode != 0 and mac.list == before and mac.read()["keychains"] == {}


def test_a_release_from_this_computer_takes_the_keychain_of_its_folder(mac, app, tmp_path) -> None:
    folder = mac.home / "Library/Application Support/OpenProgram/developer-id/TEAM"
    ours, before = mac.add_keychain(folder / "developer-id.keychain-db", "secret"), mac.list
    (folder / "password").write_text("secret")
    (folder / "password").chmod(0o600)
    release = (RELEASE, "--app", app, "--output", tmp_path / "out", "--arch", "arm64",
               "--identity", IDENTITY, "--profile", "release")
    mac.fail("--timestamp", "the timestamp service is unavailable")
    assert "timestamp service" in mac.run(*release, check=False).stderr
    assert mac.list == before
    mac.works("--timestamp")
    mac.run(*release)
    assert mac.list == before
    assert all(ours in call["args"] and call["list"] == [*before, ours] for call in mac.signed())
    # The notarization profile is where the owner stored it; only OPENPROGRAM_NOTARY_KEYCHAIN names a place.
    assert all("--keychain" not in call["args"] and call["list"] == before for call in mac.calls("xcrun", "notarytool"))


def test_the_binaries_of_a_seed_are_signed_the_same_way(mac, runner, tmp_path) -> None:
    before, ours = mac.list, keychain(runner)
    mac.run(CI, "setup", **runner, **SECRETS)
    base = tmp_path / "base"
    base.mkdir()
    (base / "tool").write_bytes(bytes.fromhex("cffaedfe"))
    script = tmp_path / "seed.py"
    script.write_text(f"import runpy\nfrom pathlib import Path\nseed = runpy.run_path({str(ROOT / 'scripts/release/build-seed.py')!r})\n"
                      f"seed['_sign_base'](Path({str(base)!r}), {IDENTITY!r})\n")
    mac.run(script, OPENPROGRAM_NOTARY_KEYCHAIN=ours)
    assert [call["list"] for call in mac.signed()] == [[*before, ours]] and mac.list == before


def test_the_workflow_names_the_keychain_where_a_seed_is_signed() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    steps = workflow.split("      - name: ")
    signing = [step for step in steps if "OPENPROGRAM_RELEASE_SIGN_IDENTITY:" in step]
    assert len(signing) == 2
    for step in signing:
        assert "format('{0}/openprogram-ci-signing/signing.keychain-db', runner.temp)" in step
