import assert from 'node:assert/strict';
import test, { after } from 'node:test';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';

import { scratchDir } from "../../scratch-dir.mjs";

const root = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));
const dir = scratchDir(root, "history-test");
await build({absWorkingDir:root,stdin:{contents:`
export {loadOlderSessionHistory,loadSessionData,disposeConversationListReads} from './lib/runtime-bridge/session/conversations';
export {isWsRequestPending} from './lib/net/ws/ws-request';
export {persistBranchSettings,pendingBranchSettings} from './lib/agents/branch-settings';
export {forgetSessionAndRefocus} from './lib/tabs/navigation/open-session';
export {handleViewClosed} from './lib/runtime-bridge/session/transcript-updates';
export {acceptSessionLoad,requestSessionLoad,disposeSessionLoads} from './lib/runtime-bridge/session/session-load';
export {seedTurnWindow,loadSessionHistoryWindow,registerHistoryViewport,retrySessionHistory} from './lib/runtime-bridge/session/session-history-loader';
export { setSocket } from './lib/net/ws/socket';
export {useSessionStore,selectRow} from './lib/session-store';
export {createHistoryFragmentDecoder} from './lib/chat/transcript/model/history-fragments';
export {acceptRunFrame} from "./lib/chat/decisions/run-seq";
export {holdsHistoryWindow,registerSessionHistory,updateSessionHistory,useSessionHistory} from './lib/chat/history/session-history';
export {peekTakeLatest,lastSettledTakeLatest} from './lib/chat/history/chat-scroll';
export {setFollowLock} from './lib/chat/history/history-viewport';
export {useCenterTabs} from './lib/tabs/center-tabs-store';
`,resolveDir:root},bundle:true,format:'esm',platform:'node',packages:'external',tsconfig:join(root,'tsconfig.json'),outfile:join(dir,'test.mjs')});
const fragment=(decoder,data)=>decoder.receive(JSON.stringify({type:'history_fragment',data}));
const {disposeConversationListReads,persistBranchSettings,pendingBranchSettings,forgetSessionAndRefocus,acceptSessionLoad,requestSessionLoad,handleViewClosed,isWsRequestPending,disposeSessionLoads,seedTurnWindow,peekTakeLatest,lastSettledTakeLatest,setFollowLock,registerHistoryViewport,retrySessionHistory,loadSessionHistoryWindow,loadOlderSessionHistory,loadSessionData,setSocket,useSessionStore,selectRow,createHistoryFragmentDecoder,registerSessionHistory,updateSessionHistory,useSessionHistory,holdsHistoryWindow,useCenterTabs}=await import(pathToFileURL(join(dir,'test.mjs')));
test('large Unicode response is dispatched only when all ordered fragments arrive',()=>{
 const decoder=createHistoryFragmentDecoder();
 const original=JSON.stringify({type:'session_loaded',data:{id:'s',messages:['中文😀'.repeat(500000)]}});
 const parts=[];for(let i=0;i<original.length;i+=16384)parts.push(original.slice(i,i+16384));
 for(let i=0;i<parts.length;i++) {
  const result=fragment(decoder,{id:'x',index:i,text:parts[i],final:i===parts.length-1});
  assert.deepEqual(result,i===parts.length-1?[original]:[]);
 }
});
test('socket replacement discards partial history and rejects out-of-order continuation',()=>{
 const decoder=createHistoryFragmentDecoder();
 fragment(decoder,{id:'x',index:0,text:'old',final:false});decoder.clear();
 assert.throws(()=>fragment(decoder,{id:'x',index:1,text:'tail',final:true}));
 assert.deepEqual(fragment(decoder,{id:'fresh',index:0,text:'new',final:true}),['new']);
});
test('old history response cannot change a reloaded or different conversation',()=>{
 registerSessionHistory('a',{head_id:'head-a',before:'old-a'});
 const generation=useSessionHistory.getState().pages.a.generation;
 registerSessionHistory('b',{head_id:'head-b',before:'old-b'});
 registerSessionHistory('a',{head_id:'new-head',before:'new-old'});
 assert.equal(updateSessionHistory('a',generation,{before:null}),false);
 assert.equal(useSessionHistory.getState().pages.a.before,'new-old');
 assert.equal(useSessionHistory.getState().pages.b.before,'old-b');
});

function turnSocket(){
 class Socket extends EventTarget { static OPEN=1;readyState=1;sent=[];send(text){const m=JSON.parse(text);if(m.action!=='close_view')this.sent.push(m);} }
 globalThis.WebSocket=Socket;globalThis.window ??= new EventTarget();
 const ws=new Socket();setSocket(ws);
 const reply=(data)=>ws.dispatchEvent(new MessageEvent('message',{data:JSON.stringify({type:'session_history_page',data:{action:'load_session',request_id:ws.sent.at(-1).request_id,...data}})}));
 return {ws,reply};
}
const turn=(id,fields={})=>({id,rows:[{id,role:'assistant',rowKind:'assistant',content:`${id} from the page`,status:'done',...fields}]});
const turnWindow=(start,end,total,extra={})=>({head_id:'head',revision:4,start,end,total,before:start?`t${start}`:null,after:end<total?`t${end-1}`:null,...extra});
function openTurns(id,turns,window,rows=turns.flatMap(t=>t.rows)){
 useSessionStore.setState({ currentSessionId: 'other' });
 useSessionStore.getState().applyRead(id,rows);seedTurnWindow(id,turns,window);registerSessionHistory(id,window);
}
test('an older page lands before the held rows, and a page answering an earlier read is dropped',async()=>{
 const {ws,reply}=turnSocket();const id='older-first';
 openTurns(id,[turn('t10')],turnWindow(10,11,20,{before:'t10'}));
 const load=loadOlderSessionHistory(id);
 reply({id,turns:[turn('t9')],window:turnWindow(9,10,20)});
 assert.equal(await load,undefined);
 assert.deepEqual(useSessionStore.getState().messageOrder[id],['t9','t10']);
 assert.equal(useSessionStore.getState().currentSessionId,'other');
 const stale=loadOlderSessionHistory(id);
 registerSessionHistory(id,turnWindow(10,11,20,{before:'t10',revision:9}));
 reply({id,turns:[turn('stale')],window:turnWindow(8,9,20)});
 await stale;
 assert.equal(selectRow(id,'stale')(useSessionStore.getState()),undefined);
 assert.equal(useSessionHistory.getState().pages[id].revision,9);
 setSocket(null);
});

test('a first read completes before interleaved terminal updates are applied',()=>{
 useSessionStore.setState({ currentSessionId: 'other' });
 const id='fragment-live';
 loadSessionData({id,turns:[turn('running-row',{content:'initial',status:'running'})],window:turnWindow(0,1,1)});
 const decoder=createHistoryFragmentDecoder();
 const read=JSON.stringify({type:'session_loaded',data:{id,turns:[turn('running-row',{content:'read-old',status:'running'})],window:turnWindow(0,1,1)}});
 const cut=Math.floor(read.length/2);
 assert.deepEqual(fragment(decoder,{id:'read',index:0,text:read.slice(0,cut),final:false}),[]);
 assert.deepEqual(decoder.receive(JSON.stringify({type:'terminal',data:'terminal-result'})),[]);
 for(const wire of fragment(decoder,{id:'read',index:1,text:read.slice(cut),final:true})) {
  const message=JSON.parse(wire);
  if(message.type==='session_loaded')loadSessionData(message.data);
  else useSessionStore.getState().applyRead(id,[{id:'running-row',role:'assistant',rowKind:'assistant',content:message.data,status:'done'}]);
 }
 assert.equal(selectRow(id,'running-row')(useSessionStore.getState()).content,'terminal-result');
});
test('interleaved snapshots retain first-fragment order and clear deferred notifications on disconnect',()=>{
 const decoder=createHistoryFragmentDecoder();
 assert.deepEqual(fragment(decoder,{id:'a',index:0,text:'A',final:false}),[]);
 assert.deepEqual(fragment(decoder,{id:'b',index:0,text:'B',final:true}),[]);
 assert.deepEqual(decoder.receive('"notification"'),[]);
 assert.deepEqual(fragment(decoder,{id:'a',index:1,text:'!',final:true}),['A!','B','"notification"']);
 fragment(decoder,{id:'c',index:0,text:'old',final:false});decoder.receive('"old-live"');decoder.clear();
 assert.deepEqual(decoder.receive('"fresh"'),['"fresh"']);
});

test('visiting many chats keeps at most four windows; removing a chat releases its window',t=>{
 const storageDescriptor=Object.getOwnPropertyDescriptor(globalThis,'localStorage');
 Object.defineProperty(globalThis,'localStorage',{configurable:true,value:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}});
 t.after(()=>storageDescriptor?Object.defineProperty(globalThis,'localStorage',storageDescriptor):delete globalThis.localStorage);
 for(let i=0;i<10;i++)openTurns(`cache-${i}`,[turn(`row-${i}`)],turnWindow(0,1,1));
 assert.ok(Object.entries(useSessionStore.getState().messageOrder).filter(([id,ids])=>id.startsWith('cache-')&&ids.length).length<=4);
 useSessionStore.getState().removeConversation('cache-9');
 assert.equal(useSessionHistory.getState().pages['cache-9'],undefined);
});

test('latest waits for a pending page instead of dropping the navigation intent',async()=>{
 const {ws,reply}=turnSocket();const id='queued';
 openTurns(id,[turn('t50')],turnWindow(50,51,1000,{before:'t50',after:'t50'}));
 const older=loadOlderSessionHistory(id);const latest=loadSessionHistoryWindow(id,'latest');
 assert.equal(ws.sent.length,1);
 reply({id,turns:[turn('t49')],window:turnWindow(49,50,1000)});
 await older;await new Promise(resolve=>setImmediate(resolve));
 assert.equal(ws.sent.length,2);assert.equal(ws.sent[1].history_latest,true);
 reply({id,turns:[turn('t999')],window:turnWindow(999,1000,1000)});
 await latest;assert.deepEqual(useSessionStore.getState().messageOrder[id],['t999']);setSocket(null);
});

test('a newest page nobody asked for hands its placement to the stick hook as a take-latest note',async t=>{
 const {ws,reply}=turnSocket();t.after(()=>setSocket(null));
 const id='renewed-latest';
 openTurns(id,[turn('t50')],turnWindow(50,51,1000,{before:'t50',after:'t50'}));
 // A viewport with no readable row: the retry has no anchor and asks for the newest page.
 const area={scrollTop:2000,scrollHeight:5000,isConnected:true,dispatchEvent(){},getBoundingClientRect:()=>({top:0}),querySelectorAll:()=>[]};
 const release=registerHistoryViewport(id,area,id);t.after(release);
 const before=peekTakeLatest(id,id)?.generation ?? 0;
 let retry=retrySessionHistory(id);
 assert.equal(ws.sent.at(-1).history_latest,true);
 reply({id,turns:[turn('t999')],window:turnWindow(999,1000,1000)});
 assert.equal(await retry,true);await new Promise(resolve=>setImmediate(resolve));
 const note=peekTakeLatest(id,id);
 assert.ok(note && note.generation>before,'the hook is told to take the latest');
 assert.ok(note.generation>lastSettledTakeLatest(id,id),'the note is still waiting to be applied');
 assert.equal(area.scrollTop,2000,'the loader itself pins nothing');
 // A Jump or a send holds the follow lock and places the view itself: no second note.
 setFollowLock(id,true);t.after(()=>setFollowLock(id,false));
 retry=retrySessionHistory(id);
 reply({id,turns:[turn('t999')],window:turnWindow(999,1000,1000)});
 assert.equal(await retry,true);await new Promise(resolve=>setImmediate(resolve));
 assert.equal(peekTakeLatest(id,id).generation,note.generation);
});

test('a protocol 3 page reply takes the page\'s rows, keeps rows outside the page and adds no row at the tail',async()=>{
 const {ws,reply}=turnSocket();const id='v3-page';
 openTurns(id,[turn('t10')],turnWindow(10,11,20,{before:'t10',after:'t10'}));
 const load=loadSessionHistoryWindow(id,'older');
 assert.equal(ws.sent.at(-1).history_before,'t10');assert.equal(ws.sent.at(-1).history_snapshot,undefined);assert.equal(ws.sent.at(-1).history_head,undefined);
 // Something appended and streaming after the request, neither in the page.
 const held=selectRow(id,'t10')(useSessionStore.getState());
 useSessionStore.getState().applyRead(id,[held,{id:'open',role:'assistant',content:'streaming',status:'streaming'}]);
 reply({id,turns:[turn('t8'),turn('open',{content:'stream',status:'running'}),turn('t9')],window:turnWindow(7,10,20)});
 assert.equal(await load,true);
 const state=useSessionStore.getState();
 assert.deepEqual(state.messageOrder[id],['t8','open','t9','t10']);
 // The server holds the session's updates while it sends the page, so the page's row is current.
 assert.equal(selectRow(id,'open')(state).content,'stream');
 assert.equal(selectRow(id,'t10')(state).content,held.content,'a held row outside the page is untouched');
 assert.equal(useSessionHistory.getState().pages[id].revision,4);
 setSocket(null);
});
test('a protocol 3 page replaces a row that did not change during the read',async()=>{
 const {reply}=turnSocket();const id='v3-fresh';
 openTurns(id,[turn('t10'),turn('t11',{content:'old',status:'running'})],turnWindow(10,12,20));
 const load=loadSessionHistoryWindow(id,'around','t11');
 reply({id,turns:[turn('t10'),turn('t11',{content:'new',status:'done'})],window:turnWindow(10,12,20)});
 assert.equal(await load,true);
 assert.equal(selectRow(id,'t11')(useSessionStore.getState()).content,'new');
 setSocket(null);
});
test('a page that touches nothing held is dropped and the window stays',async()=>{
 const {reply}=turnSocket();const id='v3-gap';
 openTurns(id,[turn('t10')],turnWindow(10,11,20,{before:'t10'}));
 const load=loadSessionHistoryWindow(id,'older');
 reply({id,turns:[turn('t2')],window:turnWindow(2,3,20)});
 assert.equal(await load,false);
 assert.deepEqual(useSessionStore.getState().messageOrder[id],['t10']);
 assert.equal(useSessionHistory.getState().pages[id].loading,false);
 setSocket(null);
});
test('an unknown cursor does one first read instead of retrying the same cursor',async t=>{
 const {ws,reply}=turnSocket();const id='v3-cursor';
 t.after(() => disposeSessionLoads(ws));
 openTurns(id,[turn('t10')],turnWindow(10,11,20,{before:'t10'}));
 const load=loadSessionHistoryWindow(id,'around','gone');
 const before=ws.sent.length;
 reply({id,error_code:'cursor_not_on_branch'});
 assert.equal(await load,false);
 assert.equal(ws.sent.length,before+1);
 assert.equal(ws.sent.at(-1).action,'load_session');assert.equal(ws.sent.at(-1).history_around,undefined);
 setSocket(null);
});
for (const snapshot of ['present', 'missing', 'other-session']) {
 test(`a first turn window keeps no raw rows and requests only missing branch metadata (${snapshot})`, t => {
  const {ws}=turnSocket();
  t.after(()=>{disposeConversationListReads(ws);setSocket(null);});
  const id=`v3-open-${snapshot}`;
  useSessionStore.setState({ currentSessionId: 'other' });
  const branches=snapshot==='missing' ? undefined : {
   session_id:snapshot==='present' ? id : 'different-conversation',branches:[],
  };
  loadSessionData({id,turns:[turn('t1')],window:turnWindow(1,2,2),graph:[],head_id:'t1',branches});
  assert.deepEqual(useSessionStore.getState().messageOrder[id],['t1']);
  assert.equal(useSessionStore.getState().conversations[id].messages,undefined);
  assert.equal(useSessionStore.getState().conversations[id].turns,undefined);
  assert.equal(holdsHistoryWindow(useSessionHistory.getState().pages[id]),true);
  assert.equal(holdsHistoryWindow(undefined),false);
  assert.deepEqual(ws.sent,snapshot==='present' ? [] : [
   {action:'list_branches',session_id:id,include_graph:false},
  ]);
 });
}
test('a chat trimmed from the client closes its view on the server',t=>{
 const storageDescriptor=Object.getOwnPropertyDescriptor(globalThis,'localStorage');
 Object.defineProperty(globalThis,'localStorage',{configurable:true,value:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}});
 t.after(()=>storageDescriptor?Object.defineProperty(globalThis,'localStorage',storageDescriptor):delete globalThis.localStorage);
 const closed=[];
 class Socket extends EventTarget {static OPEN=1;readyState=1;send(text){const m=JSON.parse(text);if(m.action==='close_view')closed.push(m.view);}}
 globalThis.WebSocket=Socket;setSocket(new Socket());t.after(()=>setSocket(null));useSessionStore.setState({ currentSessionId: 'other' });
 for(let i=0;i<10;i++)loadSessionData({id:`v3-close-${i}`,turns:[turn(`close-${i}`)],window:turnWindow(0,1,1),graph:[],head_id:`close-${i}`});
 assert.ok(closed.includes('v3-close-0'));
});
test('leftover rows are no window, and trimming a chat forgets its window',t=>{
 const storageDescriptor=Object.getOwnPropertyDescriptor(globalThis,'localStorage');
 Object.defineProperty(globalThis,'localStorage',{configurable:true,value:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}});
 t.after(()=>storageDescriptor?Object.defineProperty(globalThis,'localStorage',storageDescriptor):delete globalThis.localStorage);
 useSessionStore.getState().applyRead('v3-leftover',[{id:'x',role:'assistant',content:'tail',status:'running'}]);
 assert.equal(holdsHistoryWindow(useSessionHistory.getState().pages['v3-leftover']),false);
 for(let i=0;i<10;i++)openTurns(`v3-trim-${i}`,[turn(`row-${i}`)],turnWindow(0,1,1));
 const left=Object.keys(useSessionHistory.getState().pages).filter(id=>id.startsWith('v3-trim-'));
 assert.ok(left.length<=4,'a trimmed chat reads again on its next open');
});

test('opening a held conversation again keeps the older pages it read and their rows',async()=>{
 const {ws,reply}=turnSocket();const id='reopen-held';
 openTurns(id,[turn('t10')],turnWindow(10,11,11,{before:'t10'}));
 const load=loadOlderSessionHistory(id);
 reply({id,turns:[turn('t9')],window:turnWindow(9,10,11)});
 await load;
 loadSessionData({id,turns:[turn('t10',{content:'t10 again'})],window:turnWindow(10,11,11,{before:'t10',revision:6}),graph:[],head_id:'t10'});
 assert.deepEqual(useSessionStore.getState().messageOrder[id],['t9','t10']);
 assert.equal(selectRow(id,'t10')(useSessionStore.getState()).content,'t10 again');
 const page=useSessionHistory.getState().pages[id];
 assert.equal(page.before,'t9');assert.equal(page.start,9);assert.equal(page.revision,6);
 setSocket(null);
});
test('conversations open in tabs keep their windows past the four others keep',t=>{
 const storageDescriptor=Object.getOwnPropertyDescriptor(globalThis,'localStorage');
 Object.defineProperty(globalThis,'localStorage',{configurable:true,value:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}});
 t.after(()=>storageDescriptor?Object.defineProperty(globalThis,'localStorage',storageDescriptor):delete globalThis.localStorage);
 const saved=useCenterTabs.getState().tabs;t.after(()=>useCenterTabs.setState({tabs:saved}));
 useCenterTabs.setState({tabs:Array.from({length:6},(_,i)=>({id:`tab-${i}`,kind:'session',sessionId:`tabbed-${i}`,title:''}))});
 for(let i=0;i<6;i++)openTurns(`tabbed-${i}`,[turn(`tabbed-row-${i}`)],turnWindow(0,1,1));
 for(let i=0;i<6;i++)openTurns(`untabbed-${i}`,[turn(`untabbed-row-${i}`)],turnWindow(0,1,1));
 const pages=useSessionHistory.getState().pages;
 for(let i=0;i<6;i++)assert.ok(holdsHistoryWindow(pages[`tabbed-${i}`]),`tabbed-${i} is kept`);
 assert.ok(Object.keys(pages).filter(id=>id.startsWith('untabbed-')).length<4);
});

const runProbe = (sid, seq, task = null) => JSON.stringify({
  type: 'run_state',
  data: { session_id: sid, run_active: !!task, run_task: task, running_branches: [], run_seq: seq },
});

test('a heartbeat and a numbered probe can complete during a fragmented read without reviving the older run', async () => {
  const { acceptRunFrame } = await import(pathToFileURL(join(dir, 'test.mjs')));
  const decoder = createHistoryFragmentDecoder();
  for (let i = 0; i < 100; i++) {
    const id = 'slow-' + i;
    const task = { msg_id: 'm', execution_id: 'e', status_version: 7 };
    const read = JSON.stringify({ type: 'session_loaded', data: { id, run_seq: 41, run_active: true, run_task: task } });
    const progress = JSON.stringify({ type: 'chat_response', data: { session_id: id, type: 'progress' } });
    assert.deepEqual(fragment(decoder, { id, index: 0, text: read.slice(0, 21), final: false }), []);
    assert.deepEqual(decoder.receive(progress), []);
    for (const wire of ['{"type":"pong"}', runProbe(id, 42, task), runProbe(id, 43)]) {
      const msg = JSON.parse(wire);
      assert.deepEqual(decoder.receive(wire, msg), [wire]);
      if (msg.type === 'run_state') assert.equal(acceptRunFrame(msg.data.session_id, msg.data.run_seq), true);
    }
    const drained = fragment(decoder, { id, index: 1, text: read.slice(21), final: true });
    assert.deepEqual(drained, [read, progress]);
    const stale = JSON.parse(drained[0]).data;
    assert.equal(acceptRunFrame(stale.id, stale.run_seq), false);
  }
});

test('numbered probes preserve the order of pending acknowledgements, user messages, execution and terminal updates', () => {
  const task = { msg_id: 'm', execution_id: 'e', status_version: 7 };
  for (const ordered of [
    { type: 'chat_ack', data: { session_id: 's', msg_id: 'm' } },
    { type: 'chat_response', data: { type: 'user_message', session_id: 's', msg_id: 'm' } },
    { type: 'transcript_update', data: { session_id: 's', changes: [] } },
    { type: 'execution.updated', execution: { ...task, session_id: 's', status: 'running' } },
    { type: 'running_task', data: { ...task, session_id: 's', run_seq: 21 } },
    { type: 'running_task_clear', data: { ...task, session_id: 's', run_seq: 22 } },
    { type: 'chat_response', data: { session_id: 's', type: 'result' } },
    { type: 'context_stats', data: { session_id: 's', request_id: 'request' } },
  ]) {
    const decoder = createHistoryFragmentDecoder();
    const barrier = JSON.stringify(ordered);
    const probe = runProbe('s', 23);
    const later = runProbe('s', 24, { ...task, msg_id: 'next' });
    assert.deepEqual(fragment(decoder, { id: 'r', index: 0, text: 'A', final: false }), []);
    for (const wire of [barrier, probe, later]) assert.deepEqual(decoder.receive(wire), []);
    assert.deepEqual(decoder.receive('{"type":"pong"}'), ['{"type":"pong"}']);
    assert.deepEqual(fragment(decoder, { id: 'r', index: 1, text: 'B', final: true }), ['AB', barrier, probe, later]);
    assert.deepEqual(decoder.receive(probe), [probe]);
  }
});

test('malformed, unnumbered and request-correlated run states keep transfer order', () => {
  for (const patch of [
    { run_seq: undefined }, { run_seq: false }, { run_seq: 0 }, { run_seq: -1 }, { run_seq: 1.5 },
    { run_seq: 2 ** 53 }, { session_id: '' }, { run_active: 'yes' }, { request_id: 'r' },
    { run_active: true, run_task: null }, { run_task: { msg_id: 'stale' } },
    { run_active: true, run_task: {} }, { run_active: true, run_task: { msg_id: '' } },
  ]) {
    const message = JSON.parse(runProbe('s', 21));
    const wire = JSON.stringify({ ...message, data: { ...message.data, ...patch } });
    const decoder = createHistoryFragmentDecoder();
    fragment(decoder, { id: 'r', index: 0, text: 'A', final: false });
    assert.deepEqual(decoder.receive(wire), []);
    assert.deepEqual(fragment(decoder, { id: 'r', index: 1, text: 'B', final: true }), ['AB', wire]);
  }
});

test('the last navigation while a page is loading replaces all earlier targets', async t => {
  const {ws, reply} = turnSocket();
  t.after(() => setSocket(null));
  const id = 'rapid-navigation';
  openTurns(id, [turn('t50')], turnWindow(50, 51, 1000));
  const older = loadOlderSessionHistory(id);
  const targets = Array.from({length: 12}, (_, n) => loadSessionHistoryWindow(id, 'around', 't' + n));
  const latest = loadSessionHistoryWindow(id, 'latest');
  reply({id, turns: [turn('t49')], window: turnWindow(49, 50, 1000)});
  await older;
  // Also drain redundant requests on a failing implementation.
  for (let n = 1; n <= targets.length + 1; n++) {
    await new Promise(setImmediate);
    if (ws.sent.length <= n) break;
    reply({id, turns: [turn('t999')], window: turnWindow(999, 1000, 1000)});
  }
  assert.equal(await latest, true);
  assert.deepEqual(ws.sent.slice(1).map(r => r.history_around ?? r.history_latest), [true]);
  assert.deepEqual(await Promise.all(targets), targets.map(() => false));
  assert.deepEqual(useSessionStore.getState().messageOrder[id], ['t999']);
});

test('a waiting navigation cannot send on the replacement connection', async t => {
  const first = turnSocket();
  t.after(() => setSocket(null));
  const id = 'reconnect-navigation';
  openTurns(id, [turn('a')], turnWindow(20, 21, 80));
  const older = loadOlderSessionHistory(id);
  const waiting = loadSessionHistoryWindow(id, 'around', 'gone');
  disposeSessionLoads(first.ws);
  const second = turnSocket();
  first.ws.dispatchEvent(new Event('close'));
  await older;
  await new Promise(setImmediate);
  if (second.ws.sent.length) second.ws.dispatchEvent(new Event('close'));
  assert.equal(await waiting, false);
  assert.equal(second.ws.sent.length, 0);
});

test('retiring a socket releases the pending page without waiting for a close event', async t => {
  const { ws, reply } = turnSocket();
  t.after(() => setSocket(null));
  const id = 'retired-page';
  openTurns(id, [turn('a')], turnWindow(10, 11, 11));
  const page = loadSessionHistoryWindow(id, 'older');
  const { request_id } = ws.sent.at(-1);
  assert.equal(isWsRequestPending(request_id, 'load_session'), true);
  disposeSessionLoads(ws);
  const waiting = isWsRequestPending(request_id, 'load_session');
  reply({id, turns: [turn('retired')], window: turnWindow(9, 10, 11)});
  assert.equal(waiting, false);
  assert.equal(await page, false);
  assert.equal(useSessionHistory.getState().pages[id].loading, false);
  assert.deepEqual(useSessionStore.getState().messageOrder[id], ['a']);
});

test('a closed view releases its own reads and reopens immediately on the same socket', async t => {
  const { ws, reply } = turnSocket();
  t.after(() => { disposeSessionLoads(ws); setSocket(null); });
  const id = 'reopened', other = 'still-visible';
  openTurns(id, [turn('a')], turnWindow(10, 11, 11));
  openTurns(other, [turn('t10')], turnWindow(10, 11, 11));
  const previous = loadSessionHistoryWindow(id, 'older');
  const waiting = loadSessionHistoryWindow(id, 'around', 'discarded');
  const peer = loadSessionHistoryWindow(other, 'older');
  const [old, neighbor] = ws.sent;
  handleViewClosed(id);
  const released = !isWsRequestPending(old.request_id, 'load_session');
  openTurns(id, [turn('b')], turnWindow(10, 11, 11));
  const current = loadSessionHistoryWindow(id, 'around', 't5');
  await new Promise(setImmediate);
  assert.equal(released, true);
  assert.equal(isWsRequestPending(neighbor.request_id, 'load_session'), true);
  assert.deepEqual(ws.sent.filter(m => m.session_id === id).map(m => m.history_around ?? m.history_before), ['t10', 't5']);
  assert.deepEqual(await Promise.all([previous, waiting]), [false, false]);
  reply({ id, request_id: old.request_id, turns: [turn('t9')], window: turnWindow(9, 10, 11) });
  assert.equal(isWsRequestPending(ws.sent.at(-1).request_id, 'load_session'), true);
  reply({ id, turns: [turn('t5')], window: turnWindow(5, 6, 11) });
  reply({ id: other, request_id: neighbor.request_id, turns: [turn('t9')], window: turnWindow(9, 10, 11) });
  assert.deepEqual(await Promise.all([current, peer]), [true, true]);
  assert.deepEqual(useSessionStore.getState().messageOrder[id], ['t5']);
  assert.deepEqual(useSessionStore.getState().messageOrder[other], ['t9', 't10']);
});

test('removing a conversation also retires its outstanding history page', async t => {
  const { ws } = turnSocket();
  t.after(() => { disposeSessionLoads(ws); setSocket(null); });
  const id = 'removed-page';
  openTurns(id, [turn('t10')], turnWindow(10, 11, 11));
  const page = loadSessionHistoryWindow(id, 'older');
  const { request_id } = ws.sent.at(-1);
  useSessionStore.getState().removeConversation(id);
  await new Promise(setImmediate);
  assert.equal(isWsRequestPending(request_id, 'load_session'), false);
  assert.equal(await page, false);
  assert.equal(useSessionHistory.getState().pages[id], undefined);
});

test('closing also drops an unanswered whole read and its pending refresh before a new visit', t => {
  const { ws } = turnSocket();
  t.after(() => { disposeSessionLoads(ws); setSocket(null); });
  const id = 'closed-refresh', other = 'other-refresh';
  const start = (session_id, refresh = false) => requestSessionLoad({action: 'load_session', session_id}, refresh);
  openTurns(id, [turn('a')], turnWindow(10, 11, 11));
  start(id);
  start(id, true);
  start(other);
  const [old, peer] = ws.sent;
  useSessionStore.getState().setTranscriptLoading(id);
  handleViewClosed(id);
  assert.equal(useSessionStore.getState().transcriptReadStatus[id], undefined);
  assert.equal(useSessionStore.getState().transcriptLoadingId, null);
  assert.equal(useSessionStore.getState().transcriptReadStatus[other], 'loading');
  start(id);
  assert.equal(ws.sent.length, 3);
  const applied = [];
  const answer = wire => acceptSessionLoad(ws, {id: wire.session_id, request_id: wire.request_id}, data => applied.push(data.id));
  assert.equal(answer(old), false);
  assert.equal(answer(peer), true);
  assert.equal(answer(ws.sent[2]), true);
  assert.deepEqual(applied, [other, id]);
  assert.equal(ws.sent.length, 3);
});

test('each server close of a visible view starts a new read without waiting for the old reply', t => {
  const { ws } = turnSocket();
  const id = 'visible-refresh';
  const previous = useSessionStore.getState().currentSessionId;
  t.after(() => {
    useSessionStore.getState().setCurrentConv(previous);
    disposeSessionLoads(ws);
    setSocket(null);
  });
  useSessionStore.getState().setCurrentConv(id);
  requestSessionLoad({action: 'load_session', session_id: id});
  const answer = wire => acceptSessionLoad(ws, {id, request_id: wire.request_id}, () => {});
  for (let n = 0; n < 100; n++) {
    const obsolete = ws.sent.at(-1);
    handleViewClosed(id);
    assert.equal(ws.sent.length, n + 2);
    assert.equal(answer(obsolete), false);
    assert.equal(useSessionStore.getState().transcriptReadStatus[id], 'loading');
  }
  assert.equal(answer(ws.sent.at(-1)), true);
  assert.equal(useSessionStore.getState().transcriptReadStatus[id], 'ready');
});

test('forgetting a session before the first window retires only that read and preserves its visible peer', t => {
  const { ws } = turnSocket();
  t.after(() => { disposeSessionLoads(ws); setSocket(null); });
  const id = 'first-visit-removed', peer = 'visible-peer';
  useSessionStore.setState({ currentSessionId: 'other' });
  useSessionStore.getState().upsertConversation({id, title: 'First'});
  useSessionStore.getState().upsertConversation({id: peer, title: 'Peer'});
  const release = registerHistoryViewport(peer, {}, 'peer:' + peer);
  t.after(release);
  const start = session_id => requestSessionLoad({action: 'load_session', session_id});
  const answer = (wire, row) => acceptSessionLoad(ws, {
    id: wire.session_id, request_id: wire.request_id, graph: [], head_id: row,
    turns: [turn(row)], window: turnWindow(0, 1, 1),
  }, loadSessionData);
  start(id);
  start(peer);
  const [old, neighbor] = ws.sent;
  assert.equal(useSessionHistory.getState().pages[id], undefined);
  forgetSessionAndRefocus(id);
  const afterDelete = useSessionStore.getState().transcriptReadStatus[id];
  assert.equal(useSessionStore.getState().transcriptReadStatus[peer], 'loading');
  start(id);
  const stale = answer(old, 'stale');
  assert.deepEqual({afterDelete, stale, requests: ws.sent.length, rows: useSessionStore.getState().messageOrder[id]},
    {afterDelete: undefined, stale: false, requests: 3, rows: undefined});
  assert.equal(answer(neighbor, 'other-row'), true);
  assert.equal(answer(ws.sent[2], 'fresh'), true);
  assert.deepEqual(useSessionStore.getState().messageOrder[id], ['fresh']);
  assert.deepEqual(useSessionStore.getState().messageOrder[peer], ['other-row']);
});

function readAfterSettings(t, id) {
  const { ws } = turnSocket();
  t.after(() => { disposeSessionLoads(ws); setSocket(null); });
  useSessionStore.setState({ currentSessionId: 'other' });
  t.mock.method(globalThis, 'fetch', async () => Response.json({}));
  const before = globalThis.window;
  globalThis.window = Object.assign(new EventTarget(), {
    fetch: globalThis.fetch, location: new URL('http://localhost/chat'), history: {},
  });
  t.after(() => { globalThis.window = before; });
  useSessionStore.getState().upsertConversation({id, title: 'Waiting'});
  persistBranchSettings(id, {thinking: 'high'});
  const write = pendingBranchSettings(id);
  assert.ok(write);
  assert.equal(requestSessionLoad({action: 'load_session', session_id: id}), true);
  assert.equal(ws.sent.length, 0);
  return { ws, write };
}

test('deleting a session cancels a first read still waiting for its branch settings', async t => {
  const id = 'forgotten-settings';
  const { ws, write } = readAfterSettings(t, id);
  forgetSessionAndRefocus(id);
  await write;
  await new Promise(setImmediate);
  const accepted = ws.sent.length > 0 && acceptSessionLoad(ws, {
    id, request_id: ws.sent[0].request_id, graph: [], head_id: 'obsolete',
    turns: [turn('obsolete')], window: turnWindow(0, 1, 1),
  }, loadSessionData);
  assert.deepEqual({requests: ws.sent.length, accepted, rows: useSessionStore.getState().messageOrder[id]},
    {requests: 0, accepted: false, rows: undefined});
});

test('only the new visit can issue a read after the same branch settings settle', async t => {
  const id = 'reopened-settings';
  const { ws, write } = readAfterSettings(t, id);
  forgetSessionAndRefocus(id);
  useSessionStore.getState().upsertConversation({id, title: 'Reopened'});
  requestSessionLoad({action: 'load_session', session_id: id, history_latest: true});
  await write;
  await new Promise(setImmediate);
  assert.deepEqual(ws.sent.map(m => m.history_latest), [true]);
  assert.equal(acceptSessionLoad(ws, {id, request_id: ws.sent[0].request_id}, () => {}), true);
});

test('a deferred settings read never moves to a replacement connection', async t => {
  const { ws, write } = readAfterSettings(t, 'socket-settings');
  const next = turnSocket();
  t.after(() => disposeSessionLoads(next.ws));
  await write;
  await new Promise(setImmediate);
  assert.deepEqual([ws.sent.length, next.ws.sent.length], [0, 0]);
});

test('the newest settings and invalidation apply once before dispatch', async t => {
  const id = 'newer-settings';
  const { ws, write } = readAfterSettings(t, id);
  persistBranchSettings(id, {thinking: 'low'});
  const latest = pendingBranchSettings(id);
  assert.notEqual(latest, write);
  requestSessionLoad({action: 'load_session', session_id: id, history_latest: true}, true);
  await write;
  assert.equal(ws.sent.length, 0);
  await latest;
  await new Promise(setImmediate);
  assert.deepEqual(ws.sent.map(m => m.history_latest), [true]);
  assert.equal(acceptSessionLoad(ws, {id, request_id: ws.sent[0].request_id}, () => {}), true);
  assert.equal(ws.sent.length, 1);
});

test('an unsent settings read accepts no uncorrelated reply and retires with the socket', async t => {
  const id = 'unissued-settings';
  const { ws, write } = readAfterSettings(t, id);
  const accepted = acceptSessionLoad(ws, {id}, () => {});
  disposeSessionLoads(ws);
  await write;
  await new Promise(setImmediate);
  assert.equal(accepted, false);
  assert.equal(ws.sent.length, 0);
});
