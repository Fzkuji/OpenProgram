"""The Activity endpoint exposes a dispatched tool until it returns."""

def test_activity_shows_waiting_shell_and_removes_it_on_completion(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.runtime.execution import ExecutionStore, CapabilitySet, AttemptStore
    from openprogram.runtime.execution.recovery.effects import EffectStore, EffectStatus, EffectClassification
    from openprogram.interfaces.server.routes.execution import processes

    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path)
    store = ExecutionStore(tmp_path / 'executions.db')
    revision = store.create_revision(manifest={'entrypoint': 'workflow'})
    store.admit_execution(
        execution_id='run', run_id='run', session_id='session', revision_id=revision.revision_id,
        input_ref='input', input_hash='hash', entrypoint='workflow', trusted_actor={'subject': 'owner'},
        config_snapshot_ref='config', user_message_id='user', assistant_message_id='assistant', capabilities=CapabilitySet())
    attempts = AttemptStore(store)
    lease, reserved = attempts.lease('run', expected_version=1, owner_id='owner')
    attempt, _running = attempts.activate(lease.attempt_id, generation=1, expected_execution_version=reserved.status_version)
    effects = EffectStore(store)
    effects.register(effect_id='shell', execution_id='run', attempt_id=attempt.attempt_id,
        action_id='shell', classification=EffectClassification.UNKNOWN, idempotency_key=None,
        metadata={'kind':'tool.before', 'payload':{'tool_call_id':'tool-one','tool_name':'bash','arguments':{'command':'sleep 30'}}})
    monkeypatch.setattr(processes, '_authorize', lambda *args, **kwargs: None)
    monkeypatch.setattr('openprogram.runtime.execution.default_store', lambda: store)
    app = FastAPI(); processes.register(app)
    with TestClient(app) as client:
        assert client.get('/api/session/session/processes').json()['calls'] == []
        effects.mark_dispatched('shell', expected_status=EffectStatus.PLANNED)
        result = client.get('/api/session/session/processes')
        assert result.status_code == 200
        call, = result.json()['calls']
        assert (call['name'],call['command'],call['status']) == ('bash','sleep 30','running')
        effects.resolve('shell', expected_status=EffectStatus.DISPATCHED, outcome=EffectStatus.COMMITTED,
            receipt={'result':'done'}, attempt_id=attempt.attempt_id,generation=1)
        assert client.get('/api/session/session/processes').json()['calls'] == []


def test_programs_going_now_say_which_sub_agents_they_run_under(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.host.processes.store import ProcessStore
    from openprogram.interfaces.server.routes.execution import processes
    from openprogram.runtime.execution import CapabilitySet, ExecutionStore

    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path)
    store = ExecutionStore(tmp_path / 'executions.db')
    revision = store.create_revision(manifest={'entrypoint': 'agent'})

    def admit(execution_id, session_id='session', parent=None):
        store.admit_execution(
            execution_id=execution_id, run_id='run', session_id=session_id, revision_id=revision.revision_id,
            input_ref='input', input_hash='hash', entrypoint='agent', trusted_actor={'subject': 'owner'},
            config_snapshot_ref='config', parent_execution_id=parent, capabilities=CapabilitySet())

    admit('run')
    admit('j_helper', parent='run')
    admit('inside', parent='j_helper')
    records = ProcessStore()

    def start(execution_id, session_id='session', status='running', background=True):
        record = records.create(session_id=session_id, execution_id=execution_id, tool_call_id=None,
                                command='sleep 30', cwd='/', backend_id='local')
        records.update(record['id'], status=status, background=background)
        return record['id']

    by_main, by_helper, orphan = start('run'), start('inside'), start('gone')
    start('run', status='exited')
    start('run', background=False)
    start('theirs', session_id='another')
    start('run', session_id='another')
    monkeypatch.setattr(processes, '_authorize', lambda *args, **kwargs: None)
    monkeypatch.setattr('openprogram.runtime.execution.default_store', lambda: store)
    app = FastAPI(); processes.register(app)
    with TestClient(app) as client:
        result = client.get('/api/session/session/processes')
    assert result.status_code == 200
    assert {item['id']: item['sub_agents'] for item in result.json()['items']} == {
        by_main: [], by_helper: ['j_helper'], orphan: []}
