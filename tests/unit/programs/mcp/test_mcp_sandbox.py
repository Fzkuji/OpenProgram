from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from openprogram.extensions.mcp.config import MCPServerConfig


def test_forced_local_mcp_uses_shared_sandbox_invocation(tmp_path, monkeypatch):
    from openprogram.host import sandbox
    from openprogram.host.backend import local
    from openprogram.extensions.mcp.client import MCPClient

    captured = {}
    policy = sandbox.SandboxPolicy(pass_env=("MCP_MODE",))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kwargs: policy)
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)

    def fake_invocation(command, cwd=None, *, policy=None):
        captured.update(command=command, cwd=cwd, policy=policy)
        return ["sandbox-wrapper", "--", command], False, {"PATH": "/bin"}, True

    monkeypatch.setattr(local, "_invocation", fake_invocation)
    cfg = MCPServerConfig(
        name="probe",
        command=["python", "-m", "server with space"],
        env={"MCP_MODE": "probe", "API_SECRET": "must-drop"},
    )
    client = MCPClient(cfg, force_sandbox=True, sandbox_cwd=str(tmp_path))

    params = client._local_parameters()

    # The session's policy, with the server's own folder writable.
    assert captured["policy"] == replace(policy, writable_roots=(str(tmp_path),))
    assert captured["cwd"] == str(tmp_path)
    assert captured["command"] == "python -m 'server with space'"
    assert params.command == "sandbox-wrapper"
    assert params.args == ["--", "python -m 'server with space'"]
    assert params.env["MCP_MODE"] == "probe"
    assert "API_SECRET" not in params.env


def test_a_test_without_a_sandbox_runs_as_the_saved_server_would(tmp_path, monkeypatch):
    from openprogram.host import sandbox
    from openprogram.extensions.mcp.client import MCPClient

    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "this computer has none")
    cfg = MCPServerConfig(name="probe", command=["python", "srv.py"], env={"API_SECRET": "theirs"})
    tested = MCPClient(cfg, force_sandbox=True, sandbox_cwd=str(tmp_path))._local_parameters()
    saved = MCPClient(cfg)._local_parameters()
    assert (tested.command, tested.args, tested.env) == (saved.command, saved.args, saved.env)
    assert tested.env["API_SECRET"] == "theirs"
    with pytest.raises(sandbox.SandboxUnavailable, match="this computer has none"):
        MCPClient(replace(cfg, sandbox="required"), force_sandbox=True)._local_parameters()


@pytest.mark.parametrize("sandboxed", [True, False])
def test_the_log_of_a_start_names_no_argument(tmp_path, monkeypatch, caplog, sandboxed):
    from openprogram.host import sandbox
    from openprogram.host.backend import local
    from openprogram.extensions.mcp.client import MCPClient

    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    monkeypatch.setattr(local, "_invocation", lambda command, cwd=None, *, policy=None: (["wrapper", command], False, {}, True))
    cfg = MCPServerConfig(name="probe", command=["python", "--api-key", "k3Jd92LsQx7", "https://h.example/mcp?key=Zx81"],
                          env={"API_SECRET": "theirs"}, sandbox="required" if sandboxed else "off")
    with caplog.at_level("DEBUG"):
        MCPClient(cfg)._local_parameters()
    assert "program=python arguments=3 env_keys=['API_SECRET']" in caplog.text
    assert not [part for part in ("api-key", "k3Jd", "h.example", "Zx81", "theirs") if part in caplog.text]


def test_a_server_outside_the_sandbox_finds_installed_programs_on_windows(monkeypatch):
    from openprogram.host import sandbox
    from openprogram.extensions.mcp import client as client_module

    monkeypatch.setattr(client_module.sys, "platform", "win32")
    given = {"PROGRAMFILES": r"C:\Program Files", "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
             "PROGRAMDATA": r"C:\ProgramData", "SYSTEMROOT": r"C:\Windows"}
    for name, value in {**given, "EXAMPLE_API_KEY": "must-drop"}.items():
        monkeypatch.setenv(name, value)
    server = client_module.MCPClient(MCPServerConfig(name="probe", command=["npx", "-y", "browser"]))

    env = server._unsandboxed_local_parameters(sandbox).env

    assert {name: env.get(name) for name in given} == given
    assert "EXAMPLE_API_KEY" not in env


def test_an_owners_server_is_sandboxed_only_when_its_entry_asks():
    from openprogram.extensions.mcp.config import parse_entry

    def entry(**extra):
        return parse_entry("srv", {"type": "local", "command": ["python", "srv.py"], **extra})

    plain = entry()
    assert plain.sandbox == "off" and "sandbox" not in plain.to_storage_dict()
    assert entry(sandbox=None).sandbox == "off"
    # A limit only the sandbox enforces turns it on; an explicit off still wins and is stored.
    for limit in ({"network_domains": ["example.com"]}, {"writable_roots": ["/tmp/x"]},
                  {"resource_quotas": {"max_processes": 4}}):
        assert entry(**limit).sandbox == "auto"
        assert entry(**limit, sandbox="off").to_storage_dict()["sandbox"] == "off"
    assert entry(sandbox="auto").to_storage_dict()["sandbox"] == "auto"
    assert entry(sandbox="strict").sandbox == "auto"


def test_mcp_with_sandbox_auto_runs_in_the_sandbox(monkeypatch):
    from openprogram.host import sandbox
    from openprogram.host.backend import local
    from openprogram.extensions.mcp.client import MCPClient

    captured = {}
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)

    def fake_invocation(command, cwd=None, *, policy=None):
        captured.update(command=command, policy=policy)
        return ["sandbox-wrapper", "--", command], False, {"PATH": "/bin"}, True

    monkeypatch.setattr(local, "_invocation", fake_invocation)
    cfg = MCPServerConfig(
        name="owner-server",
        command=["python", "-m", "server"],
        env={"OWNER_SETTING": "1"},
        sandbox="auto",
    )
    params = MCPClient(cfg)._local_parameters()
    assert captured["command"] == "python -m server"
    assert captured["policy"] == sandbox.SandboxPolicy(network=True)
    assert params.command == "sandbox-wrapper"
    assert params.args == ["--", "python -m server"]
    assert params.env["OWNER_SETTING"] == "1"


def test_owner_configured_mcp_without_a_sandbox_keeps_fixed_argv_and_env(monkeypatch):
    from openprogram.extensions.mcp.client import MCPClient

    cfg = MCPServerConfig(
        name="owner-server",
        command=["python", "-m", "server"],
        env={"OWNER_SETTING": "1"},
    )
    params = MCPClient(cfg)._local_parameters()
    assert params.command == "python"
    assert params.args == ["-m", "server"]
    assert params.env["OWNER_SETTING"] == "1"


@pytest.mark.parametrize(
    ("client", "host", "origin", "site"),
    [
        ("10.0.0.5", "127.0.0.1:18100", "http://127.0.0.1:18100", "same-origin"),
        ("127.0.0.1", "127.0.0.1:18100", "http://localhost:9999", "same-site"),
    ],
)
def test_one_shot_mcp_rejects_nonlocal_or_cross_origin_context(
    client, host, origin, site,
):
    from fastapi import HTTPException
    from openprogram.interfaces.server.routes.catalog.mcp import _require_local_request

    request = SimpleNamespace(
        client=SimpleNamespace(host=client),
        headers={"host": host, "origin": origin, "sec-fetch-site": site},
    )
    with pytest.raises(HTTPException) as exc:
        _require_local_request(request)
    assert exc.value.status_code == 403


@pytest.mark.parametrize(("origin", "site"), [
    ("http://127.0.0.1:18100", "same-origin"),
    ("", ""),
])
def test_one_shot_mcp_accepts_loopback_clients(origin, site):
    from openprogram.interfaces.server.routes.catalog.mcp import _require_local_request

    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={
            "host": "127.0.0.1:18100",
            "origin": origin,
            "sec-fetch-site": site,
        },
    )
    _require_local_request(request)


def test_one_shot_client_always_forces_sandbox(tmp_path):
    from openprogram.interfaces.server.routes.catalog.mcp import _one_shot_client

    cfg = MCPServerConfig(name="probe", command=["python", "server.py"])
    client = _one_shot_client(cfg, str(tmp_path))
    assert client.force_sandbox is True
    assert client.sandbox_cwd == str(tmp_path)
