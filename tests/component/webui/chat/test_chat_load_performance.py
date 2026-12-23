"""A first read of a long chat sends its newest turns without drawing a hidden DAG."""
import asyncio
import json
import os
from pathlib import Path
import time

from openprogram.state.store import SessionStore
from openprogram.interfaces.server.websocket_actions import session as ws_session


def test_cold_bounded_load_profile(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server
    count = int(os.environ.get('PROFILE_CHAT_COUNT', '100'))
    root = tmp_path / 'sessions'
    store = SessionStore(root)
    store.create_session('perf-chat', 'main')
    for i in range(count):
        store.append_message('perf-chat', {'id':f'm{i}', 'role':'user' if i%2==0 else 'assistant',
            'content':f'Message {i}: '+'ordinary text '*20, 'predecessor':f'm{i-1}' if i else None})
    store.update_session('perf-chat', head_id=f'm{count-1}')
    store = SessionStore(root)
    monkeypatch.setattr('openprogram.runtime.context.session_database.default_db', lambda:store)
    monkeypatch.setattr(server, '_get_provider_info', lambda _sid=None:{})
    monkeypatch.setattr(server, '_is_run_active', lambda _sid:False)
    monkeypatch.setattr(server, 'refresh_context_stats', lambda _sid:None)
    timings={}
    from openprogram.state.store.session.graph import builder as graph_builder
    graph_calls=[]
    graph_original=graph_builder.build_session_graph
    def graph_probe(*args,**kwargs):
        graph_calls.append(kwargs)
        start=time.perf_counter()
        result=graph_original(*args,**kwargs)
        timings['build_session_graph']=time.perf_counter()-start
        return result
    monkeypatch.setattr(graph_builder,'build_session_graph',graph_probe)
    original=ws_session.load._session_io
    async def timed(func,*args,**kwargs):
        start=time.perf_counter()
        result=await original(func,*args,**kwargs)
        key=getattr(func,'__name__',str(func))
        timings[key]=timings.get(key,0)+time.perf_counter()-start
        return result
    monkeypatch.setattr(ws_session.load,'_session_io',timed)
    class WS:
        _history_protocol=3
        def __init__(self):self.loaded=None;self.first=None
        async def send_text(self,text):
            frame=json.loads(text)
            if frame['type']=='session_loaded':self.loaded=frame['data'];self.first=time.perf_counter()
    ws=WS()
    with server._sessions_lock:server._sessions['perf-chat']={'id':'perf-chat'}
    start=time.perf_counter()
    try:
        asyncio.run(ws_session.handle_load_session(ws,{'session_id':'perf-chat'}))
        rows=[row for turn in ws.loaded['turns'] for row in turn['rows']]
        assert rows[-1]['id']==f'm{count-1}'
        assert len(rows)<=50
        assert ws.loaded['graph']==[]
        if not os.environ.get('PROFILE_CHAT_ONLY'):
            assert graph_calls==[], "ordinary bounded Chat must not build an unused graph"
        record={'messages':count,'first_payload_seconds':ws.first-start,'phases_seconds':timings}
        print(json.dumps(record))
        if path:=os.environ.get('PROFILE_CHAT_OUTPUT'):
            Path(path).write_text(json.dumps(record,indent=2))
    finally:
        from openprogram.interfaces.server.transcript import publisher
        publisher.release(ws)
        with server._sessions_lock:server._sessions.pop('perf-chat',None)


def test_protocol3_first_screen_precedes_deferred_branch_mirror_and_emits_stage_trace(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server

    store = SessionStore(tmp_path / 'sessions')
    store.create_session('fast-first', 'main')
    for i in range(40):
        store.append_message('fast-first', {
            'id': f'm{i}', 'role': 'user' if i % 2 == 0 else 'assistant',
            'content': f'msg {i}', 'predecessor': f'm{i-1}' if i else None,
        })
    store.update_session('fast-first', head_id='m39')
    monkeypatch.setattr('openprogram.runtime.context.session_database.default_db', lambda: store)
    monkeypatch.setattr(server, '_get_provider_info', lambda _sid=None: {})
    monkeypatch.setattr(server, '_is_run_active', lambda _sid: False)
    monkeypatch.setattr(server, 'refresh_context_stats', lambda _sid: None)

    events: list[str] = []
    real_mirror = ws_session.load._mirror_branch

    async def spy_mirror(*args, **kwargs):
        events.append('_mirror_branch')
        return await real_mirror(*args, **kwargs)

    monkeypatch.setattr(ws_session.load, '_mirror_branch', spy_mirror)

    traces: list[dict] = []
    monkeypatch.setattr(ws_session.load, '_on_load_trace', traces.append)

    class WS:
        _history_protocol = 3

        def __init__(self):
            self.loaded = None

        async def send_text(self, text):
            frame = json.loads(text)
            if frame['type'] == 'session_loaded':
                events.append('session_loaded')
                self.loaded = frame['data']

    ws = WS()
    try:
        asyncio.run(ws_session.handle_load_session(ws, {'session_id': 'fast-first', 'request_id': 'req-42'}))
        assert ws.loaded is not None
        # First-screen payload must be sent before deferred _mirror_branch runs.
        assert events == ['session_loaded', '_mirror_branch']
        assert len(traces) == 1
        trace = traces[0]
        assert trace['request_id'] == 'req-42'
        assert trace['protocol'] == 3
        assert trace['cold'] is True
        assert 0 <= trace['snapshot_sent_ms'] <= trace['ms']
        assert 'stages' in trace
        for stage in ('hydrate_ms', 'selection_ms', 'view_ms', 'read_ms', 'payload_ms', 'encode_ms', 'send_ms'):
            assert stage in trace['stages']
        assert trace['bytes'] > 0 and trace['rows'] > 0
        # Deferred mirror populated conv["messages"] after first screen without blocking it.
        with server._sessions_lock:
            conv = server._sessions.get('fast-first')
            assert conv is not None and conv.get('head_id') == 'm39'
            assert len(conv.get('messages') or []) == 40
    finally:
        from openprogram.interfaces.server.transcript import publisher
        publisher.release(ws)
        with server._sessions_lock:
            server._sessions.pop('fast-first', None)



def test_cancelled_mirror_owner_releases_task_after_shared_read(monkeypatch):
    import threading
    from types import SimpleNamespace
    load = ws_session.load

    async def scenario():
        started, finish = asyncio.Event(), asyncio.Event()
        conv = {"head_id": "h"}
        server = SimpleNamespace(_sessions_lock=threading.Lock(), _sessions={"s": conv})
        db = SimpleNamespace(get_branch_outline=object())
        reads = []

        async def read(*args):
            reads.append(args)
            started.set()
            await finish.wait()
            return ["message"]

        monkeypatch.setattr(load, "_session_io", read)
        args = (server, db, conv, "s", "h", "h")
        owner = asyncio.create_task(load._mirror_branch(*args))
        await asyncio.wait_for(started.wait(), 2)
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
        other = asyncio.create_task(load._mirror_branch(*args))
        await asyncio.sleep(0)
        finish.set()
        await other
        assert conv["messages"] == ["message"] and len(reads) == 1
        assert (id(asyncio.get_running_loop()), "s", "h") not in load._mirror_inflight

    asyncio.run(scenario())


def test_unsent_load_has_no_snapshot_time():
    trace = ws_session.load._LoadTrace(request_id="r", protocol=3, page=False)
    trace.cancelled = True
    assert trace.to_record()["snapshot_sent_ms"] is None


def test_cancelled_refresh_drops_entry_when_work_finishes(monkeypatch):
    from types import SimpleNamespace
    load = ws_session.load

    async def scenario():
        started, finish = asyncio.Event(), asyncio.Event()

        async def refresh(*args):
            started.set()
            await finish.wait()

        monkeypatch.setattr(load, "run_beside_conversation", refresh)
        server = SimpleNamespace(refresh_context_stats=object())
        caller = asyncio.create_task(load._coalesced_context_refresh(server, "s", "h"))
        await asyncio.wait_for(started.wait(), 2)
        key = (id(asyncio.get_running_loop()), "s", "h")
        work = load._context_inflight[key]
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        finish.set()
        await work
        assert key not in load._context_inflight

    asyncio.run(scenario())
