"""Exercise durable installer transactions on fixture Apps, never the live App."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess

import pytest

from tests.component.config.test_distribution_release._support import MACOS_DESKTOP_INSTALL, _fake_desktop_app
from tests.support.copies import copy_checkouts, copy_folder, prepared, unregister_macos_bundles

pytestmark = [pytest.mark.macos, MACOS_DESKTOP_INSTALL]
INSTALLER = Path(__file__).resolve().parents[4] / "apps/desktop/scripts/install-app.sh"


class Installer:
    """The installer, run on the fixture Apps below ``folder``."""

    def __init__(self, folder):
        self.folder = folder
        self.runs = 0
        self.env = {"DESTDIR": str(folder / "root"), "HOME": str(folder / "home"),
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(folder / "tmp")}

    def __call__(self, *args, check=True, extra_env=None):
        self.runs += 1
        result = subprocess.run(["bash", str(INSTALLER), *map(str, args)], env={**self.env, **(extra_env or {})},
                                capture_output=True, text=True, timeout=30)
        if check:
            assert result.returncode == 0, result.stdout + result.stderr
        return result

    def go_on_from(self, build):
        """Stand where ``build`` ends, which the installer did once in this process; the transaction's folder."""
        folder, transaction = prepared(build)
        shutil.rmtree(self.folder / "root")
        copy_folder(folder / "root", self.folder / "root")
        self.runs += 1
        return self.folder / transaction


def _install_the_old_app(folder):
    (folder / "tmp").mkdir()
    old = _fake_desktop_app(folder / "old", "0.6.1")
    _fake_desktop_app(folder / "new", "0.6.2")
    Installer(folder)(old)


@pytest.fixture
def installation(tmp_path):
    # Every test starts from the same first installation: made once, by the installer, and copied.
    copy_checkouts(prepared(_install_the_old_app)[0], tmp_path)
    try:
        yield (Installer(tmp_path), tmp_path / "new/OpenProgram.app",
               tmp_path / "root/Applications/OpenProgram.app", tmp_path)
    finally:
        unregister_macos_bundles(tmp_path)


def _prepare_the_new_app(folder):
    copy_checkouts(prepared(_install_the_old_app)[0], folder)
    return _prepare(Installer(folder), folder / "new/OpenProgram.app").relative_to(folder)


def _activate_the_new_app(folder):
    copy_checkouts(prepared(_prepare_the_new_app)[0], folder)
    transaction = prepared(_prepare_the_new_app)[1]
    Installer(folder)("--activate", folder / transaction)
    return transaction


def prepare(run, candidate):
    """The first ``--prepare`` of a test finds what it finds in every other test: a copy of what it made."""
    return run.go_on_from(_prepare_the_new_app) if run.runs == 0 else _prepare(run, candidate)


def activated(run):
    """The same after ``--activate``."""
    assert run.runs == 0
    return run.go_on_from(_activate_the_new_app)


def _prepare(run, candidate):
    result = run("--prepare", candidate)
    rows = [line.removeprefix("OPENPROGRAM_TRANSACTION_DIR=") for line in result.stdout.splitlines()
            if line.startswith("OPENPROGRAM_TRANSACTION_DIR=")]
    assert len(rows) == 1
    return Path(rows[0])


def version(app):
    return plistlib.loads((app / "Contents/Info.plist").read_bytes())["CFBundleShortVersionString"]


def _tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        digest.update(f"{path.relative_to(root)}\0{path.lstat().st_mode}\0".encode())
        if path.is_symlink():
            digest.update(os.readlink(path).encode())
        elif path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def phase(transaction):
    return json.loads((transaction / "transaction.json").read_text())["phase"]


def test_reopen_identity_is_frozen_before_activation_and_survives_rollback(installation):
    run, candidate, target, _ = installation
    result = run("--reopen-update=su_fixture", "--prepare", candidate)
    tx = Path(next(line.partition("=")[2] for line in result.stdout.splitlines()
                   if line.startswith("OPENPROGRAM_TRANSACTION_DIR=")))
    journal = tx / "transaction.json"
    assert json.loads(journal.read_text())["reopen_update_id"] == "su_fixture"
    assert journal.stat().st_mode & 0o777 == 0o600
    assert version(target) == "0.6.1" and phase(tx) == "prepared"
    run("--activate", tx)
    assert json.loads(journal.read_text())["reopen_update_id"] == "su_fixture"
    run("--rollback", tx)
    assert json.loads(journal.read_text())["reopen_update_id"] == "su_fixture"
    assert version(target) == "0.6.1" and phase(tx) == "rolled_back"
    assert json.loads(journal.read_text())["app"] is False


def test_reopen_arguments_cannot_supply_url_or_override_an_existing_transaction(installation):
    run, candidate, target, _ = installation
    tx = prepare(run, candidate)
    before = _tree_digest(target), _tree_digest(tx)
    for args in (
        ("--reopen-update=https://example.com", "--prepare", candidate),
        ("--reopen-update=file:///private/data", "--prepare", candidate),
        ("--reopen-update=su_ok/../other", "--prepare", candidate),
        ("--reopen-update=", "--prepare", candidate),
        ("--reopen-update=su_ok", "--reopen-update=su_other", "--prepare", candidate),
        ("--reopen-update=su_ok", "--activate", tx),
        ("--reopen-update=su_ok", "--rollback", tx),
    ):
        assert run(*args, check=False).returncode == 2
        assert (_tree_digest(target), _tree_digest(tx)) == before
    assert "reopen_update_id" not in json.loads((tx / "transaction.json").read_text())


@pytest.mark.parametrize("invalid", [None, True, "", "https://example.com", "su_a/../b"])
def test_reopen_journal_rejects_invalid_identity_without_activation(installation, invalid):
    run, candidate, target, _ = installation
    tx = prepare(run, candidate)
    journal = tx / "transaction.json"
    journal.write_text(json.dumps({**json.loads(journal.read_text()), "reopen_update_id": invalid}))
    before = _tree_digest(target), _tree_digest(tx)
    assert run("--activate", tx, check=False).returncode != 0
    assert (_tree_digest(target), _tree_digest(tx)) == before
    assert phase(tx) == "prepared"


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("update_id", ["", "su_fixture"])
def test_reopen_uses_saved_app_state_and_only_opaque_argument(tmp_path, opened, update_id):
    # Execute the production Bash functions with `open` shadowed by an in-process
    # argv recorder. This never invokes Launch Services or creates a visible App.
    source = INSTALLER.read_text()
    start = source.index("open_saved_app() {")
    end = source.index("finish_prepared_transaction() {", start)
    target = tmp_path / "App with spaces.app"
    target.mkdir()
    script = source[start:end] + '''
target_app="$1"
reopen_update_id="$2"
app_was_running="$3"
worker_was_running=0
launchd_was_installed=0
transaction_dir="$1/transaction"
app_runtime_python() { printf /usr/bin/true; }
open() { printf '%s\\n' "$@"; }
resume_previous_runtime
'''
    result = subprocess.run(["bash", "-c", script, "fixture", str(target), update_id, "1" if opened else "0"],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    expected = [str(target)] + (["--args", f"--openprogram-self-update={update_id}"] if update_id else [])
    assert result.stdout.splitlines() == (expected if opened else [])


@pytest.mark.parametrize("action", ["commit", "rollback"])
def test_prepare_activate_and_idempotent_terminal_action(installation, action):
    run, candidate, target, _ = installation
    tx = prepare(run, candidate)
    assert phase(tx) == "prepared"
    assert version(target) == "0.6.1"
    assert not (tx / "previous.app").exists()
    run("--activate", tx)
    assert phase(tx) == "activated"
    assert version(target) == "0.6.2"
    assert version(tx / "previous.app") == "0.6.1"
    run("--" + action, tx)
    run("--" + action, tx)
    assert phase(tx) == ("committed" if action == "commit" else "rolled_back")
    assert version(target) == ("0.6.2" if action == "commit" else "0.6.1")
    assert not (tx / "previous.app").exists()
    opposite = "--rollback" if action == "commit" else "--commit"
    assert run(opposite, tx, check=False).returncode != 0


@pytest.mark.parametrize("changed", ["old", "candidate"])
def test_activation_rejects_identity_drift_without_replacing_old(installation, changed):
    run, candidate, target, _ = installation
    tx = prepare(run, candidate)
    app = target if changed == "old" else tx / "OpenProgram.app"
    (app / "drift").write_text("changed")
    assert run("--activate", tx, check=False).returncode != 0
    assert version(target) == "0.6.1"
    assert phase(tx) == "prepared"


@pytest.mark.parametrize("action", ["activate", "rollback"])
@pytest.mark.parametrize("rename", ["first", "second"])
def test_rollback_after_installer_is_killed_after_actual_rename(installation, rename, action):
    run, candidate, target, tmp = installation
    tx = prepare(run, candidate)
    if action == "rollback":
        run("--activate", tx)
    shim = tmp / "shim"
    shim.mkdir()
    mv = shim / "mv"
    mv.write_text('#!/bin/bash\n/bin/mv "$@" || exit $?\n'
                  'if [[ "${@: -1}" == "$KILL_AFTER_RENAME" ]]; then kill -KILL "$PPID"; fi\n')
    mv.chmod(0o755)
    destination = tx / ("previous.app" if action == "activate" else "failed.app") if rename == "first" else target
    result = run("--" + action, tx, check=False, extra_env={
        "PATH": str(shim) + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
        "KILL_AFTER_RENAME": str(destination),
    })
    assert result.returncode == -9, result.stderr
    owner = int((target.parent / ".openprogram-app-install.lock").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(owner, 0)
    assert phase(tx) == ("activating" if action == "activate" else "rolling_back")
    old_location = target if action == "rollback" and rename == "second" else tx / "previous.app"
    assert version(old_location) == "0.6.1"
    run("--rollback", tx)
    run("--rollback", tx)
    assert version(target) == "0.6.1"
    assert phase(tx) == "rolled_back"


@pytest.mark.parametrize("partial", [False, True])
def test_commit_can_resume_after_previous_app_is_removed(installation, partial):
    run, candidate, target, tmp = installation
    tx = prepare(run, candidate)
    run("--activate", tx)
    shim = tmp / "shim"
    shim.mkdir()
    rm = shim / "rm"
    remove = '/bin/rm "$KILL_AFTER_REMOVE/Contents/Info.plist"' if partial else '/bin/rm "$@"'
    rm.write_text('#!/bin/bash\nif [[ "${@: -1}" == "$KILL_AFTER_REMOVE" ]]; then\n'
                  + remove + ' || exit $?\nkill -KILL "$PPID"\nelse /bin/rm "$@"; fi\n')
    rm.chmod(0o755)
    result = run("--commit", tx, check=False, extra_env={
        "PATH": str(shim) + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
        "KILL_AFTER_REMOVE": str(tx / "previous.app"),
    })
    assert result.returncode == -9
    owner = int((target.parent / ".openprogram-app-install.lock").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(owner, 0)
    assert phase(tx) == "committing"
    run("--commit", tx)
    assert phase(tx) == "committed"
    assert version(target) == "0.6.2"


@pytest.mark.parametrize("changed", ["active", "previous"])
def test_rollback_preserves_unrecognized_app_state(installation, changed):
    run, candidate, target, _ = installation
    tx = prepare(run, candidate)
    run("--activate", tx)
    app = target if changed == "active" else tx / "previous.app"
    (app / "drift").write_text("changed")
    assert run("--rollback", tx, check=False).returncode != 0
    assert phase(tx) == "activated"
    assert version(target) == "0.6.2"
    assert version(tx / "previous.app") == "0.6.1"


def test_live_installer_lock_is_not_removed(installation):
    run, candidate, target, _ = installation
    tx = prepare(run, candidate)
    lock = target.parent / ".openprogram-app-install.lock"
    lock.write_text(str(os.getpid()) + "\n")
    assert run("--activate", tx, check=False).returncode != 0
    assert lock.read_text().strip() == str(os.getpid())
    assert phase(tx) == "prepared"
    assert version(target) == "0.6.1"


@pytest.mark.slow
@pytest.mark.parametrize("terminal", ["prepared", "committed", "rolled_back"])
@pytest.mark.parametrize("mode", ["--verify-terminal:", "--restart-terminal:"])
def test_terminal_identity_check_is_read_only_and_phase_bound(installation, terminal, mode):
    run, candidate, target, _ = installation
    tx = prepare(run, candidate)
    if terminal != "prepared":
        run("--activate", tx)
        run("--commit" if terminal == "committed" else "--rollback", tx)
    before = _tree_digest(target), _tree_digest(tx)
    for _ in range(2):
        result = run(mode + terminal, tx)
        assert f"OPENPROGRAM_TRANSACTION_DIR={tx}" in result.stdout
        assert (_tree_digest(target), _tree_digest(tx)) == before
    other = "prepared" if terminal != "prepared" else "committed"
    assert run(mode + other, tx, check=False).returncode != 0
    (target / "drift").write_text("changed")
    assert run(mode + terminal, tx, check=False).returncode != 0
    assert _tree_digest(tx) == before[1]


@pytest.mark.parametrize("restart", ["hot", "worker"])
def test_restart_mode_is_journaled_and_survives_activation_and_rollback(installation, restart):
    run, candidate, target, _ = installation
    result = run("--reopen-update=su_fixture", f"--restart={restart}", "--prepare", candidate)
    tx = Path(next(line.partition("=")[2] for line in result.stdout.splitlines()
                   if line.startswith("OPENPROGRAM_TRANSACTION_DIR=")))
    assert json.loads((tx / "transaction.json").read_text())["restart"] == restart
    run("--activate", tx)
    assert version(target) == "0.6.2" and json.loads((tx / "transaction.json").read_text())["restart"] == restart
    run("--rollback", tx)
    assert version(target) == "0.6.1" and phase(tx) == "rolled_back"


def test_default_restart_mode_keeps_the_journal_unchanged(installation):
    run, candidate, _, _ = installation
    tx = prepare(run, candidate)
    assert "restart" not in json.loads((tx / "transaction.json").read_text())


@pytest.mark.parametrize("args", [
    ("--restart=reboot", "--prepare"),
    ("--restart=", "--prepare"),
    ("--restart=hot", "--activate"),
    ("--restart=hot", "--restart=app", "--prepare"),
])
def test_restart_mode_rejects_invalid_values_and_actions(installation, args):
    run, candidate, _, _ = installation
    assert run(*args, candidate, check=False).returncode == 2


def test_journal_rejects_an_unknown_restart_mode(installation):
    run, candidate, _, _ = installation
    tx = prepare(run, candidate)
    journal = tx / "transaction.json"
    journal.write_text(json.dumps({**json.loads(journal.read_text()), "restart": "reboot"}))
    assert run("--activate", tx, check=False).returncode != 0
    assert phase(tx) == "prepared"


def test_hot_mode_neither_stops_nor_reopens_anything(tmp_path):
    # Run the production stop/resume functions with every process control
    # command shadowed; hot mode must reach none of them.
    source = INSTALLER.read_text()
    start = source.index("stop_active_runtime() {")
    end = source.index("finish_prepared_transaction() {", start)
    target = tmp_path / "OpenProgram.app"
    target.mkdir()
    script = source[start:end] + '''
target_app="$1"; transaction_dir="$1/tx"; restart_mode=hot
app_was_running=1; worker_was_running=1; launchd_was_installed=1
for command in pgrep osascript open app_runtime_python wait_for_worker_health; do
  eval "$command() { printf 'called %s\\n' $command; }"
done
stop_active_runtime && resume_previous_runtime
'''
    result = subprocess.run(["bash", "-c", script, "fixture", str(target)],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
