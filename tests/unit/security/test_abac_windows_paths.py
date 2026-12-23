"""On Windows an ABAC policy on a path argument holds for every spelling of the file."""
from __future__ import annotations

import os

import pytest

from openprogram.host._platform.command_shell import msys_path
from openprogram.state.abac_policy import ABACPolicyEngine, evaluate_conditions

windows = pytest.mark.skipif(os.name != "nt", reason="Windows paths")


def met(condition, path, key="path") -> bool:
    return evaluate_conditions({f"resource.args.{key}": condition}, {"resource": {"args": {key: path}}})


@windows
def test_a_policy_holds_for_every_spelling_of_a_path(tmp_path):
    secret = tmp_path / "Secret"
    secret.mkdir()
    (secret / "key.txt").write_text("x")
    native = str(secret / "key.txt")
    drive, rest = os.path.splitdrive(native)
    share = f"\\\\localhost\\{drive[0]}${rest}"
    called = (native, native.replace("\\", "/"), native.upper(), msys_path(native), share, "\\\\?\\" + native,
              f"{secret}\\..\\Secret\\key.txt", native + ".")
    if os.path.splitdrive(os.getcwd())[0].casefold() == drive.casefold():
        called += (rest, rest.replace("\\", "/"))  # From the root of the current drive.
    folders = (f"{secret}\\", secret.as_posix() + "/", msys_path(str(secret)) + "/")
    for path in called:
        for written in (native, secret.as_posix() + "/key.txt", msys_path(native)):
            assert met(written, path) and met({"eq": written}, path) and met({"in": ["x", written]}, path), (written, path)
            assert not met({"neq": written}, path) and not met({"not_in": [written]}, path)
            assert met({"contains": written}, [path], "paths") and met({"intersects": [written]}, [path], "paths")
        for folder in folders:
            assert met({"prefix": folder}, path) and met({"glob": folder + "*"}, path), (folder, path)
            assert not evaluate_conditions({"not": {"resource.args.path": {"prefix": folder}}},
                                           {"resource": {"args": {"path": path}}})
        assert met({"contains": "/secret/"}, path) and not met({"not_contains": "\\Secret\\"}, path)
    for other in (f"{tmp_path}\\Secretary\\key.txt", f"{tmp_path}\\other.txt", "key.txt", None):
        assert not any(met({"prefix": folder}, other) or met({"glob": folder + "*"}, other) for folder in folders)
        assert not met(native, other)


@windows
def test_a_policy_follows_a_link_and_tmp(tmp_path, monkeypatch):
    from openprogram.host._platform import host_facts
    from openprogram.host._platform.filesystem import link_directory

    (tmp_path / "real").mkdir()
    link_directory(tmp_path / "real", tmp_path / "link")
    assert met({"prefix": f"{tmp_path}\\real\\"}, f"{tmp_path}/link/a.txt")
    assert met({"glob": f"{tmp_path}/link/*"}, f"{tmp_path}\\real\\a.txt")
    monkeypatch.setattr(host_facts, "git_bash_temp_folder", lambda: str(tmp_path / "real"))
    assert met({"prefix": "/tmp/"}, f"{tmp_path}\\real\\a.txt") and met({"prefix": f"{tmp_path}\\real\\"}, "/tmp/a.txt")


@windows
def test_a_policy_that_ends_at_the_name_of_a_link_holds_for_what_is_in_it(tmp_path):
    from openprogram.host._platform.filesystem import link_directory

    (tmp_path / "vault").mkdir()
    link_directory(tmp_path / "vault", tmp_path / "link")
    link, real = str(tmp_path / "link"), str(tmp_path / "vault")
    for condition in ({"prefix": link}, {"glob": link + "*"}, {"glob": link + "\\*"}, {"prefix": link + "\\"}):
        for folder in (link, link.replace("\\", "/"), msys_path(link), real, real.upper()):
            assert met(condition, folder + "\\a.txt"), (condition, folder)
        for other in (real + "2\\a.txt", f"{tmp_path}\\other\\a.txt", "vault\\a.txt"):
            assert not met(condition, other), (condition, other)
    # An unfinished name still covers every name that begins so, the link's own included.
    assert met({"prefix": str(tmp_path / "li")}, link.replace("\\", "/") + "/a.txt")
    assert met({"glob": f"{tmp_path}\\*\\a.txt"}, link.replace("\\", "/") + "/a.txt")


@windows
def test_a_path_on_another_machine_is_compared_as_text():
    def there(condition, path) -> bool:
        return evaluate_conditions({"resource.args.path": condition},
                                   {"resource": {"args": {"path": path}}, "context": {"remote_files": True}})
    assert there({"prefix": "/srv/"}, "/srv/a") and there("/srv/a", "/srv/a") and not there({"neq": "/srv/a"}, "/srv/a")
    for condition in ({"prefix": "C:/srv/"}, {"prefix": "/SRV/"}, {"eq": "/srv/A"}, {"glob": "C:\\srv\\*"}):
        assert not there(condition, "/srv/a"), condition
    assert there({"neq": "/srv/A"}, "/srv/a") and there({"prefix": "C:/Srv/"}, "c:\\srv\\a")


def test_the_decision_tells_a_policy_that_files_are_on_another_machine(monkeypatch):
    from openprogram.host import machines
    from openprogram.host.machines import Connection, Machine
    from openprogram.runtime.permissions.policy import _files_are_remote

    def unusable():
        raise machines.MachineError("removed")

    for machine, remote in ((machines.local_machine({}), False),
                            (Machine("devbox", "Dev box", Connection("ssh", {"target": "me@devbox"})), True)):
        monkeypatch.setattr(machines, "current_environment", lambda: machine)
        assert _files_are_remote() is remote
    monkeypatch.setattr(machines, "current_environment", unusable)
    assert _files_are_remote() is False


def test_other_text_is_compared_as_written():
    for key in ("query", "command"):
        assert not met("C:/x", "c:\\x", key)
    assert not evaluate_conditions({"resource.path": "C:/x"}, {"resource": {"path": "c:\\x"}})
    assert met({"exists": False}, None) and not met({"prefix": 1}, "/a") and not met({"not_in": "x"}, "/a")
    assert met("/srv/a", "/srv/a") and met({"prefix": "/srv/"}, "/srv/a") and not met({"prefix": "/srv/"}, "/etc/a")
    if os.name != "nt":
        assert not met("/srv/a", "/srv/A") and not met("C:/x", "c:\\x")


@windows
def test_the_engine_denies_the_git_bash_and_share_spellings(tmp_path):
    engine = ABACPolicyEngine(db_path=tmp_path / "abac.db")
    on_drive = ("/vault/a", "\\vault\\a") if os.getcwd()[:2].upper() == "C:" else ()
    try:
        engine.upsert_policy(name="no secrets", effect="deny",
                             conditions={"resource.tool": "read", "resource.args.file_path": {"prefix": "C:/vault/"}})
        for path in ("C:/vault/a", "C:\\vault\\a", "/c/vault/a", "\\\\localhost\\C$\\vault\\a", "c:/VAULT/a", *on_drive):
            decision = engine.simulate(action="tool:execute", resource={"tool": "read", "args": {"file_path": path}})
            assert decision["effect"] == "deny", path
        assert engine.simulate(action="tool:execute", resource={"tool": "read", "args": {"file_path": "C:/work/a"}})["effect"] == "abstain"
    finally:
        engine.close()
