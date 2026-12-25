from pathlib import Path
import subprocess
from urllib.parse import parse_qs, urlsplit
import pytest

from tests.support.transcript.history_wire import drawn_rows

ROOT = Path(__file__).resolve().parents[4]
WEB = ROOT / 'apps/web'
pytestmark = pytest.mark.browser


def test_steering_boundary_and_history(tmp_path):
    from playwright.sync_api import sync_playwright, expect
    entry = r'''
import React from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {MessageRow} from './components/chat/messages/list/rows/message-rows';
import {useSessionStore,selectRow} from './lib/session-store';
import {withCallStates} from './lib/chat/transcript/model/turn-rows';
import {publishedTurn} from './tests/_support/published-turn.mjs';
window.fetch=async()=>new Response('{}',{headers:{'content-type':'application/json'}});
const sid='steer-test',uid='turn',rid='turn_reply';
useSessionStore.setState({currentSessionId:sid,activeChatKey:sid});
const turn=publishedTurn(sid,{id:uid,role:'user',rowKind:'user',content:'go',status:'done'});
turn.startReply();
window.turn=turn;
window.delta=text=>turn.event({type:'text',text});
window.steer=(id,text,timestamp)=>turn.event({type:'steer',id,text,timestamp});
// The opening user row is not part of what this test reads.
function App(){const ids=useSessionStore(s=>s.messageOrder[sid]);return <>{ids?.filter(id=>id!==uid).map(id=><MessageRow key={id} id={id} sessionIdOverride={sid}/>)}</>}
createRoot(document.getElementById('root')).render(<QueryClientProvider client={new QueryClient()}><App/></QueryClientProvider>);
window.reply=()=>{const reply=selectRow(sid,rid)(useSessionStore.getState());return {content:reply.content,blocks:reply.blocks};};
// A read: the rows the server sends for what was stored.
window.applyDrawn=rows=>useSessionStore.getState().applyRead(sid,rows.map(withCallStates));
'''
    bundle=tmp_path/'steer.js'
    subprocess.run(['node','-e',"require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'css'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",str(WEB),str(bundle),entry],cwd=ROOT,check=True,capture_output=True)
    with sync_playwright() as runtime:
        browser=runtime.chromium.launch()
        try:
            page=browser.new_page(viewport={'width':760,'height':700})
            errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            page.route('http://steer.test/**',lambda r:r.fulfill(body='<!doctype html><div id="root"></div>',content_type='text/html; charset=utf-8'))
            page.goto('http://steer.test/')
            if bundle.with_suffix('.css').exists():page.add_style_tag(path=str(bundle.with_suffix('.css')))
            for sheet in ['design/controls.css','design/motion.css','design/type.css','base/document.css','base/focus.css','base/list-row.css','base/layout.css','base/scrollbar.css','base/sidebar.css','base/desktop-chrome.css','base/motion.css','base/canvas-drag.css','chat/messages/bubbles.css','chat/messages/stream-blocks.css','chat/messages/message-actions.css']:
                page.add_style_tag(path=str(WEB/'app/styles'/sheet))
            page.add_script_tag(path=str(bundle))
            # Text streams by offset; each steer is published as its own row and a block of the reply.
            page.evaluate("delta('BEFORE INPUT'); steer('steer-1','FIRST INPUT',123)")
            page.evaluate("delta('AFTER FIRST')")
            expect(page.locator('#root')).to_contain_text('AFTER FIRST')
            page.evaluate("steer('steer-2','SECOND INPUT',124)")
            page.evaluate("delta('AFTER SECOND'); turn.publishReply()")
            expect(page.locator('#root')).to_contain_text('AFTER SECOND')
            def spoken():
                # What was said, without the time and buttons a bubble holds beside it.
                return [s.strip() for s in page.locator('.chat-text, .message.user .user-md').all_text_contents()]
            def order():
                assert spoken()==['BEFORE INPUT','FIRST INPUT','AFTER FIRST','SECOND INPUT','AFTER SECOND']
                expect(page.locator('[data-msg-id="steer-1"]')).to_have_count(1)
                expect(page.locator('[data-msg-id="steer-2"]')).to_have_count(1)
            order()
            # A row published again neither duplicates nor moves an input.
            page.evaluate("turn.putRow({id:'steer-1',role:'user',rowKind:'user',content:'FIRST INPUT',status:'done',steering:true,steeringReplyId:'turn_reply',timestamp:123},'turn')")
            order()
            page.evaluate("turn.frame({type:'cancelled'}); turn.publishReply({status:'cancelled'})")
            order()
            reply=page.evaluate('reply()')
            page.evaluate('rows=>applyDrawn(rows)',drawn_rows([
                {'id':'turn_reply','role':'assistant','content':reply['content'],'blocks':reply['blocks'],'status':'completed','predecessor':'steer-2'},
                {'id':'steer-1','role':'user','content':'FIRST INPUT','steering':True,'predecessor':'turn','origin':'person'},
                {'id':'steer-2','role':'user','content':'SECOND INPUT','steering':True,'predecessor':'steer-1','origin':'person'},
            ]));order()
            # Each message shows its own action row, below its bubble: hovering the
            # reply around it or another message in that reply shows none of it.
            shown="""async()=>{await Promise.all(document.getAnimations().map(a=>a.finished.catch(()=>{})));
                return [...document.querySelectorAll('.message.user')].filter(m=>getComputedStyle(m.querySelector('.user-msg-actions')).opacity==='1').map(m=>m.dataset.msgId)}"""
            page.get_by_text('AFTER FIRST').hover()
            assert page.evaluate(shown)==[]
            for steer in ('steer-1','steer-2'):
                page.locator(f'[data-msg-id="{steer}"] .message-content').hover()
                page.wait_for_function("id=>getComputedStyle(document.querySelector(`[data-msg-id=\"${id}\"] .user-msg-actions`)).opacity==='1'",arg=steer)
                assert page.evaluate(shown)==[steer]
                bubble=page.locator(f'[data-msg-id="{steer}"] .message-content').bounding_box()
                row=page.locator(f'[data-msg-id="{steer}"] .user-msg-actions').bounding_box()
                assert row['y']>=bubble['y']+bubble['height'],(bubble,row)
                below=page.get_by_text('AFTER FIRST' if steer=='steer-1' else 'AFTER SECOND').bounding_box()
                assert row['y']+row['height']<=below['y']+1,(row,below)
            page.mouse.move(0,0)
            page.set_viewport_size({'width':390,'height':700})
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.screenshot(path=str(tmp_path/'steer.png'))
            page.evaluate('rows=>applyDrawn(rows)',drawn_rows([
                {'id':'oldreply','role':'assistant','content':'OLD ANSWER','predecessor':'oldsteer'},
                {'id':'oldsteer','role':'user','content':'OLD INPUT','steering':True,'predecessor':'olduser','origin':'person'},
            ]))
            expect(page.locator('#root')).to_contain_text('OLD ANSWER')
            assert spoken()==['OLD INPUT','OLD ANSWER']
            assert not errors,errors
        finally:browser.close()


@pytest.mark.parametrize("delivery", ["accepted", "lost_ack", "unknown", "stopped"])
def test_pending_steer_survives_reload_without_an_ordinary_send(tmp_path, delivery):
    from playwright.sync_api import sync_playwright, expect
    entry = r'''
import React from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {QueuedMessages} from './components/chat/messages/editing/queued-messages';
import {PendingSteers} from './components/chat/messages/bubbles/pending-steers';
import {useSendQueue,registerChatSender,reconcileAfterSessionLoad,holdSteeringForStop} from './lib/chat/send/send-queue';
import {steerQueuedMessage} from './lib/chat/send/steer-message';
import {useSessionStore} from './lib/session-store';
import { setSocket } from './lib/net/ws/socket';
const sid='reload-steer', branch='original-branch';
const task={session_id:sid,branch_id:branch,msg_id:'u',reply_id:'u_reply',execution_id:'exact-execution',status_version:7};
const active=!sessionStorage.stopped;
window.ordinary=JSON.parse(sessionStorage.ordinary??'[]');
registerChatSender(args=>{
 window.ordinary.push(args);
 sessionStorage.ordinary=JSON.stringify(window.ordinary);
 return true;
});
useSessionStore.setState({currentSessionId:sid,activeChatKey:sid,
 composerSettingsBySession:{[sid]:{active_branch_id:branch}},runningTasks:active?{[sid]:task}:{}});
// Orphan adoption asks for a run state. Reply to that request, including
// the idle state after Stop, without polling the queue or resubmitting.
setSocket({readyState:WebSocket.OPEN,send(raw){
 const frame=JSON.parse(raw);
 if(frame.action==='get_run_state'&&frame.session_id===sid) reconcileAfterSessionLoad(sid,active,active?task:null);
}});
window.rows=()=>useSendQueue.getState().queues[sid]??[];
window.submit=async()=>{
 const id=useSendQueue.getState().enqueue(sid,{text:'retain my instruction',thinking:'medium',webSearchEnabled:false,background:false});
 await steerQueuedMessage(sid,id);
};
window.notifyExecution=()=>window.dispatchEvent(new CustomEvent('op:execution-update',{
 detail:{execution:{session_id:sid,execution_id:task.execution_id,status:'running',status_version:8}},
}));
window.hold=()=>{holdSteeringForStop(sid);sessionStorage.stopped="1";};
// A steer on its way into the turn shows at the end of the running reply; the
// queue card keeps the ones that failed.
createRoot(document.getElementById('root')).render(<QueryClientProvider client={new QueryClient()}><PendingSteers sessionId={sid} replyId="u_reply"/><QueuedMessages sessionId={sid}/></QueryClientProvider>);
'''
    bundle = tmp_path / 'reload.js'
    subprocess.run(['node', '-e', "require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'css'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});", str(WEB), str(bundle), entry], cwd=ROOT, check=True, capture_output=True)
    commands = []
    receipts = []
    status = 'accepted'

    def is_receipt(response):
        return urlsplit(response.url).path.startswith('/api/execution/command/')

    def route(request):
        req = request.request
        url = req.url
        path = urlsplit(url).path
        if path == '/api/execution/steer':
            assert req.method == 'POST'
            assert req.headers['x-openprogram-session-id'] == 'reload-steer'
            command = req.post_data_json
            commands.append(command)
            if delivery == 'lost_ack' and len(commands) == 1:
                request.abort()
            else:
                request.fulfill(json={'command': {'command_id': command['command_id'], 'status': 'accepted'}})
        elif path.startswith('/api/execution/command/'):
            receipts.append((req.method, path, parse_qs(urlsplit(url).query), req.post_data))
            original = commands[0]
            if delivery == 'unknown' and status == 'accepted':
                request.fulfill(status=404, json={'error': 'not_found', 'command_id': original['command_id']})
                return
            request.fulfill(headers={'Cache-Control': 'no-store'}, json={'command': {
                'command_id': original['command_id'], 'execution_id': original['execution_id'],
                'expected_version': original['expected_version'], 'kind': original['action'],
                'status': status, 'rejection_code': 'superseded_by_cancel' if status == 'rejected' else None,
            }})
        elif path == '/api/execution/exact-execution':
            request.fulfill(json={'snapshot': {
                'session_id': 'reload-steer', 'execution_id': 'exact-execution', 'status_version': 7,
                'status': 'running', 'capabilities': {'steer': True},
                'foreground_task': {'branch_id': 'original-branch'},
            }})
        elif url.endswith('/reload.js'):
            request.fulfill(body=bundle.read_text(), content_type='text/javascript; charset=utf-8')
        elif url.endswith('/reload.css'):
            request.fulfill(body=bundle.with_suffix('.css').read_text(), content_type='text/css')
        else:
            request.fulfill(body='<div id="root"></div><link rel="stylesheet" href="/reload.css"><script src="/reload.js"></script>', content_type='text/html; charset=utf-8')

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        try:
            page = browser.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.route('http://localhost/**', route)
            page.goto('http://localhost/')
            page.evaluate('submit()')
            expect(page.locator('[data-queued-message], [data-pending-steer]')).to_have_count(1)
            assert len(commands) == 1
            original = commands[0]
            identity = {
                'type': 'execution.command', 'action': 'execution.steer', 'command_id': original['command_id'],
                'execution_id': 'exact-execution', 'expected_version': 7,
            }
            assert original == {**identity, 'payload': {'message': 'retain my instruction'}}
            if delivery == 'stopped':
                page.evaluate('hold()')
            with page.expect_response(is_receipt) as restored:
                page.reload()
            assert restored.value.status == (404 if delivery == 'unknown' else 200)
            expect(page.locator('[data-queued-message], [data-pending-steer]')).to_contain_text('retain my instruction')
            page.wait_for_function('rows()[0]?.steerCommand && !rows()[0].injecting')
            assert page.evaluate('rows()[0].steerCommand') == identity
            assert page.evaluate('rows()[0].branchId') == 'original-branch'
            assert page.evaluate('rows()[0].steerError ?? null') == {
                'stopped': 'cancelled', 'unknown': 'unconfirmed',
            }.get(delivery)
            assert page.evaluate('ordinary.length') == 0
            # A live execution update triggers confirmation. Unknown and
            # stopped commands use the client's own backoff without a click.
            with page.expect_response(is_receipt) as terminal:
                status = 'rejected' if delivery == 'stopped' else 'applied'
                if delivery in ('accepted', 'lost_ack'):
                    page.evaluate('notifyExecution()')
            assert terminal.value.status == 200
            page.wait_for_function('!rows()[0]?.steerCommand')
            if delivery == 'stopped':
                expect(page.locator('[data-queued-message], [data-pending-steer]')).to_contain_text('Not sent')
                page.reload()
                expect(page.locator('[data-queued-message], [data-pending-steer]')).to_contain_text('Not sent')
                assert page.evaluate('rows()[0].steerError') == 'cancelled'
                assert page.evaluate('rows().map(row => [row.text, row.branchId, row.steerCommand ?? null])') == [
                    ['retain my instruction', 'original-branch', None],
                ]
            else:
                expect(page.locator('[data-queued-message], [data-pending-steer]')).to_have_count(0)
                assert not page.evaluate("Object.values(localStorage).some(v => v.includes('retain my instruction'))")
                page.reload()
                assert page.evaluate('rows().length') == 0
            # Confirmation reads only the original receipt. Replaying the
            # original body, even under the same command ID, is a failure.
            assert len(receipts) >= 2
            expected = ('GET', '/api/execution/command/' + original['command_id'],
                        {'conversation_session_id': ['reload-steer'], 'receipt_only': ['1']}, None)
            assert all(receipt == expected for receipt in receipts)
            assert commands == [original]
            assert page.evaluate('ordinary.length') == 0
            assert not errors, errors
        finally:
            browser.close()
