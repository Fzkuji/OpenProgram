"""History interaction contracts through production hooks, loader and split pane."""
from pathlib import Path
import subprocess
import pytest

from tests.support.transcript.history_wire import history_wire_script

ROOT = Path(__file__).resolve().parents[4]
pytestmark = pytest.mark.browser


def test_history_jump_failure_cancellation_and_restore(tmp_path):
    from playwright.sync_api import sync_playwright, expect
    from openprogram.interfaces.server.ws_errors import operation_error_frame
    entry = history_wire_script() + r'''
import React from 'react';import {createRoot} from 'react-dom/client';
import {useChatAreaStick} from './components/chat/messages/list/use-chat-area-stick';
import {useHistoryWindow} from './components/chat/messages/list/use-history-window';
import {useSessionStore,selectRow} from './lib/session-store';
import {useSessionHistory,registerSessionHistory} from './lib/chat/history/session-history';
import {loadSessionHistoryWindow,seedHistoryWindow} from './lib/runtime-bridge/session/session-history-loader';
import {runtimeState,setSocket} from './lib/runtime-bridge/state';
import {PeerSessionPane} from './components/chat/pane/peer-session-pane';
import {applyChatWsMessage} from './lib/net/ws/chat-stream';
import {loadSessionData,renderSessionMessages} from './lib/runtime-bridge/session/conversations';
import {requestSessionLoad,acceptSessionLoad,failSessionLoad} from './lib/runtime-bridge/session/session-load';
import {TranscriptReadStatus} from './components/chat/messages/list/transcript-read-status';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
const queryClient=new QueryClient({defaultOptions:{queries:{retry:false}}});
function result(id,start=200){let end=start+50;return {messages:Array.from({length:50},(_,i)=>({id:`${id}-${start+i}`,role:'user',rowKind:'user',content:`Message ${start+i}`,status:'completed'})),history:{snapshot:id,head_id:`${id}-499`,before:`${id}-${start}`,after:end<500?`${id}-${end-1}`:null,start,end,total:500}};}
class Socket extends EventTarget {
  static OPEN=1; readyState=1;
  send(wire) {
    const req=JSON.parse(wire);
    if(req.action!=='load_session')return;
    window.requests.push(req);
    // The failed opening also leaves the reader at a prefetch edge. Answer
    // those adjacent reads so they cannot hold the next Jump until timeout.
    if(window.failPrefetch && (req.history_before||req.history_after)){
      queueMicrotask(()=>window.reply(req,true));
    }
  }
}
window.failPrefetch=true;
window.requests=[];window.WebSocket=Socket;const socket=new Socket();setSocket(socket);
window.seed=(id,start)=>{const r=result(id,start);runtimeState.conversations[id]={id,messages:r.messages};seedWire(id,r);useSessionStore.getState().applyRead(id,r.messages);};
window.reply=(req,fail=false)=>{let start=req.history_latest?450:req.history_around?Number(req.history_around.split('-').at(-1))-25:req.history_before?Number(req.history_before.split('-').at(-1))-50:Number(req.history_after.split('-').at(-1))+1;socket.dispatchEvent(new MessageEvent('message',{data:JSON.stringify({type:'session_history_page',data:{id:fail?'wrong':req.session_id,action:'load_session',request_id:req.request_id,...asWire(result(req.session_id,start))}})}));};
window.loadHistory=loadSessionHistoryWindow;
window.emit=frame=>socket.dispatchEvent(new MessageEvent('message',{data:JSON.stringify(frame)}));
window.acceptFresh=(req,id,start)=>acceptSessionLoad(socket,{id,request_id:req.request_id,...asWire(result(id,start))},loadSessionData);
window.pageState=id=>useSessionHistory.getState().pages[id];
runtimeState.currentSessionId='main';useSessionStore.setState({currentSessionId:'main',activeChatKey:'main'});window.seed('main',200);
function Main(){const ids=useSessionStore(s=>s.messageOrder.main??[]);const {detached,jumpToLatest}=useChatAreaStick('main',ids.at(-1)??null,true);useHistoryWindow('main',true);return <><div id="chatArea" tabIndex={0}><div id="chatMessages">{ids.map(id=><div data-msg-id={id} className="row" key={id}>{id}</div>)}</div></div>{detached&&<button onClick={jumpToLatest}>Jump</button>}</>;}
let root=createRoot(document.getElementById('mount'));root.render(<Main/>);
window.unmount=()=>root.unmount();window.mount=()=>{root=createRoot(document.getElementById('mount'));root.render(<Main/>);};
window.remount=()=>{window.unmount();window.mount();};
window.readFixture=()=>{const old={id:'reply',role:'assistant',rowKind:'assistant',content:'Partial',status:'streaming'};runtimeState.conversations.read={id:'read',messages:[old]};useSessionStore.getState().applyRead('read',[old]);root.unmount();root=createRoot(document.getElementById('mount'));root.render(<TranscriptReadStatus sessionId="read"/>);};
window.read=()=>requestSessionLoad({action:'load_session',session_id:'read'});
window.failRead=req=>failSessionLoad(socket,{request_id:req.request_id});
window.acceptRead=req=>{const messages=[{id:'reply',role:'assistant',rowKind:'assistant',content:'Complete answer',status:'done'}];return acceptSessionLoad(socket,{id:'read',request_id:req.request_id,...asWire({messages,history:{head_id:'reply',before:null,after:null,start:0,end:1,total:1}})},loadSessionData);};
window.liveRow=()=>useSessionStore.getState().applyLocalChange('read',{kind:'local_append',row:{id:'new-live',role:'assistant',rowKind:'assistant',content:'Progress after read',status:'streaming'}});
window.readRows=()=>useSessionStore.getState().messageOrder.read;
window.readReply=()=>selectRow('read','reply')(useSessionStore.getState());
window.cachedRead=()=>renderSessionMessages(runtimeState.conversations.read,{preserveStore:true});
window.peers=()=>{root.unmount();window.seed('left',200);window.seed('right',300);root=createRoot(document.getElementById('mount'));root.render(<QueryClientProvider client={queryClient}><div style={{display:'flex',height:500}}><PeerSessionPane tabId="left" sessionId="left" title="Left"/><PeerSessionPane tabId="right" sessionId="right" title="Right"/></div></QueryClientProvider>);};
'''
    bundle = tmp_path / 'interactions.js'
    subprocess.run(['node','-e',"require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",str(ROOT/'apps/web'),str(bundle),entry],cwd=ROOT,check=True,capture_output=True)
    shell=tmp_path/'interactions.html'
    shell.write_text('<!doctype html><style>#chatArea{height:500px;overflow:auto;overflow-anchor:none}.row,.message{height:120px}button{position:relative;z-index:100}.peer-session-composer-host{display:none}</style><div id="mount"></div>')
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page();page.on('pageerror',lambda error: print(f'BROWSER ERROR: {error}'));page.goto(shell.as_uri());page.add_script_tag(path=str(bundle))
            # Opening a window that has newer history asks for the newest page;
            # when that read fails the view stays detached on the window it has.
            page.wait_for_function('window.requests.some(r=>r.history_latest)')
            page.evaluate('window.requests.splice(0).forEach(r=>window.reply(r,true))')
            expect(page.get_by_role('button',name='Jump',exact=True)).to_be_visible()
            # Start a deliberately failed jump.
            page.get_by_role('button',name='Jump',exact=True).click()
            page.wait_for_function('window.requests.some(r=>r.history_latest)')
            page.evaluate('window.requests.splice(0).forEach(r=>window.reply(r,true))')
            page.wait_for_function("!window.pageState('main').loading")
            expect(page.get_by_role('button',name='Jump',exact=True)).to_be_visible()
            # Repeated clicks produce one intent. Keyboard input cancels it before response.
            page.get_by_role('button',name='Jump',exact=True).click(click_count=2)
            page.wait_for_function('window.requests.some(r=>r.history_latest)')
            assert page.evaluate('window.requests.filter(r=>r.history_latest).length') == 1
            page.locator('#chatArea').focus();page.keyboard.press('Home')
            page.evaluate('window.requests.splice(0).forEach(r=>window.reply(r))')
            page.wait_for_function("!window.pageState('main').loading")
            assert page.evaluate("window.pageState('main').start") == 200
            # Mounting again is an opening: no reading position is restored, the
            # newest page is asked for and the view lands at its end.
            page.evaluate("const a=document.getElementById('chatArea');a.scrollTop=1800;a.dispatchEvent(new Event('scroll'));window.requests=[];window.remount()")
            page.wait_for_function('window.requests.some(r=>r.history_latest)')
            assert page.evaluate('window.requests.some(r=>r.history_around)') is False
            page.evaluate('window.requests.splice(0).forEach(r=>window.reply(r))')
            page.wait_for_function("window.pageState('main').end===500")
            page.wait_for_function("(()=>{const a=document.getElementById('chatArea');return a.scrollHeight-a.scrollTop-a.clientHeight<3})()")
            expect(page.get_by_role('button',name='Jump',exact=True)).to_have_count(0)
            # Real split panes each expose a jump and only change their own window.
            page.evaluate('window.peers()')
            panes=page.locator('.peer-session-pane')
            expect(panes).to_have_count(2)
            # Each pane asks for its newest page on opening; Jump is offered once that read failed.
            page.wait_for_function("['left','right'].every(id=>window.requests.some(r=>r.history_latest&&r.session_id===id))")
            page.evaluate('window.requests.splice(0).forEach(r=>window.reply(r,true))')
            expect(panes.nth(0).get_by_role('button',name='Jump to latest',exact=True)).to_be_visible()
            expect(panes.nth(1).get_by_role('button',name='Jump to latest',exact=True)).to_be_visible()
            panes.nth(0).get_by_role('button',name='Jump to latest',exact=True).click()
            page.wait_for_function("window.requests.some(r=>r.history_latest&&r.session_id==='left')")
            page.evaluate("window.requests.splice(0).forEach(r=>window.reply(r,r.session_id!=='left'))")
            page.wait_for_function("window.pageState('left').end===500")
            assert page.evaluate("window.pageState('right').end") == 350
            expect(panes.nth(0).get_by_role('button',name='Jump to latest',exact=True)).to_have_count(0)
            # A branch that moved away from the cursor reads the chat again, once.
            page.evaluate("window.failPrefetch=false;window.requests=[];void window.loadHistory('left','older')")
            page.wait_for_function("window.requests.some(r=>r.history_before&&r.session_id==='left')")
            request = page.evaluate("window.requests.splice(0).find(r=>r.history_before&&r.session_id==='left')")
            # A matching request ID with no session or a different pane cannot retire this read.
            for session_id in (None, "right"):
                mismatch = operation_error_frame(
                    {**request, "session_id": session_id}, code="cursor_not_on_branch", scope="session", retryable=True,
                )
                page.evaluate("frame=>window.emit(frame)", mismatch)
                assert page.evaluate("window.pageState('left').loadingDirection") == "older"
                assert page.evaluate("window.requests.some(r=>r.session_id==='left')") is False
            error = operation_error_frame(request, code="cursor_not_on_branch", scope="session", retryable=True)
            page.evaluate("frame=>window.emit(frame)", error)
            page.wait_for_function("window.requests.some(r=>r.session_id==='left')")
            assert page.evaluate("window.requests.filter(r=>r.session_id==='left').length") == 1
            assert page.evaluate("['history_before','history_after','history_around','history_latest','history_turn'].some(k=>k in window.requests.find(r=>r.session_id==='left'))") is False
            page.wait_for_function("!window.pageState('left').loading")
            assert page.evaluate("window.acceptFresh(window.requests.splice(0).find(r=>r.session_id==='left'),'left',450)") is True
            page.wait_for_function("window.pageState('left').end===500 && !window.pageState('left').error")
            # A failed read says nothing and is asked again by itself; live progress during it is kept.
            page.evaluate("window.readFixture();window.requests=[];window.read();window.read()")
            assert page.evaluate('window.requests.length') == 1
            page.evaluate('window.failRead(window.requests[0])')
            page.wait_for_function('window.requests.length===2')
            assert page.evaluate('window.requests[1].session_id') == 'read'
            assert page.evaluate('window.readRows()') == ['reply']
            assert page.evaluate('window.readReply().content') == 'Partial'
            expect(page.locator('#mount')).to_be_empty()
            assert page.evaluate('window.acceptRead(window.requests[0])') is False
            page.evaluate('window.liveRow();window.acceptRead(window.requests[1])')
            assert page.evaluate('window.readRows()') == ['reply', 'new-live']
            assert page.evaluate('window.readReply().status') == 'done'
            assert page.evaluate('window.readReply().content') == 'Complete answer'
            page.evaluate('window.cachedRead()')
            assert page.evaluate('window.readRows()') == ['reply', 'new-live']
            # The read succeeded, so the next attempt (two seconds on) is not made.
            page.wait_for_timeout(2500)
            assert page.evaluate('window.requests.length') == 2
        finally:
            browser.close()
