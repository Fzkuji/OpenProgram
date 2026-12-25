"""The development instance builds from `dev`; the official App is only read."""
import plistlib
import os
import re
import subprocess
import sys

import pytest

from openprogram.operations.worker import dev_instance as instances

CAN_DEPLOY = instances.can_deploy


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def world(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    shas = []
    for n in range(3):
        (repo / "f").write_text(str(n))
        _git(repo, "add", "f")
        _git(repo, "commit", "-q", "-m", f"c{n}")
        shas.append(_git(repo, "rev-parse", "HEAD"))
    home = tmp_path / "home"
    monkeypatch.setattr(instances.Path, "home", lambda: home)
    monkeypatch.setenv("OPENPROGRAM_SOURCE_REPO", str(repo))
    monkeypatch.setattr(instances, "healthy", lambda port: port == instances.DEV_PORT)
    monkeypatch.setattr(instances, "can_deploy", lambda: True)  # nothing here runs the script
    runs, checked_out = [], []
    monkeypatch.setattr(instances, "_managed_worktree",
                        lambda repo, path, rev: checked_out.append((path, rev)) or path)
    monkeypatch.setattr(instances, "_run", lambda script, cwd, on_line=None: runs.append((script.name, cwd)))

    def serve(sha):
        target = instances.dev_runtime_dir()
        target.mkdir(parents=True, exist_ok=True)
        (target / "source-revision").write_text(sha + "\n")

    return repo, shas, serve, runs, checked_out


def test_deploy_builds_the_dev_tip_in_its_own_worktree(world):
    _, shas, _, runs, checked_out = world
    assert instances.deploy_dev() == shas[2]
    source = instances.dev_state_dir() / "source"
    assert checked_out == [(source, shas[2])]
    assert runs == [("refresh-dev-instance.sh", source)]


def test_deploy_takes_a_named_commit_and_refuses_an_unknown_one(world):
    _, shas, _, runs, _ = world
    assert instances.deploy_dev(shas[0]) == shas[0]
    with pytest.raises(instances.InstanceError, match="unknown ref"):
        instances.deploy_dev("no-such-ref")
    assert len(runs) == 1


def test_each_deploy_check_can_be_switched_and_stays_so(world):
    assert instances.deploy_checks() == {"harness": True, "performance": True, "docs": True, "gate": True, "uncommitted": True}
    assert instances.set_deploy_check("performance", False)["performance"] is False
    assert instances.deploy_checks() == {"harness": True, "performance": False, "docs": True, "gate": True, "uncommitted": True}
    assert not any(instances.set_deploy_check("all", False).values())
    assert all(instances.set_deploy_check("all", True).values())
    with pytest.raises(instances.InstanceError, match="unknown check"):
        instances.set_deploy_check("speed", False)


def test_the_deploy_script_reads_every_switch(world, tmp_path):
    from pathlib import Path

    script = (Path(__file__).resolve().parents[3] / "scripts/local-instances/refresh-dev-instance.sh").read_text()
    asked = script[script.index("check_off() {"):script.index("}\n", script.index("check_off() {")) + 2]
    state = instances.dev_state_dir()

    def is_off(name):
        return subprocess.run(["bash", "-euc", f'state_dir="$1"; stamp() {{ :; }}\n{asked}check_off {name}', "_", str(state)]).returncode == 0

    for name in instances.DEPLOY_CHECKS:
        assert f"check_off {name};" in script
        assert not is_off(name)
    instances.set_deploy_check("performance", False)
    assert is_off("performance") and not is_off("docs")


def test_the_command_names_the_checks_there_are(world, capsys):
    from openprogram.interfaces.cli.commands.updates.dev import _cmd_dev
    from openprogram.interfaces.cli.parser import build_parser

    parser = build_parser()
    for name in (*instances.DEPLOY_CHECKS, "all"):
        assert parser.parse_args(["dev", "checks", name, "off"]).check == name
    assert _cmd_dev(parser.parse_args(["dev", "checks", "performance", "off"])) == 0
    assert capsys.readouterr().out.startswith("performance  off")
    assert instances.deploy_checks()["performance"] is False


def test_status_lists_the_dev_commits_not_deployed_yet(world):
    _, shas, serve, _, _ = world
    serve(shas[0])
    value = instances.status()
    assert value["dev"]["deployed_revision"] == shas[0]
    assert value["dev"]["branch_revision"] == shas[2]
    assert [item["sha"] for item in value["undeployed"]] == [shas[2], shas[1]]
    assert value["dev"]["healthy"] is True
    serve(shas[2])
    assert instances.status()["undeployed"] == []


def test_status_reads_the_official_app_without_a_branch(world, monkeypatch, tmp_path):
    app = tmp_path / "OpenProgram.app"
    (app / "Contents").mkdir(parents=True)
    with (app / "Contents" / "Info.plist").open("wb") as stream:
        plistlib.dump({"CFBundleShortVersionString": "1.4.0"}, stream)
    monkeypatch.setattr(instances, "APP_PATH", app)
    stable = instances.status()["stable"]
    assert stable == {"app": str(app), "version": "1.4.0", "port": instances.STABLE_PORT, "healthy": False}
    monkeypatch.setattr(instances, "APP_PATH", tmp_path / "missing.app")
    assert instances.status()["stable"]["version"] is None


def test_the_source_checkout_is_recorded_in_the_development_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(instances.Path, "home", lambda: tmp_path)
    monkeypatch.delenv("OPENPROGRAM_SOURCE_REPO", raising=False)
    with pytest.raises(instances.InstanceError, match="no source checkout is known"):
        instances.source_repo()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    instances.dev_state_dir().mkdir(parents=True)
    (instances.dev_state_dir() / instances.SOURCE_REPO_FILE).write_text(f"{repo}\n")
    assert instances.source_repo() == repo
    assert not instances.stable_state_dir().exists()


def test_the_deploy_script_records_the_checkout_beside_the_development_runtime():
    from pathlib import Path

    script = (Path(__file__).resolve().parents[3] / "scripts/local-instances/refresh-dev-instance.sh").read_text()
    assert '> "$state_dir/source-repo"' in script
    assert "$HOME/.openprogram/" not in script


def test_credentials_belong_to_the_active_profile(tmp_path, monkeypatch):
    from openprogram.state import paths
    from openprogram.models.auth.store import AuthStore

    monkeypatch.setattr(paths.Path, "home", lambda: tmp_path)
    previous = paths.get_active_profile()
    paths.set_active_profile("dev")
    try:
        assert AuthStore().base_dir() == tmp_path / ".openprogram-dev" / "auth"
    finally:
        paths.set_active_profile(previous)


def test_copy_models_shares_keys_but_not_oauth(tmp_path, monkeypatch):
    import json
    from openprogram.models.auth.store import AuthStore
    from openprogram.models.auth.types import Credential, CredentialData

    monkeypatch.setattr(instances.Path, "home", lambda: tmp_path)
    stable = instances.stable_state_dir()
    source = AuthStore(root=stable, carry_over=False)
    # The last one is of a paired computer: the development version pairs itself.
    for kind, value in (("oauth", "value-o"), ("api_key", "value-k"), ("api_key", f"opd1.{'a' * 16}.{'b' * 43}")):
        source.add_credential(Credential(provider_id="acme", kind=kind,
                                         payload=CredentialData(kind=kind, auth_value=value)))
    (stable / "config.json").write_text(json.dumps(
        {"providers": {"acme": {"enabled": True}}, "last_used_model": {"provider": "acme"}, "ui": {"x": 1}}))
    (instances.dev_state_dir()).mkdir(parents=True)
    (instances.dev_state_dir() / "config.json").write_text(json.dumps({"ui": {"y": 2}}))

    result = instances.copy_models()

    assert result == {"copied": ["acme"], "oauth_not_copied": ["acme"]}
    copied = AuthStore(root=instances.dev_state_dir()).get("acme").credentials
    assert [(c.kind, c.payload.auth_value) for c in copied] == [("api_key", "value-k")]
    assert instances.copy_models()["copied"] == []  # a second copy adds nothing
    config = json.loads((instances.dev_state_dir() / "config.json").read_text())
    assert config == {"ui": {"y": 2}, "providers": {"acme": {"enabled": True}},
                      "last_used_model": {"provider": "acme"}}


def test_auth_url_includes_open_session_and_rejects_invalid_id(tmp_path, monkeypatch):
    python_path = tmp_path / "bin" / "python"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("")
    monkeypatch.setattr(instances, "dev_python", lambda: python_path)
    monkeypatch.setattr(
        instances.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[], returncode=0, stdout="http://127.0.0.1:18200/#token=" + ("a" * 43) + "\n", stderr=""
        ),
    )

    plain = instances.auth_url()
    assert plain == "http://127.0.0.1:18200/#token=" + ("a" * 43)

    scoped = instances.auth_url("local_abc-123")
    assert scoped == "http://127.0.0.1:18200/chat?open_session=local_abc-123#token=" + ("a" * 43)

    with pytest.raises(instances.InstanceError, match="invalid session id"):
        instances.auth_url("../bad")


def test_open_dev_app_cold_and_warm_paths(tmp_path, monkeypatch):
    app_bundle = tmp_path / "OpenProgram Dev.app"
    (app_bundle / "Contents" / "MacOS").mkdir(parents=True)
    (app_bundle / "Contents" / "MacOS" / "OpenProgram").write_text("")
    monkeypatch.setattr(instances, "DEV_APP_PATH", app_bundle)
    monkeypatch.setattr(instances.sys, "platform", "darwin")

    calls = []
    monkeypatch.setattr(instances, "_dev_app_running", lambda: False)
    monkeypatch.setattr(
        instances.subprocess,
        "run",
        lambda cmd, **_kwargs: calls.append(("run", cmd)) or subprocess.CompletedProcess(cmd, 0),
    )
    instances.open_dev_app("local_abc-123")
    assert calls[-1] == ("run", ["open", "-a", str(app_bundle), "--args", "--open-session=local_abc-123"])

    popens = []
    monkeypatch.setattr(instances, "_dev_app_running", lambda: True)
    monkeypatch.setattr(instances.subprocess, "Popen", lambda cmd, **_kwargs: popens.append(cmd))
    instances.open_dev_app("local_abc-123")
    assert popens == [[str(app_bundle / "Contents" / "MacOS" / "OpenProgram"), "--open-session=local_abc-123"]]


@pytest.mark.parametrize("arguments, is_the_app", [("", True), (" --open-session=a", True), (" /a/file", True), (" -e process", False)])
def test_the_host_process_of_the_worker_is_not_the_open_app(monkeypatch, arguments, is_the_app):
    """The Worker's launchd job runs the App's executable as Node."""
    line = f"{instances.DEV_APP_PATH.as_posix()}/Contents/MacOS/OpenProgram{arguments}"
    monkeypatch.setattr(instances.subprocess, "run", lambda command, **_kwargs: subprocess.CompletedProcess(
        command, 0 if re.search(command[-1], line) else 1))
    assert instances._dev_app_running() is is_the_app


def test_cli_dev_parser_accepts_app_and_session():
    from openprogram.interfaces.cli.parser import build_parser

    parser = build_parser()
    args_open = parser.parse_args(["dev", "open", "--app", "--session", "local_abc"])
    assert args_open.command == "dev"
    assert args_open.dev_verb == "open"
    assert args_open.app is True
    assert args_open.session == "local_abc"

    args_url = parser.parse_args(["dev", "auth-url", "--session", "local_abc"])
    assert args_url.command == "dev"
    assert args_url.dev_verb == "auth-url"
    assert args_url.session == "local_abc"

    args_live = parser.parse_args(["dev", "live", "status", "--port", "18205", "--json"])
    assert args_live.command == "dev"
    assert args_live.dev_verb == "live"
    assert args_live.live_action == "status"
    assert args_live.port == 18205
    assert args_live.json is True


def test_live_ui_start_status_stop_and_port_guards(world, tmp_path, monkeypatch):
    import json
    import signal

    repo, _, _, _, _ = world
    web_dir = repo / "apps" / "web"
    web_dir.mkdir(parents=True)
    (web_dir / "package.json").write_text("{}")

    with pytest.raises(instances.InstanceError, match="invalid live UI port"):
        instances.start_live_ui(port=80)
    with pytest.raises(instances.InstanceError, match="conflicts with worker ports"):
        instances.start_live_ui(port=instances.DEV_PORT)

    # Stale pointer (dead PID) is cleaned automatically by live_ui_status().
    instances.dev_state_dir().mkdir(parents=True, exist_ok=True)
    instances.dev_live_upstream_path().write_text(json.dumps({"url": "http://127.0.0.1:18201", "pid": 999999, "port": 18201}))
    monkeypatch.setattr(instances, "_pid_alive", lambda pid: False)
    assert instances.live_ui_status()["active"] is False
    assert not instances.dev_live_upstream_path().exists()

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def poll(self):
            return None

    alive = {54321}
    killed = []
    monkeypatch.setattr(instances, "_pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(instances, "_upstream_ready", lambda port: 54321 in alive and port == 18205)
    monkeypatch.setattr(instances.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(
        instances,
        "_kill_process_tree",
        lambda pid, pgid: (killed.append((pid, pgid)), alive.discard(pid)),
    )
    monkeypatch.setattr(
        instances.subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )
    spawned = []

    def fake_popen(cmd, **kwargs):
        spawned.append((cmd, kwargs["cwd"], kwargs["env"].get("OPENPROGRAM_WEB_DEV_LIVE")))
        return FakeProc(54321)

    monkeypatch.setattr(instances.subprocess, "Popen", fake_popen)

    started = instances.start_live_ui(port=18205, timeout=2.0)
    assert started["active"] is True
    assert started["healthy"] is True
    assert started["port"] == 18205
    assert started["pid"] == 54321
    assert spawned[0][1] == str(web_dir)
    assert spawned[0][2] == "1"
    assert instances.dev_live_upstream_path().is_file()
    assert instances.status()["live_ui"]["active"] is True

    stopped = instances.stop_live_ui()
    assert stopped == {"stopped": True, "pid": 54321}
    assert killed == [(54321, 54321)]
    assert not instances.dev_live_upstream_path().exists()
    assert instances.stop_live_ui() == {"stopped": False, "pid": None}
    assert signal.SIGTERM  # keep signal ref explicit


def test_the_live_server_starts_and_stops_with_real_processes(world, monkeypatch):
    """Also where there are no process groups, with the server below the launcher that npx is."""
    import json
    import time

    from openprogram.host._platform import terminal
    from openprogram.host._platform.processes import process_alive

    repo, _, _, _, _ = world
    web_dir = repo / "apps" / "web"
    web_dir.mkdir(parents=True)
    (web_dir / "package.json").write_text("{}")
    server = "import os, time; open('server.pid', 'w').write(str(os.getpid())); time.sleep(60)"
    launcher = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {server!r}])"
    monkeypatch.setattr(terminal, "node_tool_cmd",
                        lambda argv: [sys.executable, "-c", launcher if argv[0] == "npx" else ""])
    named = web_dir / "server.pid"
    monkeypatch.setattr(instances, "_upstream_ready", lambda port: named.exists() and bool(named.read_text()))

    started = instances.start_live_ui(port=18205, timeout=30.0)
    server_pid = int(named.read_text())
    try:
        assert started["active"] and started["healthy"]
        assert json.loads(instances.dev_live_upstream_path().read_text())["pid"] == started["pid"]
    finally:
        stopped = instances.stop_live_ui()
    assert stopped == {"stopped": True, "pid": started["pid"]}
    deadline = time.monotonic() + 10
    while process_alive(server_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not process_alive(server_pid)


def test_a_process_that_ended_is_not_alive():
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    assert instances._pid_alive(ended.pid) is False
    assert instances._pid_alive(os.getpid()) is True
    assert instances._pid_alive(True) is False


def test_a_deploy_is_refused_where_the_script_cannot_run(world, monkeypatch):
    _, _, _, runs, checked_out = world
    monkeypatch.setattr(instances, "can_deploy", CAN_DEPLOY)
    monkeypatch.setattr(instances.sys, "platform", "win32")
    with pytest.raises(instances.InstanceError, match="needs macOS or Linux"):
        instances.deploy_dev()
    assert runs == checked_out == []


def _take_the_lock_over(world_path):
    script = world_path / "scripts/local-instances/refresh-dev-instance.sh"
    script.parent.mkdir(parents=True)
    script.write_text(f"# {instances.DEPLOY_LOCK_ENV}\n")


def test_the_checkout_and_the_script_run_under_one_lock(world, monkeypatch):
    _, shas, _, _, _ = world
    lock = instances.dev_state_dir() / instances.DEPLOY_LOCK
    _take_the_lock_over(instances.dev_state_dir() / "source")
    held = []
    monkeypatch.setattr(instances, "_managed_worktree", lambda _repo, path, _rev: held.append(lock.is_dir()) or path)
    monkeypatch.setattr(instances, "_run", lambda *_a: held.append((lock / "pid").is_file()))
    assert instances.deploy_dev() == shas[2]
    assert held == [True, True] and not lock.exists()


def test_the_script_of_an_older_commit_takes_the_lock_itself(world, monkeypatch):
    """It would wait for this process, which waits for it."""
    lock = instances.dev_state_dir() / instances.DEPLOY_LOCK
    held = []
    monkeypatch.setattr(instances, "_run", lambda *_a: held.append(lock.exists()))
    instances.deploy_dev()
    assert held == [False]


def test_a_lock_the_script_has_taken_over_is_not_removed_here(world, monkeypatch):
    lock = instances.dev_state_dir() / instances.DEPLOY_LOCK
    _take_the_lock_over(instances.dev_state_dir() / "source")
    monkeypatch.setattr(instances, "_run", lambda *_a: (lock / "pid").write_text("1\n"))
    instances.deploy_dev()
    assert lock.exists()


def test_a_lock_left_by_a_deploy_that_ended_does_not_block_the_next(world):
    lock = instances.dev_state_dir() / instances.DEPLOY_LOCK
    lock.mkdir(parents=True)
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    (lock / "pid").write_text(f"{ended.pid}\n")
    assert instances.deploy_dev() and not lock.exists()


def test_the_command_says_what_a_deploy_restarted(world, monkeypatch, capsys):
    import json

    from openprogram.interfaces.cli.commands.updates.dev import _cmd_dev
    from openprogram.interfaces.cli.parser import build_parser

    _, shas, _, _, _ = world
    result = {"revision": shas[2], "restarted": ["worker"], "reason": "changed: runtime", "seconds": 40.5,
              "phases": [{"name": "Worker", "seconds": 5.0}], "summary": "restarted the Worker once (changed: runtime)"}

    def run(_script, _cwd, on_line=None):
        if on_line is not None:
            on_line("[dev refresh 10:00:00] building Web assets")
        (instances.dev_state_dir() / instances.DEPLOY_RESULT_FILE).write_text(json.dumps(result))

    monkeypatch.setattr(instances, "_run", run)
    parser = build_parser()
    assert _cmd_dev(parser.parse_args(["dev", "deploy", "--json"])) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, **result}
    assert _cmd_dev(parser.parse_args(["dev", "deploy"])) == 0
    assert result["summary"] in capsys.readouterr().out

    def broken(*_a):
        raise instances.InstanceError("refresh-dev-instance.sh failed (exit 1)")

    monkeypatch.setattr(instances, "_run", broken)
    assert _cmd_dev(parser.parse_args(["dev", "deploy", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_every_step_shown_begins_with_a_line_the_deploy_prints():
    from pathlib import Path

    from openprogram.interfaces.cli.commands.updates import dev

    root = Path(__file__).resolve().parents[3]
    printed = "".join((root / name).read_text(encoding="utf-8") for name in (
        "scripts/local-instances/refresh-dev-instance.sh", "openprogram/operations/self_update/control/dev_release.py"))
    for start, step in dev._STARTS:
        assert step in dev._STEPS
        assert f'stamp "{start}' in printed or f'say("{start}' in printed or f'say(f"{start}' in printed, start
