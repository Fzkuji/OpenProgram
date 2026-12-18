"""A conversation that stays open while turns arrive: what it holds and draws stays
the size it has after an hour as after a day, and the reader keeps their place."""
import json
import subprocess
from pathlib import Path

import pytest

from tests.support.transcript.history_wire import history_wire_script

ROOT = Path(__file__).resolve().parents[4]
pytestmark = pytest.mark.browser

# A window holds six pages of 25 turns, and the newest page may be begun.
MOST_TURNS = 7 * 25

ENTRY = history_wire_script() + r'''
import React from 'react';import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {MessageList} from './components/chat/messages/list/message-list';
import {useSessionStore} from './lib/session-store';
import {useSessionHistory} from './lib/chat/history/session-history';
import {revealMessage} from './lib/chat/history/reveal-message';
import {seedWholeRead} from './lib/runtime-bridge/session/session-history-loader';
import {applyReadToView} from './lib/chat/transcript/apply-read';
import {applyTranscriptUpdate,repairSessionViews} from './lib/runtime-bridge/session/transcript-updates';
import {applyChatWsMessage} from './lib/net/ws/chat-stream';
import {runtimeState,setSocket} from './lib/runtime-bridge/state';
const qc=new QueryClient({defaultOptions:{queries:{retry:false,staleTime:Infinity}}});qc.setQueryData(['agents'],[]);
const ID='grow',PAGE=25;
let total=0,revision=1,branch='';
const name=n=>`${branch}t${n}`;
const longText=n=>Array.from({length:1+n%4},(_,k)=>`Answer ${branch}${n}, part ${k}, with **bold** words that run on for a while so that a row is more than one line tall.`).join('\n\n');
const row=(n,fields={})=>[
 {id:name(n),role:'user',rowKind:'user',content:`Question ${branch}${n}`,status:'done',timestamp:1700000000+n},
 {id:`${name(n)}_reply`,role:'assistant',rowKind:'assistant',status:'done',timestamp:1700000000+n,calledBy:name(n),content:longText(n),blocks:[{type:'text',id:'text:0',text:longText(n)}],...fields}];
const turn=(n,fields)=>({id:name(n),rows:row(n,fields)});
const number=id=>Number(/t(\d+)/.exec(id)[1]);
const page=(start,end)=>({turns:Array.from({length:end-start},(_,i)=>turn(start+i)),window:{head_id:`h${total}${branch}`,revision,start,end,total,before:start?name(start):null,after:end<total?name(end-1):null}});
class Socket extends EventTarget{static OPEN=1;readyState=1;
 send(wire){const req=JSON.parse(wire);
  if(req.action==='search_session'){
   const matches=[];for(let n=0;n<total;n++)if(`Question ${branch}${n}`.endsWith(req.query))matches.push({id:name(n),message_id:name(n),role:'user',count:1,snippet:''});
   setTimeout(()=>this.reply('session_search_results',{id:ID,action:'search_session',query:req.query,matches},req));return;}
  if(req.action!=='load_session')return;
  window.reads.push(req);
  const start=req.history_before?Math.max(0,number(req.history_before)-PAGE):req.history_after?number(req.history_after)+1:req.history_around?Math.max(0,number(req.history_around)-12):Math.max(0,total-PAGE);
  setTimeout(()=>this.reply('session_history_page',{id:ID,action:'load_session',...page(start,Math.min(total,req.history_before?number(req.history_before):start+PAGE))},req),20);}
 reply(type,data,req){this.dispatchEvent(new MessageEvent('message',{data:JSON.stringify({type,data:{...data,request_id:req.request_id}})}));}}
window.WebSocket=Socket;window.reads=[];setSocket(new Socket());
window.connect=()=>setSocket(new Socket());
window.open_=(count,prefix='')=>{branch=prefix;total=count;const {turns,window:w}=page(Math.max(0,total-PAGE),total);applyReadToView(ID,seedWholeRead(ID,turns,w));};
const frame=changes=>applyTranscriptUpdate({session_id:ID,view:ID,previous:revision,revision:++revision,changes});
window.update=frame;
window.arrive=async(count,fields)=>{for(let k=0;k<count;k++){const n=total++;frame([{kind:'turn_upsert',afterTurnId:n?name(n-1):null,turn:turn(n,fields)}]);await new Promise(r=>requestAnimationFrame(()=>setTimeout(r)));}};
window.settle=n=>frame([{kind:'turn_upsert',afterTurnId:name(n-1),turn:turn(n)}]);
window.missed=count=>{total+=count;revision+=count;};
window.repair=()=>repairSessionViews(ID);
window.say=(n,offset,text)=>applyChatWsMessage({type:'chat_response',data:{type:'stream_event',session_id:ID,msg_id:name(n),row_id:`${name(n)}_reply`,item_id:'text:0',item_index:0,offset,event:{type:'text',text}}});
window.reveal=id=>revealMessage(ID,id);
window.rowText=id=>useSessionStore.getState().rowsByView[ID][id]?.content;
const area=()=>document.getElementById('chatArea');
window.away=()=>{const a=area();return a.scrollHeight-a.scrollTop-a.clientHeight;};
window.placeOf=id=>{const e=document.querySelector(`[data-msg-slot="${id}"]`);return e&&e.getBoundingClientRect().top-area().getBoundingClientRect().top;};
window.inView=()=>{const box=area().getBoundingClientRect();return [...document.querySelectorAll('[data-msg-slot]')].filter(e=>{const r=e.getBoundingClientRect();return r.height&&r.bottom>box.top+1&&r.top<box.bottom-1;}).map(e=>({id:e.dataset.msgSlot,drawn:!!e.querySelector('.message')}));};
window.held=()=>{const s=useSessionStore.getState();return {rows:s.messageOrder[ID].length,stored:Object.keys(s.rowsByView[ID]).length,slots:document.querySelectorAll('[data-msg-slot]').length,drawn:document.querySelectorAll('[data-msg-slot] .message').length,nodes:document.getElementById('chatMessages').getElementsByTagName('*').length,...useSessionHistory.getState().pages[ID]};};
runtimeState.currentSessionId=ID;runtimeState.conversations[ID]={id:ID};
useSessionStore.setState({currentSessionId:ID,activeChatKey:ID});
window.open_(40);
createRoot(document.getElementById('messages-mount')).render(<QueryClientProvider client={qc}><MessageList/></QueryClientProvider>);
'''

SHELL = '''<!doctype html><style>
#chatArea{height:600px;overflow:auto;overflow-anchor:none}
#messages-mount{display:flex;flex-direction:column}
.message{padding:8px 12px;box-sizing:border-box}.message p{margin:0 0 8px}
</style><div id="chatView"><div id="chatArea" class="chat-area" tabindex="0"><div id="chatMessages" class="chat-messages"><div id="messages-mount"></div></div></div></div>'''


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    folder = tmp_path_factory.mktemp("growth")
    out = folder / "growth.js"
    build = ("require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},"
             "bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},outfile:process.argv[2],"
             "define:{'process.env.NODE_ENV':'\"production\"'},tsconfig:process.argv[1]+'/tsconfig.json'});")
    subprocess.run(["node", "-e", build, str(ROOT / "apps/web"), str(out), ENTRY], cwd=ROOT, check=True, capture_output=True)
    (folder / "growth.html").write_text(SHELL)
    return folder


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        chromium = pw.chromium.launch(headless=True)
        yield chromium
        chromium.close()


@pytest.fixture(params=[{"width": 900, "height": 700}, {"width": 390, "height": 700, "mobile": True}], ids=["wide", "phone"])
def viewport(request):
    return request.param


@pytest.fixture
def page(bundle, browser, viewport):
    errors = []
    context = browser.new_context(viewport={"width": viewport["width"], "height": viewport["height"]},
                                  has_touch=bool(viewport.get("mobile")), is_mobile=bool(viewport.get("mobile")))
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto((bundle / "growth.html").as_uri())
    page.add_script_tag(path=str(bundle / "growth.js"))
    page.wait_for_selector('[data-msg-slot="t39_reply"] .message')
    rest(page)
    yield page
    context.close()
    assert errors == []


def rest(page):
    page.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>setTimeout(r,30))))")


def scroll_to_row(page, row, unseen=-700):
    """Scroll as a reader does, until ``row`` stands near the top of the view.
    ``unseen`` is the step while the row is not in the window yet."""
    page.evaluate("document.getElementById('chatArea').dispatchEvent(new WheelEvent('wheel',{deltaY:-100,bubbles:true}))")
    for _ in range(200):
        place = page.evaluate("id=>window.placeOf(id)", row)
        if place is not None and abs(place) < 60:
            break
        step = unseen if place is None else max(-700, min(700, place))
        page.evaluate("by=>{document.getElementById('chatArea').scrollTop+=by}", step)
        rest(page)
    rest(page)


def assert_view_is_drawn(page):
    rows = page.evaluate("window.inView()")
    assert rows and all(row["drawn"] for row in rows), rows


def test_a_followed_conversation_stays_the_same_size_however_much_arrives(page):
    page.evaluate("window.arrive(170)")
    rest(page)
    early = page.evaluate("window.held()")
    for _ in range(4):
        page.evaluate("window.arrive(100)")
        rest(page)
        held = page.evaluate("window.held()")
        assert held["rows"] == held["stored"] == held["slots"] <= MOST_TURNS * 2
        assert held["drawn"] <= 60
        assert held["nodes"] <= early["nodes"] * 1.2 + 200
        assert held["after"] is None and held["end"] == held["total"]
        assert page.evaluate("window.away()") < 2
        assert_view_is_drawn(page)
    assert page.evaluate("window.inView().at(-1).id") == "t609_reply"


def test_a_reader_in_history_stays_on_their_line_while_turns_arrive(page):
    page.evaluate("window.arrive(60)")
    scroll_to_row(page, "t60")
    before = page.evaluate("window.placeOf('t60')")
    for _ in range(4):
        page.evaluate("window.arrive(60)")
        rest(page)
        assert abs(page.evaluate("window.placeOf('t60')") - before) < 2
        assert_view_is_drawn(page)
    held = page.evaluate("window.held()")
    assert held["rows"] <= MOST_TURNS * 2 and held["total"] == 340
    # The newest turns are past the window now; the button reads and shows them.
    page.get_by_role("button", name="Jump to latest", exact=True).click()
    page.wait_for_selector('[data-msg-slot="t339_reply"] .message')
    page.wait_for_function("window.away()<2")
    page.evaluate("window.arrive(5)")
    rest(page)
    assert page.evaluate("window.away()") < 2
    assert_view_is_drawn(page)


def test_turns_that_left_come_back_when_the_reader_scrolls_to_them(page):
    page.evaluate("window.arrive(300)")
    rest(page)
    start = page.evaluate("window.held().start")
    assert start > 100
    target = f"t{start - 30}"
    scroll_to_row(page, target)
    assert_view_is_drawn(page)
    order = page.evaluate("[...document.querySelectorAll('[data-msg-slot]')].map(e=>Number(/t(\\d+)/.exec(e.dataset.msgSlot)[1]))")
    assert order == sorted(order) and len(order) <= MOST_TURNS * 2
    assert max(order) - min(order) + 1 == len(order) / 2, "no turn is missing in between"
    # And down again to what arrived last.
    page.evaluate("window.arrive(3)")
    for _ in range(200):
        page.evaluate("document.getElementById('chatArea').scrollTop+=700")
        rest(page)
        if page.evaluate("window.held().after===null && window.away()<2"):
            break
    assert page.evaluate("window.inView().at(-1)") == {"id": "t342_reply", "drawn": True}
    assert page.evaluate("window.held().rows") <= MOST_TURNS * 2


def test_a_message_that_left_can_be_jumped_to_and_found(page):
    page.evaluate("window.arrive(300)")
    rest(page)
    page.evaluate("window.reveal('t20')")
    page.wait_for_function("window.inView().some(r=>r.id==='t20'&&r.drawn)")
    page.get_by_role("button", name="Jump to latest", exact=True).click()
    page.wait_for_function("window.inView().some(r=>r.id==='t339_reply'&&r.drawn)")
    page.keyboard.press("ControlOrMeta+f")
    box = page.get_by_role("textbox")
    box.fill("Question 77")
    page.wait_for_function("window.inView().some(r=>r.id==='t77'&&r.drawn)")
    assert page.evaluate("[...(CSS.highlights.get('op-find-current')??[])].map(String)") == ["Question 77"]


def test_selected_text_is_copied_whole_across_rows_that_scrolled_away(page):
    page.evaluate("window.arrive(20)")
    scroll_to_row(page, "t45")
    page.evaluate("""()=>{const at=id=>document.querySelector(`[data-msg-slot="${id}"] .message`);
      const text=e=>{const w=document.createTreeWalker(e,NodeFilter.SHOW_TEXT);let last;while(w.nextNode())if(w.currentNode.data.trim())last=w.currentNode;return last;};
      const s=document.getSelection();s.setBaseAndExtent(at('t45'),0,text(at('t46')),3);}""")
    first = page.evaluate("document.getSelection().toString()")
    assert "Question 45" in first and "Answer 45, part 1" in first and "Question 46" not in first[:20]
    # The reader scrolls far off and turns arrive: what was selected stays.
    page.evaluate("document.getElementById('chatArea').scrollTop=0")
    rest(page)
    page.evaluate("window.arrive(30)")
    rest(page)
    assert page.evaluate("document.getSelection().toString()") == first


def test_a_streamed_reply_is_followed_and_survives_leaving_the_window(page):
    page.evaluate("window.arrive(1,{status:'running',content:'Now',blocks:[{type:'text',id:'text:0',text:'Now'}]})")
    said = "Now"
    for word in range(60):
        piece = f" word{word}" + ("\n\n" if word % 6 == 5 else "")
        page.evaluate("([o,t])=>{window.say(40,o,t)}", [len(said), piece])
        said += piece
    rest(page)
    assert page.evaluate("window.rowText('t40_reply')") == said
    assert page.locator('[data-msg-slot="t40_reply"] .md-rendered > p').count() == 10
    assert page.evaluate("window.away()") < 2
    # It runs on while 200 other turns come and its own turn leaves the window.
    page.evaluate("window.arrive(200)")
    rest(page)
    assert page.evaluate("window.held().start") > 40
    page.evaluate("([o,t])=>{window.say(40,o,t)}", [len(said), "still here"])
    rest(page)
    assert page.evaluate("window.rowText('t40_reply')") == said + "still here"
    page.evaluate("window.settle(40)")
    page.evaluate("window.arrive(40)")
    rest(page)
    assert page.locator('[data-msg-slot="t40_reply"]').count() == 0
    assert page.evaluate("window.away()") < 2


def test_updates_lost_while_the_worker_restarted_are_read_once(page):
    page.evaluate("window.arrive(200)")
    rest(page)
    page.evaluate("window.reads.length=0;window.missed(7);window.connect();window.repair()")
    page.wait_for_function("!window.held().loading && window.held().total===247")
    assert len(page.evaluate("window.reads.filter(r=>!r.history_after&&!r.history_before)")) == 1
    # The update after the read follows it, and the view goes on following.
    page.evaluate("window.arrive(3)")
    page.get_by_role("button", name="Jump to latest", exact=True).or_(page.locator('[data-msg-slot="t249_reply"]')).first.wait_for()
    if page.get_by_role("button", name="Jump to latest", exact=True).count():
        page.get_by_role("button", name="Jump to latest", exact=True).click()
    page.wait_for_function("window.inView().some(r=>r.id==='t249_reply'&&r.drawn)")


def test_another_branch_replaces_the_window_and_grows_in_turn(page):
    page.evaluate("window.arrive(200)")
    rest(page)
    page.evaluate("window.open_(60,'b')")
    page.wait_for_function("window.inView().some(r=>r.id==='bt59_reply'&&r.drawn)")
    assert page.locator('[data-msg-slot^="t"]').count() == 0
    page.evaluate("window.arrive(200)")
    rest(page)
    held = page.evaluate("window.held()")
    assert held["rows"] <= MOST_TURNS * 2 and held["total"] == 260
    assert page.evaluate("window.away()") < 2
    assert_view_is_drawn(page)


def test_rows_are_articles_in_order_for_keyboards_and_screen_readers(page):
    page.evaluate("window.arrive(200)")
    rest(page)
    page.locator("#chatArea").focus()
    page.keyboard.press("PageUp")
    page.wait_for_function("window.away()>200")
    page.wait_for_function("window.inView().every(r=>r.drawn)")
    page.keyboard.press("End")
    page.wait_for_function("window.away()<2")
    names = page.evaluate("[...document.querySelectorAll('[role=article]')].map(e=>e.closest('[data-msg-slot]').dataset.msgSlot)")
    numbers = [int(name[1:].split("_")[0]) for name in names]
    assert numbers == sorted(numbers) and numbers[-1] == 239
    # A control the reader is on stays, however far the view goes.
    page.evaluate("document.querySelector('[data-msg-slot=\"t239_reply\"] button').focus()")
    page.evaluate("document.getElementById('chatArea').scrollTop-=6000")
    rest(page)
    assert page.evaluate("window.inView().every(r=>r.drawn&&r.id!=='t239_reply')")
    assert page.evaluate("document.activeElement.closest('[data-msg-slot]')?.dataset.msgSlot") == "t239_reply"


def test_an_open_edit_keeps_its_row_while_turns_arrive(page):
    page.evaluate("window.arrive(10)")
    # What a message being edited looks like to the window (user-bubble.tsx).
    scroll_to_row(page, "t30")
    page.evaluate("""()=>{const m=document.querySelector('[data-msg-slot="t30"] .message');m.classList.add('is-editing');window.edited=m;}""")
    page.evaluate("window.arrive(200)")
    rest(page)
    assert page.evaluate("window.edited.isConnected")
    page.evaluate("window.edited.classList.remove('is-editing')")
    page.evaluate("document.getElementById('chatArea').scrollTop=1e9")
    rest(page)
    page.evaluate("window.arrive(30)")
    rest(page)
    assert page.evaluate("window.held().rows") <= MOST_TURNS * 2


def test_a_very_long_reply_is_skipped_off_screen_and_still_whole(page):
    page.add_style_tag(path=str(ROOT / "apps/web/app/styles/chat/messages/bubbles.css"))
    said = "\n\n".join(f"Paragraph {n} of a long reply, with enough words in it to take more than one line of a phone." for n in range(400))
    page.evaluate("""text=>window.arrive(1,{status:'running',content:text,blocks:[{type:'text',id:'text:0',text}]})""", said)
    rest(page)
    reply = '[data-msg-slot="t40_reply"] .chat-text'
    parts = """sel=>[...document.querySelectorAll(sel+' .md-rendered')].map(e=>({written:e.hasAttribute('data-written'),height:e.offsetHeight}))"""
    before = page.evaluate(parts, reply)
    assert [part["written"] for part in before] == [True] * 9 + [False]
    whole = page.evaluate("sel=>document.querySelector(sel).offsetHeight", reply)
    # Skipped, a part stands at the height it has when it is drawn.
    page.evaluate("document.querySelectorAll('[data-written]').forEach(e=>{e.style.contentVisibility='visible'})")
    assert page.evaluate(parts, reply) == before
    assert page.evaluate("sel=>document.querySelector(sel).offsetHeight", reply) == whole
    page.evaluate("document.querySelectorAll('[data-written]').forEach(e=>{e.style.contentVisibility=''})")
    # Selecting and copying it takes every word, and a word in the middle is found.
    copied = page.evaluate("""sel=>{const s=getSelection();s.selectAllChildren(document.querySelector(sel));const t=s.toString();s.removeAllRanges();return t;}""", reply)
    assert copied.split() == said.split()
    assert page.evaluate("window.find('Paragraph 187 of')")
    assert "Paragraph 187" in page.evaluate("getSelection().anchorNode.data")
    page.evaluate("getSelection().removeAllRanges()")
    # A new width wraps the skipped parts anew, and the end stays in view.
    page.evaluate("document.getElementById('chatArea').scrollTop=1e9")
    rest(page)
    page.evaluate("document.getElementById('chatArea').style.width='300px'")
    page.wait_for_timeout(400)
    narrow = page.evaluate(parts, reply)
    assert all(now["height"] > was["height"] for now, was in zip(narrow, before))
    assert page.evaluate("window.away()") < 2
    page.evaluate("document.querySelectorAll('[data-written]').forEach(e=>{e.style.contentVisibility='visible'})")
    assert page.evaluate(parts, reply) == narrow
