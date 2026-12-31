"""A signing keychain is on the keychain search list only while codesign signs with it."""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import signal
import subprocess

import pytest

from tests.support.signing_stand_ins import Mac
from tests.support.waiting import wait_until

if os.name != "posix":  # Before the parameters below, which name signals that Windows lacks.
    pytest.skip("file locks and signals of macOS", allow_module_level=True)
ROOT = Path(__file__).resolve().parents[4]
SIGNER = ROOT / "scripts/release/local-macos-signing.py"
MODULE = ROOT / "openprogram/operations/self_update/delivery/signing_keychain.py"
#: Two to unlock and keep it unlocked, a read and a write to add the entry, the same to remove it.
CALLS_PER_SIGNING = 6


@pytest.fixture
def mac(tmp_path) -> Mac:
    return Mac(tmp_path.resolve())


class Signing:
    """One App and one signing identity, as one account has them."""

    def __init__(self, mac: Mac, name: str = "one") -> None:
        self.mac, self.state = mac, mac.home / name / "local-signing"
        self.keychain = str(self.state / "signing.keychain-db")
        self.app = mac.home / name / "OpenProgram.app"
        for bundle, identifier in ((self.app / "Contents/Resources/runtime/OpenProgram.app", "ai.openprogram.runtime"),
                                   (self.app, "ai.openprogram.desktop")):
            (bundle / "Contents/MacOS").mkdir(parents=True)
            (bundle / "Contents/MacOS/OpenProgram").write_text("program")
            (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": identifier, "CFBundleExecutable": "OpenProgram"}))
            assert mac.tool("codesign", "--sign", "-", bundle).returncode == 0

    def arguments(self, action: str) -> tuple:
        return SIGNER, action, "--app", self.app, "--state-dir", self.state

    def run(self, action: str, **options):
        return self.mac.run(*self.arguments(action), **options)

    def start(self, action: str):
        return self.mac.start(*self.arguments(action))

    def prepared(self) -> Signing:
        self.run("prepare")
        self.mac.forget_calls()
        return self


@pytest.fixture
def signing(mac) -> Signing:
    return Signing(mac)


def notes(mac: Mac) -> list[Path]:
    return sorted((mac.home / "Library/Application Support/OpenProgram/signing-search-list").glob("*.json"))


def with_module(mac: Mac, tmp_path: Path, code: str, **options):
    """Run ``code`` with the module as ``keychain``, on the stand-ins."""
    script = tmp_path / "block.py"
    script.write_text("import os, runpy, signal, sys, threading\nfrom pathlib import Path\nfrom types import SimpleNamespace\n"
                      f"keychain = SimpleNamespace(**runpy.run_path({str(MODULE)!r}))\n" + code)
    return mac.run(script, **options)


# While it signs, and after


def test_the_keychain_is_on_the_list_while_codesign_signs_and_at_no_other_time(mac, signing) -> None:
    before = mac.list
    signing.run("prepare")
    assert mac.list == before and not notes(mac)
    mac.forget_calls()
    signing.run("sign")
    assert mac.list == before and not notes(mac)

    signed = mac.signed()
    assert signed and all(call["list"] == [*before, signing.keychain] for call in signed)
    checked = [call for call in mac.calls("codesign", "--deep")]
    assert checked and all(call["list"] == before for call in checked)
    assert len(mac.calls("security")) <= CALLS_PER_SIGNING
    assert "--preserve-metadata=entitlements,flags" in signed[0]["args"]


def test_the_keychain_never_locks_itself(mac, signing) -> None:
    signing.run("prepare")
    made = [call["args"] for call in mac.calls("security")]
    settings = ["set-keychain-settings", signing.keychain]
    assert made[0][0] == "create-keychain" and settings in made[:3]
    mac.sleep()
    assert not mac.read()["keychains"][signing.keychain]["locked"]


def test_the_keychain_of_an_earlier_version_is_taken_off_and_stops_locking_itself(mac, signing) -> None:
    signing.prepared()
    state = mac.read()
    state["keychains"][signing.keychain].update(locked=True, locks_itself=True)
    login, other = state["list"]
    mac.write(keychains=state["keychains"], list=[login, signing.keychain, other])
    assert mac.prompts() == [signing.keychain], "what the owner was asked for"

    identity = (signing.state / "identity.json").read_bytes()
    signing.run("sign")
    mac.sleep()
    assert mac.list == [login, other] and mac.prompts() == []
    assert (signing.state / "identity.json").read_bytes() == identity


# However the signing ends


def test_an_error_of_codesign_takes_it_off(mac, signing) -> None:
    before = mac.list
    signing.prepared()
    mac.fail("--requirements", "the timestamp service is unavailable")
    failed = signing.run("sign", check=False)
    assert failed.returncode == 1 and "timestamp service" in failed.stderr
    assert mac.signed() and mac.list == before and not notes(mac)


@pytest.mark.parametrize("number,group", [(signal.SIGTERM, True), (signal.SIGTERM, False), (signal.SIGHUP, True),
                                          (signal.SIGINT, True)])
def test_a_signal_takes_it_off(mac, signing, number, group) -> None:
    before = mac.list
    signing.prepared()
    process = start_signing(mac, signing)
    (os.killpg if group else os.kill)(process.pid, number)
    process.communicate(timeout=60)
    assert process.returncode != 0
    assert mac.list == before and not notes(mac)


def start_signing(mac: Mac, signing: Signing):
    """A signing that has the keychain on the list and waits in codesign."""
    mac.hold("--requirements", signing.app)
    process = signing.start("sign")
    mac.held()
    assert signing.keychain in mac.list
    return process


def killed(mac: Mac, signing: Signing) -> None:
    process = start_signing(mac, signing)
    process.kill()
    mac.release()
    process.communicate(timeout=60)
    assert signing.keychain in mac.list and len(notes(mac)) == 1


def test_the_next_deploy_removes_what_a_killed_signing_left(mac, signing) -> None:
    before = mac.list
    signing.prepared()
    killed(mac, signing)
    mac.forget_calls()
    mac.run(SIGNER, "clear")
    assert mac.list == before and not notes(mac)
    assert len(mac.calls("security")) == 2
    mac.forget_calls()
    mac.run(SIGNER, "clear")
    assert mac.calls() == [], "with no note nothing asks about the keychain"


def test_a_signing_killed_while_it_adds_the_entry_leaves_its_note(mac, signing) -> None:
    before = mac.list
    signing.prepared()
    mac.hold("list-keychains", "-s", signing.keychain)
    process = signing.start("sign")
    mac.held()
    process.kill()
    mac.release()
    process.communicate(timeout=60)
    # The security it had started goes on and writes the list.
    assert wait_until(lambda: mac.list == [*before, signing.keychain])
    mac.run(SIGNER, "clear")
    assert mac.list == before and not notes(mac)


def test_the_write_of_a_killed_signing_ends_before_the_next_change(mac, signing) -> None:
    """Else its older copy of the list would be written after the next run had read the list."""
    before = mac.list
    signing.prepared()
    mac.hold("list-keychains", "-s", signing.keychain)
    process = signing.start("sign")
    mac.held()
    process.kill()
    process.wait(60)
    mac.forget_calls()
    clearing = mac.start(SIGNER, "clear")
    with pytest.raises(subprocess.TimeoutExpired):
        clearing.wait(2)
    assert mac.calls() == [], "the list is not read while an earlier run writes it"
    mac.release()
    process.communicate(timeout=60)
    out, err = clearing.communicate(timeout=60)
    assert clearing.returncode == 0, out + err
    assert mac.list == before and not notes(mac)


def test_a_keychain_a_killed_run_still_creates_keeps_its_note(mac, signing) -> None:
    before = mac.list
    mac.hold("create-keychain")
    process = signing.start("prepare")
    mac.held()
    process.kill()
    process.wait(60)
    mac.run(SIGNER, "clear")
    assert len(notes(mac)) == 1, "the entry it may add would have no note"
    mac.release()
    process.communicate(timeout=60)
    assert wait_until(lambda: mac.list != before)
    # Once that security has ended, the next run takes the entry off.
    assert wait_until(lambda: mac.run(SIGNER, "clear") and not notes(mac), interval=0.1)
    assert mac.list == before


def test_the_next_signing_removes_what_a_killed_one_left(mac, signing) -> None:
    before = mac.list
    signing.prepared()
    other = Signing(mac, "other").prepared()
    killed(mac, signing)
    other.run("sign")
    assert mac.list == before and not notes(mac)


def test_a_note_cut_short_is_removed(mac, tmp_path) -> None:
    folder = mac.home / "Library/Application Support/OpenProgram/signing-search-list"
    folder.mkdir(parents=True, mode=0o700)
    (folder / "cut.json").write_text('{"keych')
    mac.run(SIGNER, "clear")
    assert not notes(mac) and mac.calls() == []


def test_a_list_that_cannot_be_written_back_is_left_to_the_next_run(mac, tmp_path) -> None:
    ours = str(tmp_path / "a.keychain-db")
    left = with_module(mac, tmp_path, f"""
with keychain.on_search_list({ours!r}):
    Path({str(mac.folder)!r}, "fail--s").write_text("refused")
print("signed")
""")
    assert left.stdout == "signed\n" and "still on the keychain search list" in left.stderr
    assert ours in mac.list and notes(mac)
    mac.works("-s")
    mac.run(SIGNER, "clear")
    assert ours not in mac.list and not notes(mac)


def test_a_keychain_that_could_not_be_finished_leaves_nothing(mac, signing) -> None:
    before = mac.list
    mac.fail("set-key-partition-list")
    assert signing.run("prepare", check=False).returncode == 1
    assert mac.list == before and not notes(mac)
    assert [path.name for path in signing.state.iterdir()] == ["lock"] and mac.read()["keychains"] == {}
    mac.works("set-key-partition-list")
    signing.run("prepare")
    signing.run("sign")


# The other entries


def test_changes_other_programs_make_meanwhile_stay(mac, signing) -> None:
    login, work = mac.list
    signing.prepared()
    process = start_signing(mac, signing)
    assert mac.list == [login, work, signing.keychain]
    mac.write(list=["/new/first.keychain", login, signing.keychain, "/new/last.keychain"])
    mac.release()
    out, err = process.communicate(timeout=60)
    assert process.returncode == 0, out + err
    assert mac.list == ["/new/first.keychain", login, "/new/last.keychain"]


def test_every_form_of_an_entry_is_written_back_as_it_was(mac, tmp_path) -> None:
    entries = [mac.login, "/Users/张 三/Library/Keychains/é.keychain-db", "/o'neil/a \"b\".keychain", "/back\\slash"]
    mac.write(list=entries)
    with_module(mac, tmp_path, "with keychain.on_search_list('/ours.keychain-db'): pass")
    assert mac.list == entries
    assert mac.calls("security", "-s")[0]["args"][4:] == [*entries, "/ours.keychain-db"]


def test_a_list_in_an_unknown_form_is_never_written(mac, tmp_path) -> None:
    done = with_module(mac, tmp_path, """
keychain.security.__globals__["security"] = lambda *arguments: print(arguments) or "something else"
with keychain.on_search_list("/ours.keychain-db"): print("signed")
""", check=False)
    assert done.returncode != 0 and "unknown form" in done.stderr
    assert "signed" not in done.stdout and "'-s'" not in done.stdout


def test_an_entry_the_user_had_stays_with_keep(mac, tmp_path) -> None:
    before = mac.list
    with_module(mac, tmp_path, f"with keychain.on_search_list({mac.login!r}, keep=True): pass")
    assert mac.list == before and mac.calls("security", "-s") == []


# Several at once


def test_two_signings_leave_each_other_the_list(mac) -> None:
    before = mac.list
    one, two = Signing(mac, "one").prepared(), Signing(mac, "two").prepared()
    first = start_signing(mac, one)
    # The second runs from start to end while the first one waits in codesign.
    two.run("sign")
    assert mac.signed()[-1]["list"] == [*before, one.keychain, two.keychain]
    assert mac.list == [*before, one.keychain], "the first is still signing"
    mac.release()
    out, err = first.communicate(timeout=60)
    assert first.returncode == 0, out + err
    assert mac.list == before and not notes(mac)


def test_two_that_sign_with_one_keychain_keep_it_until_the_last_ends(mac, tmp_path) -> None:
    ours = str(tmp_path / "a.keychain-db")
    done = with_module(mac, tmp_path, f"""
inside, ended = threading.Event(), threading.Event()
def other():
    with keychain.on_search_list({ours!r}):
        inside.set(); ended.wait(30)
thread = threading.Thread(target=other)
with keychain.on_search_list({ours!r}):
    thread.start(); inside.wait(30)
print({ours!r} in keychain._entries())
ended.set(); thread.join()
print({ours!r} in keychain._entries())
""")
    assert done.stdout.split() == ["True", "False"]


def test_many_at_once_leave_the_list_as_it_was(mac, signing) -> None:
    before = mac.list
    several = [Signing(mac, name).prepared() for name in ("a", "b")]
    running = [each.start("sign") for each in several]
    for process in running:
        out, err = process.communicate(timeout=60)
        assert process.returncode == 0, out + err
    assert mac.list == before and not notes(mac)
    for call in mac.signed():
        assert call["list"][:2] == before


# What an error says


def test_no_error_has_a_password(mac, tmp_path) -> None:
    ours = mac.add_keychain(tmp_path / "a.keychain-db", "right")
    done = with_module(mac, tmp_path, f"""
try: keychain.unlock({ours!r}, "fixture-private-password")
except RuntimeError as error: print(error)
""")
    assert done.stdout == "security unlock-keychain failed: security: wrong password ***\n"


# A release from this computer


def test_a_release_unlocks_its_keychain_first_or_does_not_start(mac, tmp_path) -> None:
    folder = mac.home / "Library/Application Support/OpenProgram/developer-id/TEAM"
    ours = mac.add_keychain(folder / "developer-id.keychain-db", "secret")
    before = mac.list
    sign = """
found = keychain.release_keychain()
with keychain.release_signing(found): print(found, str(found) in keychain._entries())
"""
    refused = with_module(mac, tmp_path, sign, check=False)
    assert refused.returncode == 1 and "--keychain-password-file" in refused.stderr and mac.calls() == []
    (folder / "password").write_text("secret\n")
    (folder / "password").chmod(0o644)
    assert "private" in with_module(mac, tmp_path, sign, check=False).stderr
    (folder / "password").chmod(0o600)
    assert with_module(mac, tmp_path, sign).stdout == f"{ours} True\n"
    mac.sleep()
    assert mac.list == before and not mac.read()["keychains"][ours]["locked"]


def test_the_password_of_a_release_can_lie_elsewhere(mac, tmp_path) -> None:
    ours = mac.add_keychain(mac.home / "Library/Application Support/OpenProgram/developer-id/a.keychain-db", "secret")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("secret\n")
    elsewhere.chmod(0o600)
    with_module(mac, tmp_path, "with keychain.release_signing(keychain.release_keychain()): pass",
                OPENPROGRAM_SIGNING_KEYCHAIN_PASSWORD_FILE=str(elsewhere))
    assert mac.read()["keychains"][ours] == {"password": "secret", "locked": False, "locks_itself": False}


def test_a_release_keeps_the_settings_of_a_keychain_of_the_user(mac, tmp_path) -> None:
    named = mac.add_keychain(tmp_path / "theirs" / "work.keychain-db", "secret")
    password = Path(named).with_name("password")
    password.write_text("secret")
    password.chmod(0o600)
    sign = f"with keychain.release_signing(keychain.release_keychain({named!r}){{}}): pass"
    with_module(mac, tmp_path, sign.format(""))
    assert mac.read()["keychains"][named]["locked"], "a file beside it was not named by anyone"
    with_module(mac, tmp_path, sign.format(f", Path({str(password)!r})"))
    assert mac.read()["keychains"][named] == {"password": "secret", "locked": False, "locks_itself": True}


def test_a_release_without_a_keychain_of_ours_leaves_the_list_alone(mac, tmp_path) -> None:
    assert with_module(mac, tmp_path, """
with keychain.release_signing(keychain.release_keychain()): print("signed")
""").stdout == "signed\n"
    assert mac.calls() == []
