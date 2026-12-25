"""A load that reports a running turn names it, and closes it if it ends mid-load."""
import asyncio
import json

from openprogram.state.store import SessionStore
from openprogram.interfaces.server.websocket_actions import session as ws_session
from openprogram.runtime.execution.branch_holder import take
from tests.component.execution import test_branch_holder as _holder
from tests.component.execution.test_branch_holder import _admit, _run
from tests.support.claims import give_back, placed

chat = _holder.chat


def test_turn_ending_during_load_is_cleared_by_name(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server
    sid = 'run-identity-chat'
    store = SessionStore(tmp_path / 'sessions')
    store.create_session(sid, 'main')
    store.append_message(sid, {'id': 'm1', 'role': 'user', 'content': 'hi', 'predecessor': None})
    store.update_session(sid, head_id='m1')
    monkeypatch.setattr('openprogram.runtime.context.session_database.default_db', lambda: store)
    monkeypatch.setattr(server, '_get_provider_info', lambda _sid=None: {})
    monkeypatch.setattr(server, 'refresh_context_stats', lambda _sid: None)

    class WS:
        def __init__(self):
            self.frames = []

        async def send_text(self, text):
            self.frames.append(json.loads(text))
            if self.frames[-1]['type'] == 'session_loaded':
                # The turn finishes while the load is still in flight.
                give_back(sid)

    ws = WS()
    with server._sessions_lock:
        server._sessions[sid] = {'id': sid}
    op_id = placed(sid, 'm1', 'exec-1').op_id
    try:
        asyncio.run(ws_session.handle_load_session(ws, {'session_id': sid}))
        loaded = next(f['data'] for f in ws.frames if f['type'] == 'session_loaded')
        assert loaded['run_active'] is True
        assert loaded['run_task'] == {
            'msg_id': 'm1', 'execution_id': 'exec-1', 'op_kind': 'reply', 'op_id': op_id}
        clears = [f['data'] for f in ws.frames if f['type'] == 'running_task_clear']
        # The clear read the run state after the load did, so its run_seq
        # orders it after the load's "running" on the client.
        assert [c.pop('run_seq') > loaded['run_seq'] for c in clears] == [True]
        assert clears == [{'session_id': sid, 'msg_id': 'm1', 'execution_id': 'exec-1', 'op_id': op_id}]
        assert not any(f['type'] == 'running_task' for f in ws.frames)
    finally:
        with server._sessions_lock:
            server._sessions.pop(sid, None)
        give_back(sid)


def test_running_task_frames_carry_increasing_run_seq(monkeypatch):
    from openprogram.interfaces.server import server
    sid = 'run-seq-chat'
    sent = []
    monkeypatch.setattr(server, '_broadcast', lambda text: sent.append(json.loads(text)))
    try:
        placed(sid, 'm1', 'exec-1').tell()
    finally:
        give_back(sid)
    assert [f['type'] for f in sent] == ['running_task', 'running_task_clear']
    assert sent[0]['data']['run_seq'] < sent[1]['data']['run_seq'] < 2 ** 53


def test_run_identity_carries_the_turn_version_and_its_operation(chat):
    """A client that reconnects mid-turn learns the version a cancel needs,
    and that the turn is a retry with the id of its claim."""
    from openprogram.interfaces.server import server

    claim = take(chat.sid, owner='m1', kind='retry')
    # Work without an execution yet names only the message and itself.
    assert server._run_identity(chat.sid) == {
        'msg_id': 'm1', 'execution_id': '', 'op_kind': 'retry', 'op_id': claim.op_id, 'status_version': 1}
    execution = _admit(chat, user_msg_id='m1')
    claim.bind(execution.execution_id)
    execution = _run(chat, execution)
    assert server._run_identity(chat.sid) == {
        'msg_id': 'm1', 'execution_id': execution.execution_id, 'op_kind': 'retry', 'op_id': claim.op_id,
        'status_version': execution.status_version}
    claim.release()
    # The turn's own row says it without the claim, as after a reload of the Worker.
    assert server._run_identity(chat.sid) == {
        'msg_id': 'm1', 'execution_id': execution.execution_id, 'op_kind': 'reply',
        'status_version': execution.status_version}


def test_the_running_turn_and_open_questions_are_sent_before_context_is_counted(monkeypatch):
    """Counting a long conversation's context once held the Stop button's
    running-turn frame behind it."""
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import load
    order = []

    async def running(ws, _s, session_id, run_task):
        order.append('running_task')

    async def waits(ws, _s, session_id):
        order.append('open waits')

    monkeypatch.setattr(load, '_send_running_task_state', running)
    monkeypatch.setattr(load, '_replay_open_waits', waits)
    monkeypatch.setattr(server, 'refresh_context_stats', lambda _sid: order.append('context'))
    asyncio.run(load._after_session_loaded(object(), server, 'ctx-order', None, True))
    assert order == ['running_task', 'open waits', 'context']
