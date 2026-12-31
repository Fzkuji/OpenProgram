"""Wave 10F regression tests covering all Wave-10 review P0/P1/P2 fixes."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from openprogram.extensions.mcp.token_storage import FileTokenStorage
from openprogram.host.backend.docker import DockerBackend
from openprogram.interfaces.channels import accounts as channel_accounts
from openprogram.interfaces.server.rbac import authorize_ws_action
from openprogram.interfaces.server.replay_buffer import FrameReplayBuffer
from openprogram.interfaces.server.routes.execution import processes as processes_routes
import openprogram.interfaces.server.server  # noqa: F401
from openprogram.interfaces.server.server_runtime import broadcasts
from openprogram.models.providers.structured_output import repair_json_candidate
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.runtime.execution.control.submission import trusted_runtime_actor
from openprogram.state.secrets.envelope import EnvelopeDecryptionError
from openprogram.state.files.private import PrivateAtomicWriteError
from openprogram.state.secrets.removal import redact_pii_and_secrets


def test_p0_cross_tenant_sse_ws_and_rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))

    # P0-1: trusted_runtime_actor maps workspace_id -> project_ids
    actor = trusted_runtime_actor({
        "state": {
            "authority": {
                "speaker_kind": "oauth_client",
                "speaker_id": "oauth_client/k1",
                "speaker_display": "OwnerKey",
                "principal_id": "u1",
                "authority_tier": "owner",
                "interaction": "non-interactive",
                "role": "owner",
                "scopes": ["*"],
                "workspace_id": "ws-a",
            }
        }
    })
    assert actor is not None and actor["project_ids"] == ("ws-a",)

    monkeypatch.setattr(
        "openprogram.runtime.execution.projections.public.project_id_for_session",
        lambda sid: "ws-b" if sid == "sess-in-ws-b" else ("ws-a" if sid == "s-ws-a" else None),
    )

    ledger = UsageLedger(tmp_path / "usage.db")
    ledger.append(UsageEvent(
        ts=10.0, tokens_known=True, input_tokens=10, output_tokens=5,
        provider="anthropic", model_id="claude-sonnet", call_kind="chat",
        cost_total=0.01, cost_source="table", workspace_id="ws-a", tenant_id="ws-a",
        break_cause="system_changed",
    ))
    ledger.append(UsageEvent(
        ts=10.0, tokens_known=True, input_tokens=10, output_tokens=5,
        provider="anthropic", model_id="claude-sonnet", call_kind="chat",
        cost_total=0.01, cost_source="table", workspace_id="ws-b", tenant_id="ws-b",
        break_cause="tools_changed",
    ))

    # P1-1: cache_health_summary scopes break_cause to requested workspace
    ch_a = ledger.cache_health_summary(workspace_id="ws-a")
    assert ch_a["break_causes"] == {"system_changed": 1}

    ledger.close()

    # P0-4: Fail-closed SSE ReplayBuffer & WS broadcasts (including "*" bypass fixed for workspace-bound keys)
    buf = FrameReplayBuffer()
    buf.record(json.dumps({"type": "ev", "session_id": "s-none", "workspace_id": "ws-b"}))
    buf.record(json.dumps({"type": "ev", "session_id": "s-none"}))
    sl = buf.replay_since(0, workspace_id="ws-a", session_ids={"s-a"})
    assert sl.entries == ()

    ws_wild_a = SimpleNamespace(scope={"state": {"authority": {"speaker_kind": "oauth_client", "scopes": ["*"], "workspace_id": "ws-a"}}})
    assert broadcasts._ws_allows_broadcast(ws_wild_a, {"type": "ev", "session_id": "s-unmapped"}, "s-unmapped", "ws-b") is False
    assert broadcasts._ws_allows_broadcast(ws_wild_a, {"type": "ev", "session_id": "s-unmapped"}, "s-unmapped", None) is False
    assert broadcasts._ws_allows_broadcast(ws_wild_a, {"type": "ev", "session_id": "s-ws-a"}, "s-ws-a", None) is True
    assert broadcasts._ws_allows_broadcast(ws_wild_a, {"type": "ev", "session_id": "s1"}, "s1", "ws-a") is True

    # P0-5: Strict WS RBAC allowlist denies privileged/unmapped actions even with chat:write
    chat_scope = {"state": {"authority": {"speaker_kind": "oauth_client", "scopes": ["ws:connect", "chat:read", "chat:write"]}}}
    assert authorize_ws_action(chat_scope, "chat") == (True, None)
    assert authorize_ws_action(chat_scope, "set_sandbox")[0] is False
    assert authorize_ws_action(chat_scope, "unknown_backdoor_action")[0] is False


def test_p0_envelope_docker_and_p1_fixes(tmp_path, monkeypatch):
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(sd))

    # P0-6: Corrupted encrypted credentials NEVER wiped silently on _update / update_credentials
    monkeypatch.setenv("OPENPROGRAM_ENCRYPT_SECRETS", "1")
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "a" * 32)
    res = channel_accounts.save_credentials("slack", "acc1", {"bot_token": "xoxb-secret"})
    assert res.revision
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "b" * 32)
    with pytest.raises((PrivateAtomicWriteError, EnvelopeDecryptionError)):
        channel_accounts.update_credentials("slack", "acc1", {"extra": "1"})
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "a" * 32)
    assert channel_accounts.load_credentials("slack", "acc1") == {"bot_token": "xoxb-secret"}
    assert "xoxb-secret" not in channel_accounts.account_credentials_path("slack", "acc1").read_text(encoding="utf-8")

    tok_store = FileTokenStorage("srv")
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "a" * 32)
    tok_store._write({"tokens": {"access_token": "secret"}})
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "b" * 32)
    with pytest.raises((PrivateAtomicWriteError, EnvelopeDecryptionError)):
        tok_store._update(lambda d: d.update({"x": 1}))
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "a" * 32)
    assert tok_store._read() == {"tokens": {"access_token": "secret"}}

    # P0-8: DockerBackend port bounds rejected
    with pytest.raises(ValueError, match="container_port"):
        DockerBackend(image="ubuntu:24.04", publish_ports=((-1, 80),))

    # P1-7: String-aware JSON trailing-comma repair preserves ', ]' inside strings
    repaired = repair_json_candidate('```json\n{"note": "keep, ] this", "nums": [1, 2,],}\n```')
    assert json.loads(repaired) == {"note": "keep, ] this", "nums": [1, 2]}

    # P1-9: Invalid JSON body on resize route returns 400 (not 503)
    app_proc = FastAPI()

    class _FakeProcStore:
        def get(self, pid: str):
            return {"id": pid, "session_id": "s1"}

    monkeypatch.setattr(processes_routes, "ProcessStore", _FakeProcStore)
    monkeypatch.setattr(processes_routes, "_authorize", lambda *a, **kw: None)
    processes_routes.register(app_proc)

    async def _check_resize_400():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_proc), base_url="http://test") as c:
            r = await c.post("/api/process/p1/resize", content=b"{bad", headers={"content-type": "application/json"})
            assert r.status_code == 400

    asyncio.run(_check_resize_400())

    # P1-13: redact_pii_and_secrets single pass preserves nested & string scrubbing
    scrub = redact_pii_and_secrets({"a": [{"email": "u@example.com", "api_key": "raw"}]})
    assert scrub["a"][0]["email"] == "[email redacted]" and scrub["a"][0]["api_key"] == "[secret removed]"
