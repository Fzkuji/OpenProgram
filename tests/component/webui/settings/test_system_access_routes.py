import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.interfaces.server.routes import self_updates
from openprogram.host import system_access
from openprogram.operations.self_update.control.projection import ProjectionAccessError
import openprogram.runtime.execution as execution_module
from openprogram.runtime.execution import AttemptStore, CapabilitySet, ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.runtime.permissions.authority import owner_authority


def test_status_never_requests_and_remote_setup_is_denied(monkeypatch):
    app = FastAPI()
    system_routes.register(app)
    monkeypatch.setattr(system_access, 'report', lambda: {'capabilities': []})
    requested = []
    monkeypatch.setattr(system_access, 'request_access', lambda cap, **kwargs: requested.append((cap, kwargs)) or {'status': 'granted'})
    monkeypatch.setattr(self_updates, 'require_owner', lambda request: None)
    with TestClient(app, client=('203.0.113.4', 4000)) as client:
        assert client.get('/api/system/access').json() == {'capabilities': []}
        assert client.post('/api/system/access/accessibility').status_code == 403
    assert requested == []
    with TestClient(app, base_url='http://127.0.0.1:18100', headers={'origin': 'http://127.0.0.1:18100'}, client=('127.0.0.1', 4000)) as client:
        assert client.post('/api/system/access/accessibility').json()['status'] == 'granted'
        assert client.post('/api/system/access/accessibility?open_settings=true').json()['status'] == 'granted'
    assert requested == [('accessibility', {'open_settings': False}), ('accessibility', {'open_settings': True})]


def test_unified_setup_is_explicit_local_owner_action(monkeypatch):
    app = FastAPI()
    system_routes.register(app)
    monkeypatch.setattr(self_updates, 'require_owner', lambda request: None)
    calls = []
    monkeypatch.setattr(system_access, 'setup_all_access', lambda: calls.append(True) or {
        'status': 'granted', 'capabilities': [], 'requested_capabilities': [],
        'remaining_capabilities': [],
    })
    with TestClient(app, base_url='http://127.0.0.1:18100',
                    headers={'origin': 'http://127.0.0.1:18100'},
                    client=('127.0.0.1', 4000)) as client:
        assert client.post('/api/system/access/setup').json()['status'] == 'granted'
    assert calls == [True]


def test_non_owner_cannot_prompt(monkeypatch):
    app = FastAPI()
    system_routes.register(app)
    def deny(request):
        raise ProjectionAccessError('denied')
    monkeypatch.setattr(self_updates, 'require_owner', deny)
    with TestClient(app, base_url='http://127.0.0.1:18100', headers={'origin': 'http://127.0.0.1:18100'}, client=('127.0.0.1', 4000)) as client:
        assert client.post('/api/system/access/accessibility').status_code == 403


def test_reverse_proxy_cannot_request_system_permission(monkeypatch):
    app = FastAPI()
    system_routes.register(app)
    monkeypatch.setattr(self_updates, 'require_owner', lambda request: None)
    calls = []
    monkeypatch.setattr(system_access, 'request_access', lambda cap: calls.append(cap))
    with TestClient(app, base_url='https://remote.example', client=('127.0.0.1', 4000)) as client:
        assert client.post('/api/system/access/accessibility', headers={
            'origin': 'https://remote.example', 'x-forwarded-for': '203.0.113.4'}).status_code == 403
    with TestClient(app, base_url='http://127.0.0.1:18100', client=('127.0.0.1', 4000)) as client:
        assert client.post('/api/system/access/accessibility').status_code == 403
    assert calls == []


def test_system_access_waits_are_scoped_and_not_questions(monkeypatch, tmp_path):
    store = ExecutionStore(tmp_path / "execution.db")
    revision = store.create_revision(manifest={"entrypoint": "agent"})
    execution = store.create_execution(
        execution_id="exec-system-route", run_id="run-system-route",
        session_id="session-system-route", revision_id=revision.revision_id,
        capabilities=CapabilitySet(pause=True),
    )
    attempt_store = AttemptStore(store)
    leased, reserved = attempt_store.lease(
        execution.execution_id, expected_version=execution.status_version,
        owner_id="route-test",
    )
    attempt_store.activate(
        leased.attempt_id, generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    DurableWaitStore(store).open_wait(
        wait_id="wait-system-route", execution_id=execution.execution_id,
        attempt_id=leased.attempt_id, generation=leased.generation,
        kind="system_access", request={
            "required_capabilities": ["screen_recording"],
            "capabilities": [{"id": "screen_recording", "status": "not_granted"}],
            "request_metadata": {"tool": "computer_use", "args": {"action": "list_windows", "app": "Microsoft Outlook"}},
        }, policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0,
    )
    monkeypatch.setattr(execution_module, "default_store", lambda: store)
    monkeypatch.setattr(
        "openprogram.interfaces.server.routes.execution.lifecycle._actor_and_session",
        lambda request: (owner_authority("owner/install/0123456789abcdef"), None),
    )
    monkeypatch.setattr(
        "openprogram.interfaces.server.routes.execution.lifecycle._authorize_read",
        lambda *args, **kwargs: True,
    )
    app = FastAPI()
    app.state.owner_auth = type("OwnerAuth", (), {
        "authority": owner_authority("owner/install/0123456789abcdef"),
    })()
    system_routes.register(app)
    with TestClient(app) as client:
        response = client.get(
            "/api/system/access/waits",
            params={"session_id": "session-system-route"},
        )
        assert response.status_code == 200
        assert response.json()["waits"] == [{
            "wait_id": "wait-system-route", "kind": "system_access",
            "session_id": "session-system-route", "execution_id": "exec-system-route",
            "wait_generation": 0, "expected_version": store.get_execution(execution.execution_id).status_version,
            "required_capabilities": ["screen_recording"],
            "capabilities": [{"id": "screen_recording", "status": "not_granted"}],
            "expires_at": 0.0, "reason_code": "system_access_required",
            "target_app": "Microsoft Outlook",
        }]


def _local(app):
    return TestClient(app, base_url='http://127.0.0.1:18100',
                      headers={'origin': 'http://127.0.0.1:18100'},
                      client=('127.0.0.1', 4000))


def test_guide_endpoint_starts_missing_capabilities_in_order(monkeypatch):
    from openprogram.host.system_access import guide
    app = FastAPI()
    system_routes.register(app)
    monkeypatch.setattr(self_updates, 'require_owner', lambda request: None)
    calls = []
    monkeypatch.setattr(guide, 'start', lambda caps: calls.append(list(caps)) or ['accessibility'])
    with _local(app) as client:
        response = client.post('/api/system/access/guide',
                               json={'capabilities': ['screen_recording', 'accessibility']})
    assert response.status_code == 200
    assert response.json() == {'ok': True, 'started': ['accessibility']}
    assert response.headers['cache-control'] == 'no-store'
    assert calls == [['screen_recording', 'accessibility']]


def test_guide_endpoint_is_owner_and_loopback_only(monkeypatch):
    from openprogram.host.system_access import guide
    app = FastAPI()
    system_routes.register(app)
    calls = []
    monkeypatch.setattr(guide, 'start', lambda caps: calls.append(caps) or [])
    body = {'capabilities': ['screen_recording']}
    monkeypatch.setattr(self_updates, 'require_owner', lambda request: None)
    with TestClient(app, client=('203.0.113.4', 4000)) as client:
        assert client.post('/api/system/access/guide', json=body).status_code == 403
    with TestClient(app, base_url='http://127.0.0.1:18100', client=('127.0.0.1', 4000)) as client:
        assert client.post('/api/system/access/guide', json=body,
                           headers={'origin': 'http://127.0.0.1:18100',
                                    'x-forwarded-for': '203.0.113.4'}).status_code == 403

    def deny(request):
        raise ProjectionAccessError('denied')
    monkeypatch.setattr(self_updates, 'require_owner', deny)
    with _local(app) as client:
        assert client.post('/api/system/access/guide', json=body).status_code == 403
    assert calls == []


@pytest.mark.parametrize('body', [None, {}, {'capabilities': []},
                                  {'capabilities': 'screen_recording'}, {'capabilities': [1]}])
def test_guide_endpoint_rejects_a_malformed_body(monkeypatch, body):
    app = FastAPI()
    system_routes.register(app)
    monkeypatch.setattr(self_updates, 'require_owner', lambda request: None)
    with _local(app) as client:
        response = (client.post('/api/system/access/guide') if body is None
                    else client.post('/api/system/access/guide', json=body))
    assert response.status_code == 400


def test_guide_endpoint_refuses_unknown_ids_and_starts_nothing_off_macos(monkeypatch):
    from openprogram.host.system_access import guide
    app = FastAPI()
    system_routes.register(app)
    monkeypatch.setattr(self_updates, 'require_owner', lambda request: None)
    monkeypatch.setattr(guide.platform, 'system', lambda: 'Linux')
    with _local(app) as client:
        assert client.post('/api/system/access/guide',
                           json={'capabilities': ['nonsense']}).status_code == 400
        assert client.post('/api/system/access/guide',
                           json={'capabilities': ['screen_recording']}).json() == {
                               'ok': True, 'started': []}


def test_process_status_endpoint_returns_token_restart_state(monkeypatch):
    from openprogram.host import system_access

    app = FastAPI()
    system_routes.register(app)
    monkeypatch.setattr(system_access, 'needs_permission_restart', lambda: True)
    monkeypatch.setattr(system_access, '_in_process_screen_recording_granted', lambda: False)
    with _local(app) as client:
        response = client.get('/api/system/access/process-status')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == {
        'needs_permission_restart': True,
        'screen_recording_in_process': False,
    }

