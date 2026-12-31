"""Transcript follow public entries through production hooks and loader."""
from pathlib import Path
import subprocess
import pytest

from tests.support.transcript.history_wire import history_wire_script

ROOT = Path(__file__).resolve().parents[4]
pytestmark = pytest.mark.browser


def test_send_jump_peer_and_loader_follow(tmp_path):
    from playwright.sync_api import sync_playwright, expect
    entry = history_wire_script() + r'''
import React,{useRef} from 'react';import {createRoot} from 'react-dom/client';
import {useChatAreaStick} from './components/chat/messages/list/use-chat-area-stick';
import {useHistoryWindow} from './components/chat/messages/list/use-history-window';
import {useSessionStore} from './lib/session-store';
import {useSessionHistory,registerSessionHistory} from './lib/chat/history/session-history';
import {seedHistoryWindow,loadSessionHistoryWindow,registerHistoryViewport} from './lib/runtime-bridge/session/session-history-loader';
import { setSocket } from './lib/net/ws/socket';
import {noteTakeLatest,defaultScrollerKey,peekTakeLatest} from './lib/chat/history/chat-scroll';
import {appendLocalUserTurn} from './lib/net/ws/chat-stream';
import {sendChatMessage as writeRow} from './components/chat/composer/submit/send-chat-message';
import {selectedSendBranch} from './lib/chat/send/send-queue';
import {sendWith} from './tests/_support/direct-send.mjs';
const sendChatMessage = sendWith(writeRow, selectedSendBranch);
function page(id,start=200){let end=start+50;return {messages:Array.from({length:50},(_,i)=>({id:`${id}-${start+i}`,role:'user',content:`Message ${start+i}`,status:'completed'})),history:{snapshot:id,head_id:`${id}-499`,before:`${id}-${start}`,after:end<500?`${id}-${end-1}`:null,start,end,total:500}};}
class Socket extends EventTarget{static OPEN=1;readyState=1;send(wire){let req=JSON.parse(wire);if(req.action==='load_session')window.requests.push(req);}}
window.requests=[];window.WebSocket=Socket;const socket=new Socket();setSocket(socket);
window.seed=(id,start)=>{const r=page(id,start);seedWire(id,r);useSessionStore.getState().applyRead(id,r.messages);};
window.reply=(req,fail=false)=>{let start=req.history_latest?450:req.history_around?Number(req.history_around.split('-').at(-1))-25:req.history_before?Number(req.history_before.split('-').at(-1))-50:Number(req.history_after.split('-').at(-1))+1;socket.dispatchEvent(new MessageEvent('message',{data:JSON.stringify({type:'session_history_page',data:{id:fail?'wrong':req.session_id,action:'load_session',request_id:req.request_id,...asWire(page(req.session_id,start))}})}));};
window.pageState=id=>useSessionHistory.getState().pages[id];
useSessionStore.setState({currentSessionId:'main',activeChatKey:'main'});window.seed('main',200);
function Main(){const ids=useSessionStore(s=>s.messageOrder.main??[]);const {detached,jumpToLatest}=useChatAreaStick('main',ids.at(-1)??null,true);useHistoryWindow('main',true);return <><div id="chatArea" tabIndex={0}><div id="chatMessages">{ids.map(id=><div data-msg-id={id} className="row" key={id}>{id}</div>)}</div></div>{detached&&<button onClick={jumpToLatest}>Jump</button>}</>;}
function Dual(){const left=useRef(null),right=useRef(null),lc=useRef(null),rc=useRef(null);
  const L=useSessionStore(s=>s.messageOrder.left??[]);const R=useSessionStore(s=>s.messageOrder.right??[]);
  const a=useChatAreaStick('peer:left',L.at(-1)??null,true,{sessionId:'left',areaRef:left,columnRef:lc});
  const b=useChatAreaStick('peer:right',R.at(-1)??null,true,{sessionId:'right',areaRef:right,columnRef:rc});
  useHistoryWindow('left',true,left,'peer:left');useHistoryWindow('right',true,right,'peer:right');
  return <div style={{display:'flex',height:500}}><div style={{flex:1,minWidth:0}}><div ref={left} className="area" tabIndex={0}><div ref={lc}>{L.map(id=><div data-msg-id={id} className="row" key={id}>{id}</div>)}</div></div>{a.detached&&<button onClick={a.jumpToLatest}>JumpL</button>}</div><div style={{flex:1,minWidth:0}}><div ref={right} className="area" tabIndex={0}><div ref={rc}>{R.map(id=><div data-msg-id={id} className="row" key={id}>{id}</div>)}</div></div>{b.detached&&<button onClick={b.jumpToLatest}>JumpR</button>}</div></div>;}
let root=createRoot(document.getElementById('mount'));root.render(<React.StrictMode><Main/></React.StrictMode>);
window.root=root;window.Main=Main;window.React=React;
window.sendFar=()=>{const area=document.getElementById('chatArea');area.scrollTop=0;area.dispatchEvent(new Event('scroll'));appendLocalUserTurn('main','u-new','hi',undefined,Date.now(),'pending');noteTakeLatest({sessionId:'main',scrollerKey:'main',turnSeed:'u-new'});};
window.sendPublic=()=>{const area=document.getElementById('chatArea');area.scrollTop=0;area.dispatchEvent(new WheelEvent('wheel',{deltaY:-40,bubbles:true}));return sendChatMessage({text:'hello from send',sessionId:'main',thinking:'medium',webSearchEnabled:false});};
window.topOf=sel=>document.querySelector(sel).scrollTop;
window.note=()=>peekTakeLatest('main','main');
window.mountDual=()=>{window.seed('left',200);window.seed('right',300);root.render(<Dual/>);};
window.sendLeft=()=>{const a=document.querySelectorAll('.area')[0];const before=a.scrollTop;appendLocalUserTurn('left','left-new','x',undefined,Date.now(),'pending');noteTakeLatest({sessionId:'left',scrollerKey:defaultScrollerKey('left',true),turnSeed:'left-new'});return before;};
'''
    bundle = tmp_path / "follow.js"
    subprocess.run(
        [
            "node",
            "-e",
            "require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",
            str(ROOT / "apps/web"),
            str(bundle),
            entry,
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    shell = tmp_path / "follow.html"
    shell.write_text(
        "<!doctype html><style>#chatArea,.area{height:500px;overflow:auto;overflow-anchor:none}.row{height:120px}button{position:relative;z-index:100}</style><div id='mount'></div>"
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.on("pageerror", lambda error: print(f"BROWSER ERROR: {error}"))
            page.goto(shell.as_uri())
            page.add_script_tag(path=str(bundle))
            # Opening an older window asks for the newest page. That read fails
            # here, so the explicit send below starts from a detached reader.
            # Strict Mode restarts the opening once, so more than one read is failed.
            page.wait_for_function("window.requests.some(r=>r.history_latest)")
            for _ in range(4):
                page.evaluate("window.requests.splice(0).forEach(r=>window.reply(r,true))")
                page.wait_for_timeout(50)
            page.wait_for_function("!window.pageState('main').loading && window.requests.length===0")
            expect(page.get_by_role("button", name="Jump", exact=True)).to_be_visible()
            # F03: send while far up on a window that still has newer history stays pending (Jump remains).
            page.evaluate("window.sendFar()")
            expect(page.get_by_role("button", name="Jump", exact=True)).to_be_visible()
            page.wait_for_function("window.requests.some(r=>r.history_latest)")
            tops = page.evaluate("window.topOf('#chatArea')")
            assert tops < 50
            page.evaluate("window.requests.splice(0).forEach(r=>window.reply(r))")
            page.wait_for_function("Math.abs(document.getElementById('chatArea').scrollHeight-document.getElementById('chatArea').scrollTop-document.getElementById('chatArea').clientHeight)<3")
            expect(page.get_by_role("button", name="Jump", exact=True)).to_have_count(0)
            # F11: sending in left peer does not move right.
            page.evaluate("window.mountDual()")
            page.wait_for_function("document.querySelectorAll('.area').length===2")
            page.evaluate("document.querySelectorAll('.area').forEach(a=>{a.scrollTop=0;a.dispatchEvent(new Event('scroll'))})")
            right_before = page.evaluate("document.querySelectorAll('.area')[1].scrollTop")
            page.evaluate("window.sendLeft()")
            page.wait_for_timeout(50)
            right_after = page.evaluate("document.querySelectorAll('.area')[1].scrollTop")
            assert right_after == right_before
        finally:
            browser.close()


def test_public_send_on_latest_window(tmp_path):
    from playwright.sync_api import sync_playwright, expect
    entry = history_wire_script() + r'''
import React from 'react';import {createRoot} from 'react-dom/client';
import {useChatAreaStick} from './components/chat/messages/list/use-chat-area-stick';
import {useSessionStore} from './lib/session-store';
import {registerSessionHistory} from './lib/chat/history/session-history';
import {seedHistoryWindow} from './lib/runtime-bridge/session/session-history-loader';
import { setSocket } from './lib/net/ws/socket';
import {peekTakeLatest,noteTakeLatest} from './lib/chat/history/chat-scroll';
import {sendChatMessage as writeRow} from './components/chat/composer/submit/send-chat-message';
import {selectedSendBranch} from './lib/chat/send/send-queue';
import {sendWith} from './tests/_support/direct-send.mjs';
const sendChatMessage = sendWith(writeRow, selectedSendBranch);
function page(id){return {messages:Array.from({length:40},(_,i)=>({id:`${id}-${450+i}`,role:'user',content:`Message ${450+i}`,status:'completed'})),history:{snapshot:id,head_id:`${id}-489`,before:`${id}-450`,after:null,start:450,end:490,total:500}};}
class Socket extends EventTarget{static OPEN=1;readyState=1;send(){}}
window.WebSocket=Socket;const socket=new Socket();setSocket(socket);
const r=page('main');seedWire('main',r);useSessionStore.setState({currentSessionId:'main',activeChatKey:'main'});useSessionStore.getState().applyRead('main',r.messages);useSessionStore.setState({ currentSessionId: 'main' });
function Main(){const ids=useSessionStore(s=>s.messageOrder.main??[]);const {detached,jumpToLatest}=useChatAreaStick('main',ids.at(-1)??null,true);return <><div id="chatArea" tabIndex={0}><div id="chatMessages">{ids.map(id=><div data-msg-id={id} className="row" key={id}>{id}</div>)}</div></div>{detached&&<button onClick={jumpToLatest}>Jump</button>}</>;}
createRoot(document.getElementById('mount')).render(<React.StrictMode><Main/></React.StrictMode>);
window.sendPublic=()=>sendChatMessage({text:'hello from send',sessionId:'main',thinking:'medium',webSearchEnabled:false});
window.note=()=>peekTakeLatest('main','main');
window.slashNote=()=>noteTakeLatest({sessionId:'main',scrollerKey:'main',turnSeed:'slash:1'});
'''
    bundle = tmp_path / "follow-latest.js"
    subprocess.run(
        [
            "node",
            "-e",
            "require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",
            str(ROOT / "apps/web"),
            str(bundle),
            entry,
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    shell = tmp_path / "follow-latest.html"
    shell.write_text(
        "<!doctype html><style>#chatArea{height:500px;overflow:auto;overflow-anchor:none}.row{height:120px}</style><div id='mount'></div>"
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(shell.as_uri())
            page.add_script_tag(path=str(bundle))
            page.wait_for_function("document.getElementById('chatArea')?.scrollHeight>500")
            page.evaluate("const a=document.getElementById('chatArea');a.scrollTop=0")
            sent = page.evaluate("window.sendPublic()")
            assert sent is True
            page.wait_for_function("window.note()")
            page.wait_for_function("Math.abs(document.getElementById('chatArea').scrollHeight-document.getElementById('chatArea').scrollTop-document.getElementById('chatArea').clientHeight)<8")
            expect(page.get_by_role("button", name="Jump", exact=True)).to_have_count(0)
            # F04: after send, user wheel-up then delayed growth must not snap back.
            page.evaluate("const a=document.getElementById('chatArea');a.scrollTop=0;a.dispatchEvent(new WheelEvent('wheel',{deltaY:-120,bubbles:true}))")
            top_after_wheel = page.evaluate("document.getElementById('chatArea').scrollTop")
            page.evaluate(
                """() => {
                  const root=document.getElementById('chatMessages');
                  for (let i=0;i<8;i++) {
                    const row=document.createElement('div');
                    row.className='row'; row.dataset.msgId='grow-'+i; row.textContent='grow';
                    root.appendChild(row);
                  }
                }"""
            )
            page.wait_for_timeout(80)
            assert page.evaluate("document.getElementById('chatArea').scrollTop") <= top_after_wheel + 2
            page.evaluate("const a=document.getElementById('chatArea');a.scrollTop=0;a.dispatchEvent(new WheelEvent('wheel',{deltaY:-80,bubbles:true}))")
            page.evaluate("window.slashNote()")
            page.wait_for_function("Math.abs(document.getElementById('chatArea').scrollHeight-document.getElementById('chatArea').scrollTop-document.getElementById('chatArea').clientHeight)<8")
            # F15: Jump with growth before settle still ends on the current padding edge.
            page.evaluate("const a=document.getElementById('chatArea');a.scrollTop=0;a.dispatchEvent(new WheelEvent('wheel',{deltaY:-80,bubbles:true}))")
            page.get_by_role("button", name="Jump", exact=True).click()
            page.evaluate(
                """() => {
                  const root=document.getElementById('chatMessages');
                  for (let i=0;i<6;i++) {
                    const row=document.createElement('div');
                    row.className='row'; row.textContent='jump-grow';
                    root.appendChild(row);
                  }
                  document.getElementById('chatArea').dispatchEvent(new Event('scrollend'));
                }"""
            )
            page.wait_for_function("Math.abs(document.getElementById('chatArea').scrollHeight-document.getElementById('chatArea').scrollTop-document.getElementById('chatArea').clientHeight)<3")
        finally:
            browser.close()


def test_welcome_first_send_retries_after_lock_lifts(tmp_path):
    from playwright.sync_api import sync_playwright
    entry = r'''
import React from 'react';import {createRoot} from 'react-dom/client';
import {useChatAreaStick} from './components/chat/messages/list/use-chat-area-stick';
import {useSessionStore} from './lib/session-store';
import { setSocket } from './lib/net/ws/socket';
import {sendChatMessage as writeRow} from './components/chat/composer/submit/send-chat-message';
import {selectedSendBranch} from './lib/chat/send/send-queue';
import {sendWith} from './tests/_support/direct-send.mjs';
const sendChatMessage = sendWith(writeRow, selectedSendBranch);
class Socket extends EventTarget{static OPEN=1;readyState=1;send(){}}
window.WebSocket=Socket;setSocket(new Socket());
useSessionStore.setState({currentSessionId:null,activeChatKey:'local_welcome',welcomeVisible:true,messageOrder:{},rowsByView:{}});
useSessionStore.setState({ currentSessionId: null });
function Main(){const ids=useSessionStore(s=>s.messageOrder.local_welcome??[]);useChatAreaStick('local_welcome',ids.at(-1)??null,true);return <div className="chat-area" id="chatArea"><div id="welcome-mount"><div className="welcome">hi</div></div><div id="chatMessages">{ids.map(id=><div data-msg-id={id} className="row" key={id}>{id}</div>)}</div></div>;}
createRoot(document.getElementById('mount')).render(<Main/>);
window.sendFirst=()=>sendChatMessage({text:'first',sessionId:'local_welcome',thinking:'medium',webSearchEnabled:false});
window.unlock=()=>{document.getElementById('welcome-mount').innerHTML='';useSessionStore.getState().setWelcomeVisible(false);};
'''
    bundle = tmp_path / "welcome.js"
    subprocess.run(
        [
            "node",
            "-e",
            "require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",
            str(ROOT / "apps/web"),
            str(bundle),
            entry,
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    shell = tmp_path / "welcome.html"
    shell.write_text(
        "<!doctype html><style>#chatArea{height:400px;overflow:auto}.chat-area:has(#welcome-mount>*){overflow:hidden}.row{height:120px}</style><div id='mount'></div>"
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(shell.as_uri())
            page.add_script_tag(path=str(bundle))
            page.wait_for_function("document.getElementById('chatArea')")
            assert page.evaluate("window.sendFirst()") is True
            page.evaluate("window.unlock()")
            page.wait_for_function("document.getElementById('chatMessages')?.children.length>0")
            page.wait_for_function("Math.abs(document.getElementById('chatArea').scrollHeight-document.getElementById('chatArea').scrollTop-document.getElementById('chatArea').clientHeight)<8")
        finally:
            browser.close()


@pytest.fixture
def follow_page(tmp_path):
    """Start on the newest page. The test controls each real, correlated page read."""
    from playwright.sync_api import sync_playwright

    entry = history_wire_script() + r'''
import React from 'react';
import {createRoot} from 'react-dom/client';
import {useChatAreaStick} from './components/chat/messages/list/use-chat-area-stick';
import {useSessionStore} from './lib/session-store';
import {useSessionHistory} from './lib/chat/history/session-history';
import {loadSessionHistoryWindow} from './lib/runtime-bridge/session/session-history-loader';
import { setSocket } from './lib/net/ws/socket';
import {sendChatMessage as writeRow} from './components/chat/composer/submit/send-chat-message';
import {selectedSendBranch} from './lib/chat/send/send-queue';
import {sendWith} from './tests/_support/direct-send.mjs';
const sendChatMessage = sendWith(writeRow, selectedSendBranch);
import {isFollowLocked} from './lib/chat/history/history-viewport';
import {lastSettledTakeLatest,peekTakeLatest} from './lib/chat/history/chat-scroll';

function page(start) {
  const end = start + 50;
  const messages = Array.from({length:50}, (_,i)=>({
    id:'main-'+(start+i), role:'user', rowKind:'user', content:'m'+(start+i), status:'completed'
  }));
  return {messages,history:{
    head_id:'main-499', before:start>0?messages[0].id:null, after:end<500?messages.at(-1).id:null,
    start,end,total:500
  }};
}
class Socket extends EventTarget {
  static OPEN=1; readyState=1;
  send(wire){
    const request = JSON.parse(wire);
    if(request.action==='load_session') window.requests.push(request);
    if(request.action==='chat') window.sends.push(request);
  }
}
window.requests=[];window.sends=[];window.WebSocket=Socket;
const socket=new Socket();setSocket(socket);
window.reply=(req,fail=false)=>{
  const index=id=>Number(id.split('-').at(-1));
  const start = req.history_latest ? 450 : req.history_before
    ? index(req.history_before)-50 : index(req.history_around)-25;
  socket.dispatchEvent(new MessageEvent('message',{data:JSON.stringify({
    type:'session_history_page', data:{
      id:fail?'wrong':req.session_id,action:'load_session',request_id:req.request_id,...asWire(page(start))
    }
  })}));
};
const initial=page(450);
useSessionStore.setState({ currentSessionId: 'main' });
useSessionStore.setState({currentSessionId:'main',activeChatKey:'main'});
seedWire('main',initial);
useSessionStore.getState().applyRead('main',initial.messages);

function Main() {
  const ids=useSessionStore(s=>s.messageOrder.main);
  const {detached,jumpToLatest}=useChatAreaStick('main',ids.at(-1)??null,true);
  return <>
    <div id="chatArea" tabIndex={0}><div id="chatMessages">
      {ids.map(id=><div data-msg-id={id} className="row" key={id}>{id}</div>)}
    </div></div>
    {detached&&<button onClick={jumpToLatest}>Jump</button>}
  </>;
}
createRoot(document.getElementById('mount')).render(<Main/>);
window.pageState=()=>useSessionHistory.getState().pages.main;
window.load=direction=>loadSessionHistoryWindow('main',direction,direction==='around'?'main-425':undefined);
window.send=()=>sendChatMessage({text:'during older',sessionId:'main',thinking:'medium',webSearchEnabled:false});
window.locked=()=>isFollowLocked('main');
window.latestCount=()=>window.requests.filter(r=>r.history_latest).length;
window.noteGen=()=>peekTakeLatest('main','main')?.generation??null;
window.settled=()=>lastSettledTakeLatest('main','main');
window.remaining=()=>{
  const area=document.getElementById('chatArea');
  return Math.abs(area.scrollHeight-area.scrollTop-area.clientHeight);
};
'''
    bundle = tmp_path / "during-read.js"
    subprocess.run(
        [
            "node",
            "-e",
            "require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",
            str(ROOT / "apps/web"),
            str(bundle),
            entry,
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    shell = tmp_path / "during-read.html"
    shell.write_text(
        "<!doctype html><style>#chatArea{height:500px;overflow:auto;overflow-anchor:none}.row{height:120px}</style><div id='mount'></div>"
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)

        def open_page(*, in_history=True):
            page = browser.new_page()
            page.goto(shell.as_uri())
            page.add_script_tag(path=str(bundle))
            page.wait_for_function("document.getElementById('chatArea') && window.remaining()<8")
            if in_history:
                # A real seek leaves an older window on screen with a newer cursor.
                # Mounting on that window would first request a different latest read.
                page.evaluate("void window.load('around')")
                page.wait_for_function("window.requests.some(r=>r.history_around==='main-425')")
                page.evaluate("window.reply(window.requests.shift())")
                page.wait_for_function("!window.pageState().loading && window.pageState().after==='main-449'")
            page.locator("#chatArea").dispatch_event("wheel", {"deltaY": -80})
            page.evaluate("document.getElementById('chatArea').scrollTop=0")
            page.wait_for_function("window.remaining()>8 && document.querySelector('button')")
            return page

        try:
            yield open_page
        finally:
            browser.close()


def _start_page_read(page, direction="older"):
    page.evaluate("direction=>{void window.load(direction)}", direction)
    page.wait_for_function("direction=>window.pageState().loading && window.pageState().loadingDirection===direction", arg=direction)
    assert page.evaluate("window.requests.length") == 1
    cursor = "history_before" if direction == "older" else "history_around"
    assert page.evaluate("key=>!!window.requests[0][key]", cursor)
    assert page.evaluate("window.remaining()") > 8


def _send_waiting_for_latest(page):
    assert page.evaluate("window.send()") is True
    page.wait_for_function("window.locked()===true")
    assert page.evaluate("window.sends.length") == 1
    assert page.evaluate("window.latestCount()") == 0


def _finish_read_and_get_latest(page):
    page.evaluate("window.reply(window.requests[0])")
    page.wait_for_function("window.latestCount()>0")
    assert page.evaluate("window.latestCount()") == 1
    assert page.evaluate("window.locked()") is True


def _finish_jump(page):
    page.evaluate("window.reply(window.requests.find(r=>r.history_latest))")
    page.wait_for_function("window.remaining()<8")
    page.wait_for_function("window.locked()===false")
    page.wait_for_function("window.settled()>=window.noteGen()")
    assert page.evaluate("window.pageState().end") == 500
    assert page.evaluate("window.latestCount()") == 1
    assert page.evaluate("window.sends.length") == 1


@pytest.mark.parametrize("direction", ["older", "around"])
def test_send_during_older_load_then_fetches_latest(follow_page, direction):
    page = follow_page(in_history=direction == "older")
    _start_page_read(page, direction)
    _send_waiting_for_latest(page)
    page.wait_for_timeout(50)
    assert page.evaluate("window.remaining()") > 8
    _finish_read_and_get_latest(page)
    _finish_jump(page)


def test_send_during_tail_prefetch_follows_without_rereading(follow_page):
    page = follow_page(in_history=False)
    _start_page_read(page)
    assert page.evaluate("window.pageState().after") is None
    assert page.evaluate("window.send()") is True
    page.wait_for_function("window.remaining()<8 && window.settled()>=window.noteGen()")
    assert page.evaluate("window.locked()") is False
    assert page.evaluate("window.pageState().loadingDirection") == "older"
    assert page.evaluate("window.requests.length") == 1
    page.evaluate("window.reply(window.requests[0])")
    page.wait_for_function("!window.pageState().loading && window.remaining()<8")
    assert page.evaluate("window.pageState().start") == 400
    assert page.evaluate("window.pageState().after") is None
    assert page.evaluate("window.latestCount()") == 0
    assert page.evaluate("window.sends.length") == 1


def test_jump_during_older_send_wait_still_fetches_latest(follow_page):
    page = follow_page()
    _start_page_read(page)
    _send_waiting_for_latest(page)
    page.get_by_role("button", name="Jump", exact=True).click()
    page.wait_for_timeout(30)
    assert page.evaluate("window.latestCount()") == 0
    _finish_read_and_get_latest(page)
    _finish_jump(page)


def test_cancelled_or_failed_jump_releases_lock_and_does_not_retry(follow_page):
    page = follow_page()
    page.get_by_role("button", name="Jump", exact=True).click()
    page.wait_for_function("window.locked()===true")
    page.locator("#chatArea").dispatch_event("wheel", {"deltaY": -80})
    page.wait_for_function("window.locked()===false")
    assert page.evaluate("window.latestCount()") == 1
    page.evaluate("window.reply(window.requests.shift())")
    page.wait_for_function("window.pageState().loading===false")
    before = page.evaluate("document.getElementById('chatArea').scrollTop")
    _start_page_read(page)
    page.evaluate("window.reply(window.requests.shift())")
    page.wait_for_function(
        "(top)=>document.getElementById('chatArea').scrollTop>top+1000", arg=before,
    )
    assert page.evaluate("window.remaining()") > 8
    assert page.evaluate("window.requests.length") == 0

    page2 = follow_page()
    _start_page_read(page2)
    _send_waiting_for_latest(page2)
    page2.get_by_role("button", name="Jump", exact=True).click()
    page2.wait_for_timeout(30)
    _finish_read_and_get_latest(page2)
    fail_count = page2.evaluate("window.latestCount()")
    page2.evaluate("window.reply(window.requests.find(r=>r.history_latest),true)")
    page2.wait_for_function("window.locked()===false")
    page2.wait_for_timeout(80)
    page2.evaluate("void window.load('older')")
    page2.wait_for_function("window.requests.filter(r=>r.history_before).length===2")
    page2.wait_for_timeout(150)
    assert page2.evaluate("window.latestCount()") == fail_count
    page2.evaluate("window.reply(window.requests.at(-1))")
    page2.wait_for_function("!window.pageState().loading")
    assert page2.evaluate("window.latestCount()") == fail_count
    assert page2.evaluate("window.locked()") is False
    assert page2.evaluate("window.remaining()") > 8


def test_cold_activation_follows_async_transcript_and_later_growth(tmp_path):
    from playwright.sync_api import sync_playwright, expect
    entry = r'''
import React from 'react';import {createRoot} from 'react-dom/client';
import {useChatAreaStick} from './components/chat/messages/list/use-chat-area-stick';
import {useSessionStore} from './lib/session-store';
useSessionStore.setState({currentSessionId:'cold',activeChatKey:'cold'});
function Main(){const ids=useSessionStore(s=>s.messageOrder.cold??[]);const {detached,jumpToLatest}=useChatAreaStick('cold',ids.at(-1)??null,true);return <><div id="chatArea"><div id="chatMessages">{ids.map(id=><div className="row" key={id}>{id}</div>)}</div></div>{detached&&<button onClick={jumpToLatest}>Jump</button>}</>;}
createRoot(document.getElementById('mount')).render(<Main/>);
window.loadTranscript=()=>useSessionStore.getState().applyRead('cold',Array.from({length:60},(_,i)=>({id:`row-${i}`,role:'user',content:'Message',status:'completed'})));
'''
    bundle = tmp_path / "cold.js"
    subprocess.run([
        "node", "-e",
        "require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",
        str(ROOT / "apps/web"), str(bundle), entry,
    ], cwd=ROOT, check=True, capture_output=True)
    shell = tmp_path / "cold.html"
    shell.write_text("<!doctype html><style>#chatArea{height:500px;overflow:auto;overflow-anchor:none}.row{height:120px}</style><div id='mount'></div>")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(shell.as_uri())
            page.add_script_tag(path=str(bundle))
            page.wait_for_selector("#chatArea")
            # Initial ResizeObserver delivery occurs before the delayed response.
            page.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            page.evaluate("window.loadTranscript()")
            at_bottom = "Math.abs(document.getElementById('chatArea').scrollHeight-document.getElementById('chatArea').scrollTop-document.getElementById('chatArea').clientHeight)<3"
            page.wait_for_function(at_bottom)
            expect(page.get_by_role("button", name="Jump", exact=True)).to_have_count(0)
            page.evaluate("document.querySelectorAll('.row').forEach(r=>r.style.height='160px')")
            page.wait_for_function(at_bottom)
            # Explicit reading still cancels follow after the delayed load.
            page.evaluate("const a=document.getElementById('chatArea');a.dispatchEvent(new WheelEvent('wheel',{deltaY:-200}));a.scrollTop=300;a.dispatchEvent(new Event('scroll'))")
            page.evaluate("document.querySelectorAll('.row').forEach(r=>r.style.height='180px')")
            page.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            assert page.evaluate("document.getElementById('chatArea').scrollTop") == 300
        finally:
            browser.close()


def test_a_fresh_read_preserves_reading_anchor_when_latest_page_is_shorter(tmp_path):
    from playwright.sync_api import sync_playwright, expect
    entry = history_wire_script() + r'''
import React from 'react';import {createRoot} from 'react-dom/client';
import {useChatAreaStick} from './components/chat/messages/list/use-chat-area-stick';
import {useHistoryWindow} from './components/chat/messages/list/use-history-window';
import {useSessionStore} from './lib/session-store';
import {registerSessionHistory} from './lib/chat/history/session-history';
import {seedHistoryWindow} from './lib/runtime-bridge/session/session-history-loader';
import {loadSessionData} from './lib/runtime-bridge/session/conversations';
window.fetch=async()=>new Response('{}',{headers:{'Content-Type':'application/json'}});
function capture(start){return {id:'reload',messages:Array.from({length:500-start},(_,i)=>({id:`m-${start+i}`,role:'user',content:'Message',status:'completed'})),history:{snapshot:'capture',head_id:'m-499',before:start>0?`m-${start}`:null,after:null,start,end:500,total:500}};}
const initial=capture(400);useSessionStore.setState({ currentSessionId: 'reload' });
useSessionStore.setState({currentSessionId:'reload',activeChatKey:'reload'});seedWire('reload',initial);useSessionStore.getState().applyRead('reload',initial.messages);
function Main(){const ids=useSessionStore(s=>s.messageOrder.reload??[]);useHistoryWindow('reload',true);const {detached,jumpToLatest}=useChatAreaStick('reload',ids.at(-1)??null,true);return <><div id="chatArea"><div id="chatMessages"><div id="messages-mount">{ids.map(id=><div data-msg-id={id} className="row" key={id}>{id}</div>)}</div></div></div>{detached&&<button onClick={jumpToLatest}>Jump</button>}</>;}
createRoot(document.getElementById('mount')).render(<Main/>);
window.reloadSession=()=>loadSessionData(asWire(capture(450)));
'''
    bundle = tmp_path / 'reload.js'
    subprocess.run(['node', '-e', "require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});", str(ROOT/'apps/web'),str(bundle),entry],cwd=ROOT,check=True,capture_output=True)
    shell=tmp_path/'reload.html'
    shell.write_text("<!doctype html><style>#chatArea{height:500px;overflow:auto;overflow-anchor:none}.row{height:120px}</style><div id='mount'></div>")
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page();page.on('pageerror',lambda e: print('PAGE ERROR',e));page.goto(shell.as_uri());page.add_script_tag(path=str(bundle))
            page.wait_for_selector('[data-msg-id="m-480"]')
            page.evaluate("const a=document.getElementById('chatArea');a.dispatchEvent(new WheelEvent('wheel',{deltaY:-200}));a.scrollTop=9600;a.dispatchEvent(new Event('scroll'))")
            page.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            page.evaluate('window.reloadSession()')
            page.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            # The page is shorter than what is held; the older turns of the same branch stay.
            assert page.locator('.row').count() == 100
            page.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            offset=page.evaluate("document.querySelector('[data-msg-id=\"m-480\"]').getBoundingClientRect().top-document.getElementById('chatArea').getBoundingClientRect().top")
            assert abs(offset)<3, f'reloaded history must preserve m-480 anchor, offset={offset}'
            expect(page.get_by_role('button',name='Jump',exact=True)).to_be_visible()
        finally:
            browser.close()
