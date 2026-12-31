"""Wave 11B tests: AES-GCM SecretVault, Egress Proxy & Docker backend."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import subprocess
import urllib.parse


from openprogram.host.backend import backend_for
from openprogram.host.backend.base import RunResult
from openprogram.host.backend.docker import (
    DockerBackend,
)
from openprogram.host.sandbox.network_policy import parse_domains
from openprogram.host.sandbox.network_runner import ManagedEgressProxy
from openprogram.state.secrets.removal import (
    active_secret_redaction_scope,
    remove_secret_values,
    remove_secrets,
)
from openprogram.state.secrets.vault import SecretVaultStore, get_secret_vault, reset_secret_vault


def test_secret_vault_encryption_precedence_and_runtime_redaction(tmp_path, monkeypatch) -> None:
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(sd))
    monkeypatch.setenv("OPENPROGRAM_ENCRYPT_SECRETS", "1")
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "m" * 32)
    reset_secret_vault()
    try:
        vault = get_secret_vault()
        meta_org = vault.set_secret("org", "org-1", "shared_key", "org-secret-9999", env_name="API_SECRET")
        meta_ws = vault.set_secret("workspace", "ws-1", "shared_key", "ws-secret-8888", env_name="API_SECRET")
        meta_proj = vault.set_secret("project", "proj-1", "proj_only", "proj-secret-7777", env_name="PROJ_SECRET")
        assert meta_org.env_name == "API_SECRET" and meta_ws.env_name == "API_SECRET" and meta_proj.env_name == "PROJ_SECRET"

        # Plaintext NEVER stored in SQLite bytes
        raw_db_bytes = (sd / "secrets" / "secrets.db").read_bytes()
        assert b"org-secret-9999" not in raw_db_bytes
        assert b"ws-secret-8888" not in raw_db_bytes
        assert b"proj-secret-7777" not in raw_db_bytes

        # Metadata listing never reveals secret value
        listed = vault.list_secrets()
        assert len(listed) == 3
        for item in listed:
            d = item.to_dict()
            assert "value" not in d and "cipher_json" not in d

        # Precedence: workspace overrides org, project adds proj_only
        resolved = vault.resolve_env(org_id="org-1", workspace_id="ws-1", project_id="proj-1")
        assert resolved == {
            "API_SECRET": "ws-secret-8888",
            "PROJ_SECRET": "proj-secret-7777",
        }

        # Runtime active_secret_redaction_scope scrubs injected arbitrary plaintexts everywhere
        with active_secret_redaction_scope(resolved):
            scrubbed_text = remove_secrets("leaked ws-secret-8888 and proj-secret-7777 in stdout")
            scrubbed_obj = remove_secret_values({"out": "header ws-secret-8888 tail"})
        assert "ws-secret-8888" not in scrubbed_text and "proj-secret-7777" not in scrubbed_text
        assert "ws-secret-8888" not in scrubbed_obj["out"]

        # Outside scope, normal text is untouched
        assert "ws-secret-8888" in remove_secrets("leaked ws-secret-8888")
        assert isinstance(vault, SecretVaultStore)
    finally:
        reset_secret_vault()


def test_managed_egress_proxy_and_docker_backend(tmp_path, monkeypatch) -> None:
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(sd))
    reset_secret_vault()
    dk: DockerBackend | None = None
    proxy: ManagedEgressProxy | None = None
    try:
        # 1. ManagedEgressProxy binds loopback, enforces auth (407) and domain allowlist (403)
        domains = parse_domains({"example.com": "allow"})
        proxy = ManagedEgressProxy(domains, bind_host="127.0.0.1", advertise_host="127.0.0.1")
        proxy_url = proxy.start()
        assert proxy.running is True
        parsed = urllib.parse.urlsplit(proxy_url)
        assert parsed.hostname == "127.0.0.1" and parsed.port and parsed.port > 0

        async def _probe_proxy():
            reader, writer = await asyncio.open_connection("127.0.0.1", parsed.port)
            writer.write(b"CONNECT evil.example.net:443 HTTP/1.1\r\nHost: evil.example.net:443\r\n\r\n")
            await writer.drain()
            line = await reader.readline()
            writer.close()
            await writer.wait_closed()
            assert b"407" in line

            import base64

            creds = base64.b64encode(f"{parsed.username}:{parsed.password}".encode()).decode()
            r2, w2 = await asyncio.open_connection("127.0.0.1", parsed.port)
            w2.write(
                f"CONNECT blocked-domain.invalid:443 HTTP/1.1\r\n"
                f"Host: blocked-domain.invalid:443\r\nProxy-Authorization: Basic {creds}\r\n\r\n".encode()
            )
            await w2.drain()
            line2 = await r2.readline()
            w2.close()
            await w2.wait_closed()
            assert b"403" in line2

        asyncio.run(_probe_proxy())
        proxy.stop()
        assert proxy.running is False
        proxy = None

        # 2. DockerBackend auto-spawns ManagedEgressProxy & scrubs vault secrets
        vault = get_secret_vault()
        vault.set_secret("workspace", "ws-a", "stripe_key", "custom-super-secret-xyz", env_name="STRIPE_SECRET")

        dk = DockerBackend(
            image="ubuntu:24.04",
            workspace_id="ws-a",
            allowed_domains={"api.openai.com": "allow"},
        )
        captured_env: dict[str, str] = {}
        captured_argv: list[str] = []

        def fake_subprocess_run(argv, **kwargs):
            captured_argv[:] = list(argv)
            if kwargs.get("env"):
                captured_env.update(kwargs["env"])
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="result=custom-super-secret-xyz",
                stderr="",
            )

        monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
        res = dk.run("echo test", timeout=10.0)
        assert isinstance(res, RunResult)
        assert dk.egress_proxy_url is not None and dk.egress_proxy_url.startswith("http://openprogram:")
        assert f"HTTP_PROXY={dk.egress_proxy_url}" in captured_argv
        assert captured_env.get("STRIPE_SECRET") == "custom-super-secret-xyz"
        assert "STRIPE_SECRET" in captured_argv
        assert "custom-super-secret-xyz" not in " ".join(captured_argv)  # secret value never in argv!
        assert "custom-super-secret-xyz" not in res.stdout  # secret never leaked back to LLM!
        dk.close()
        dk = None

        # 3. The options of a Docker machine reach its backend
        @dataclass
        class _FakeMachine:
            id: str
            method: str
            connection: dict = field(default_factory=dict)
            is_local: bool = False

        dk_machine = _FakeMachine(
            id="m-dk",
            method="docker",
            connection={
                "image": "python:3.12-slim",
                "memory_mb": 1024,
                "cpus": 2.0,
                "read_only": True,
                "workspace_id": "ws-a",
                "allowed_domains": {"pypi.org": "allow"},
            },
        )
        db = backend_for(dk_machine, session_id="s-2")
        assert isinstance(db, DockerBackend)
        assert db.memory_mb == 1024 and db.read_only is True and db.workspace_id == "ws-a"
    finally:
        if dk is not None:
            dk.close()
        if proxy is not None:
            proxy.stop()
        reset_secret_vault()
