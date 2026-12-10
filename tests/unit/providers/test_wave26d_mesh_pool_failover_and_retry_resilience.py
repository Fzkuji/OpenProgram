"""Wave 26D Tests: Mesh/P2P GPU tenant-pool failover hardening & Retry-After / jittered backoff."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.models.auth.tenant_resolver import (
    TenantResolvedCredential,
    get_deployment_rate_tracker,
    reset_tenant_resolver_state,
)
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.providers.failures.errors import ErrorReason, LLMError
from openprogram.models.providers.streaming.credential_failover import (
    _TenantPoolRun,
    _is_verified_mesh_inference_url,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventError,
    EventStart,
    Model,
    ModelCost,
    SimpleStreamOptions,
    TextContent,
)
from openprogram.runtime.agent.loop.retry import (
    RetrySettings,
    compute_backoff_ms,
    compute_retry_delay_ms,
    extract_retry_after_ms,
    is_retryable_error,
)
from openprogram.runtime.agent.loop.session import AgentSession
from openprogram.state.provider_pools import ProviderDeployment


@pytest.fixture(autouse=True)
def _clean_tracker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    reset_tenant_resolver_state()
    yield
    reset_tenant_resolver_state()


def _model(provider: str = "ollama", model_id: str = "llama3:8b") -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="openai-completions",
        provider=provider,
        base_url="https://api.example.invalid/v1",
        reasoning=False,
        input=["text"],
        cost=ModelCost(input=0.0, output=0.0, cache_read=0.0, cache_write=0.0),
        context_window=32768,
        max_tokens=4096,
    )


def _dep_and_cred(
    dep_id: str,
    *,
    base_url: str,
    secret_name: str = "API_KEY",
    provider_id: str = "ollama",
) -> TenantResolvedCredential:
    dep = ProviderDeployment(
        deployment_id=dep_id,
        scope_type="workspace",
        scope_id="ws-1",
        provider=provider_id,
        label=f"label-{dep_id}",
        secret_scope_type="workspace",
        secret_scope_id="ws-1",
        secret_name=secret_name,
        base_url=base_url,
        region="",
        model_alias="llama3:8b",
        headers={},
        weight=10,
        rpm_limit=None,
        tpm_limit=None,
        billing_mode="byok",
        markup_bps=0,
        priority=1,
        enabled=True,
        created_at=1.0,
        updated_at=1.0,
    )
    cred = Credential(
        provider_id=provider_id,
        kind="api_key",
        id=f"pool:byok:{dep_id}",
        label=f"label-{dep_id}",
        payload=CredentialData(
            kind="api_key",
            auth_value="secret-tok",
            base_url=base_url,
            headers={},
        ),
        metadata={"deployment_id": dep_id},
    )
    return TenantResolvedCredential(
        deployment=dep,
        credential=cred,
        billing_mode="byok",
        markup_bps=0,
        base_url=base_url,
        headers={},
    )


def test_verified_mesh_inference_url_gate_blocks_regular_http_and_metadata():
    mesh_loopback = _dep_and_cred(
        "mesh_inf_nodeb_llama3",
        secret_name="MESH_INF_TOK_nodeb",
        base_url="http://127.0.0.1:18100/api/mesh/nodes/nodeb/inference/proxy/ollama/llama3:8b",
    )
    assert _is_verified_mesh_inference_url(mesh_loopback.deployment, mesh_loopback.base_url) is True

    mesh_metadata = _dep_and_cred(
        "mesh_inf_nodeb_meta",
        secret_name="MESH_INF_TOK_nodeb",
        base_url="http://169.254.169.254/latest/meta-data",
    )
    assert _is_verified_mesh_inference_url(mesh_metadata.deployment, mesh_metadata.base_url) is False

    regular_http = _dep_and_cred(
        "dep_regular_1",
        secret_name="OPENAI_KEY",
        base_url="http://127.0.0.1:8080/v1",
    )
    assert _is_verified_mesh_inference_url(regular_http.deployment, regular_http.base_url) is False

    async def _run():
        # Regular HTTP localhost deployment must still fail SSRF check in _TenantPoolRun,
        # while verified mesh_inf_* loopback deployment succeeds!
        pool = [regular_http, mesh_loopback]

        def _fake_select(provider, *, org_id=None, workspace_id=None, exclude=frozenset()):
            for item in pool:
                if item.deployment.deployment_id not in exclude:
                    return item
            return None

        import openprogram.models.auth.tenant_resolver as tr

        orig = tr.select_tenant_deployment
        tr.select_tenant_deployment = _fake_select
        seen_bases: list[str] = []
        try:
            async def _attempt(opts: SimpleStreamOptions):
                seen_bases.append(str(opts.credential.base_url or ""))
                msg = AssistantMessage(
                    content=[TextContent(text="ok-p2p")],
                    api="openai-completions",
                    provider="ollama",
                    model="llama3:8b",
                    stop_reason="stop",
                    timestamp=1,
                )
                yield EventStart(partial=msg)
                yield EventDone(reason="stop", message=msg)

            run = _TenantPoolRun(
                "ollama",
                _model(),
                "llama3:8b",
                SimpleStreamOptions(),
                _attempt,
                org_id=None,
                workspace_id="ws-1",
                byok_only=True,
            )
            events = [ev async for ev in run.events()]
            assert seen_bases == [mesh_loopback.base_url]
            assert any(isinstance(ev, EventDone) and ev.message.content[0].text == "ok-p2p" for ev in events)
        finally:
            tr.select_tenant_deployment = orig

    asyncio.run(_run())


def test_tenant_pool_fails_over_on_network_exception_and_pre_content_error_event(monkeypatch: pytest.MonkeyPatch):
    import openprogram.models.auth.tenant_resolver as tr

    dep1 = _dep_and_cred("mesh_inf_n1", secret_name="MESH_INF_TOK_n1", base_url="http://127.0.0.1:18100/api/mesh/nodes/n1/inference/proxy/ollama/m")
    dep2 = _dep_and_cred("mesh_inf_n2", secret_name="MESH_INF_TOK_n2", base_url="http://127.0.0.1:18100/api/mesh/nodes/n2/inference/proxy/ollama/m")
    dep3 = _dep_and_cred("dep_cloud_3", secret_name="CLOUD_TOK", base_url="https://93.184.216.34/v1")

    pool = [dep1, dep2, dep3]

    def _fake_select(provider, *, org_id=None, workspace_id=None, exclude=frozenset()):
        for item in pool:
            if item.deployment.deployment_id not in exclude:
                return item
        return None

    monkeypatch.setattr(tr, "select_tenant_deployment", _fake_select)

    async def _run():
        attempts: list[str] = []

        async def _attempt(opts: SimpleStreamOptions):
            cred_id = str(opts.credential.credential_id)
            attempts.append(cred_id)
            if cred_id == dep1.credential.id:
                raise LLMError(message="dial tcp timed out", reason=ErrorReason.TRANSPORT, retryable=True)
            if cred_id == dep2.credential.id:
                err_msg = AssistantMessage(
                    content=[],
                    api="openai-completions",
                    provider="ollama",
                    model="llama3:8b",
                    stop_reason="error",
                    error_message="429 Too Many Requests; Retry-After: 5",
                    error_retryable=True,
                    timestamp=1,
                )
                yield EventStart(partial=err_msg)
                yield EventError(reason="error", error=err_msg)
                return
            ok_msg = AssistantMessage(
                content=[TextContent(text="recovered-on-dep3")],
                api="openai-completions",
                provider="ollama",
                model="llama3:8b",
                stop_reason="stop",
                timestamp=2,
            )
            yield EventStart(partial=ok_msg)
            yield EventDone(reason="stop", message=ok_msg)

        run = _TenantPoolRun(
            "ollama",
            _model(),
            "llama3:8b",
            SimpleStreamOptions(),
            _attempt,
            org_id=None,
            workspace_id="ws-1",
            byok_only=True,
        )
        events = [ev async for ev in run.events()]
        assert attempts == [dep1.credential.id, dep2.credential.id, dep3.credential.id]
        tracker = get_deployment_rate_tracker()
        assert tracker.in_cooldown("mesh_inf_n1") is True
        assert tracker.in_cooldown("mesh_inf_n2") is True
        assert sum(1 for ev in events if isinstance(ev, EventStart)) == 1
        assert any(isinstance(ev, EventDone) and ev.message.content[0].text == "recovered-on-dep3" for ev in events)
        assert not any(isinstance(ev, EventError) for ev in events)

    asyncio.run(_run())


def test_tenant_pool_does_not_fail_over_on_non_retryable_invalid_request(monkeypatch: pytest.MonkeyPatch):
    import openprogram.models.auth.tenant_resolver as tr

    dep1 = _dep_and_cred("dep_a", base_url="https://93.184.216.34/v1")
    dep2 = _dep_and_cred("dep_b", base_url="https://93.184.216.35/v1")

    def _fake_select(provider, *, org_id=None, workspace_id=None, exclude=frozenset()):
        for item in (dep1, dep2):
            if item.deployment.deployment_id not in exclude:
                return item
        return None

    monkeypatch.setattr(tr, "select_tenant_deployment", _fake_select)

    async def _run():
        attempts: list[str] = []

        async def _attempt(opts: SimpleStreamOptions):
            attempts.append(str(opts.credential.credential_id))
            bad_msg = AssistantMessage(
                content=[],
                api="openai-completions",
                provider="openai",
                model="gpt-5",
                stop_reason="error",
                error_message="400 invalid_request_error: context length exceeded",
                error_retryable=False,
                timestamp=1,
            )
            yield EventStart(partial=bad_msg)
            yield EventError(reason="error", error=bad_msg)

        run = _TenantPoolRun(
            "openai",
            _model("openai", "gpt-5"),
            "gpt-5",
            SimpleStreamOptions(),
            _attempt,
            org_id=None,
            workspace_id="ws-1",
            byok_only=True,
        )
        events = [ev async for ev in run.events()]
        assert attempts == [dep1.credential.id]
        assert any(isinstance(ev, EventError) for ev in events)

    asyncio.run(_run())


def test_retry_patterns_retry_after_and_jittered_backoff(monkeypatch: pytest.MonkeyPatch):
    # New retryable error patterns + taxonomy override preserved.
    assert is_retryable_error(SimpleNamespace(stop_reason="error", error_message="HTTP 529 Overloaded", error_retryable=None)) is True
    assert is_retryable_error(SimpleNamespace(stop_reason="error", error_message="ECONNRESET by peer", error_retryable=None)) is True
    assert is_retryable_error(SimpleNamespace(stop_reason="error", error_message="httpx.RemoteProtocolError", error_retryable=None)) is True
    assert is_retryable_error(SimpleNamespace(stop_reason="error", error_message="529 Overloaded", error_retryable=False)) is False

    # Structured & text Retry-After extraction.
    assert extract_retry_after_ms(SimpleNamespace(error_retry_after_s=4.5, error_message="")) == 4500
    assert extract_retry_after_ms(SimpleNamespace(error_retry_after_s=float("nan"), error_message="Retry-After: 7")) == 7000
    assert extract_retry_after_ms(SimpleNamespace(error_message="Please try again in 1500 ms")) == 1500
    assert extract_retry_after_ms(SimpleNamespace(error_message="Retry-After: 999999")) == 300_000
    assert extract_retry_after_ms(SimpleNamespace(error_retry_after_s=True, error_message="")) is None

    # Deterministic compute_backoff_ms preserved; compute_retry_delay_ms adds cap + symmetric jitter + Retry-After floor.
    assert compute_backoff_ms(1, 2000) == 2000
    assert compute_backoff_ms(3, 2000) == 8000
    assert compute_retry_delay_ms(1, 2000, jitter_ratio=0.2, rng=lambda: 0.0) == 1600
    assert compute_retry_delay_ms(1, 2000, jitter_ratio=0.2, rng=lambda: 1.0) == 2400
    assert compute_retry_delay_ms(1, 2000, max_delay_ms=10_000, retry_after_ms=6500, jitter_ratio=0.2, rng=lambda: 0.0) == 6500
    assert compute_retry_delay_ms(6, 2000, max_delay_ms=10_000, retry_after_ms=25_000, jitter_ratio=0.0) == 10_000

    # AgentSession honors Retry-After cleanly without waiting in real time.
    recorded_delays: list[int] = []
    orig_delay_fn = compute_retry_delay_ms

    def _capture_delay(*args, **kwargs) -> int:
        recorded_delays.append(orig_delay_fn(*args, **kwargs))
        return 0

    monkeypatch.setattr("openprogram.runtime.agent.loop.session.compute_retry_delay_ms", _capture_delay)

    async def _run_session():
        call_count = 0

        async def _stream(_model_obj, _ctx, _opts=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                err = AssistantMessage(
                    content=[],
                    api="openai-completions",
                    provider="openai",
                    model="gpt-5",
                    stop_reason="error",
                    error_message="429 rate limited; Retry-After: 9",
                    error_retryable=True,
                    timestamp=1,
                )
                yield EventStart(partial=err)
                yield EventError(reason="error", error=err)
                return
            ok = AssistantMessage(
                content=[TextContent(text="done-after-retry")],
                api="openai-completions",
                provider="openai",
                model="gpt-5",
                stop_reason="stop",
                timestamp=2,
            )
            yield EventStart(partial=ok)
            yield EventDone(reason="stop", message=ok)

        sess = AgentSession(
            _model("openai", "gpt-5"),
            stream_fn=_stream,
            retry=RetrySettings(enabled=True, max_retries=2, base_delay_ms=1000, max_delay_ms=30_000, jitter_ratio=0.0),
        )
        final = await sess.run("hello")
        assert call_count == 2
        assert final is not None and final.content[0].text == "done-after-retry"
        assert recorded_delays == [9000]

    asyncio.run(_run_session())
