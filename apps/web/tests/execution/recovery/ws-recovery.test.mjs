/** Exercise the production WebSocket hook; mock the browser transport and UI
 * side effects, keeping cursor, recovery and update ordering code real. */
import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync, readdirSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { decideExecutionUpdateOrder } from '../../../lib/net/execution/execution-update-order.ts';

const hookURL = new URL('../../../lib/net/ws/use-ws.ts', import.meta.url).href;
const exportsByModule = new Map();
// The hook and the frame handlers it hands every frame to stay real; what they import is stubbed.
const framesURL = new URL('./frames/', hookURL).href;
const ownerURL = new URL('../../../lib/runtime-bridge/session/session-load.ts', import.meta.url);
const ownFile = url => url===hookURL || url===ownerURL.href || url?.startsWith(framesURL);
const source = [new URL(hookURL), ownerURL, ...readdirSync(new URL(framesURL)).map(name => new URL(name, framesURL))].map(url => readFileSync(url, 'utf8')).join('\n');
for (const match of source.matchAll(/import\s+(?!type\b)\{([^}]+)\}\s+from\s+["']([^"']+)["']/g)) {
  exportsByModule.set(match[2], [...(exportsByModule.get(match[2])??[]), ...match[1].split(',').map(s=>s.trim()).filter(s=>s && !s.startsWith('type ')).map(s=>s.split(/\s+as\s+/)[0])]);
}
exportsByModule.set('@/lib/chat/send/send-queue', ['useSendQueue', ...(exportsByModule.get('@/lib/chat/send/send-queue')??[])]);
// Lazily imported by frame handlers; stubbed like the static imports.
exportsByModule.set('@/lib/desktop/attention', ['reportExecutionStatus','reportAttention','reportNotifiesDesktop']);
exportsByModule.set('@/lib/chat/conversation-work', ['notifyConversationWorkChanged']);
exportsByModule.set('@/lib/chat/transcript/task-blocks', ['useTaskStore']);
const real = new Set(['@/lib/net/loopback-host','@/lib/runtime-bridge/session/session-load','@/lib/net/execution/execution-recovery','@/lib/net/ws/history-fragments','@/lib/net/execution/execution-message-recovery','@/lib/net/execution/execution-cursor']);
const hooks=registerHooks({resolve(specifier, context, next) {
  // Recovery has no unsaved composer settings; keep the production read owner.
  if(context.parentURL?.endsWith('/runtime-bridge/session/session-load.ts') && specifier==='@/lib/agents/branch-settings') return {url:'data:text/javascript,export const pendingBranchSettings=()=>undefined;export const adoptCheckedOutBranch=()=>{};',shortCircuit:true};
  if(context.parentURL?.endsWith('/runtime-bridge/session/session-load.ts') && specifier==='@/lib/net/ws/text-frames') return {url:'data:text/javascript,export const flushTextFrames=()=>{};',shortCircuit:true};
  // No view was read here before: every read is a whole one.
  if(context.parentURL?.endsWith('/runtime-bridge/session/session-load.ts') && specifier==='@/lib/chat/history/session-history') return {url:'data:text/javascript,export const positionHeld=()=>undefined;export const forgetPosition=()=>{};export const staleHistoryRead=()=>false;',shortCircuit:true};
  if(context.parentURL?.endsWith('/runtime-bridge/session/session-load.ts') && specifier==='@/lib/chat/send/send-queue') return {url:'data:text/javascript,export const selectedSendBranch=()=>undefined;',shortCircuit:true};
  if(context.parentURL?.endsWith('/runtime-bridge/session/session-load.ts') && specifier==='@/lib/chat/transcript/model/resume') return {url:'data:text/javascript,export const wholeTurns=turns=>turns;',shortCircuit:true};
  if(specifier==='@/lib/net/ws/shown-conversations') return {url:'data:text/javascript,export const showing=(_socket,frame)=>frame;',shortCircuit:true};
  if(specifier==='@/lib/net/startup-ready') return {url:new URL('../../../lib/net/startup-ready.ts',import.meta.url).href,shortCircuit:true};
  if(specifier==='@/lib/net/ws/session-load') return {url:new URL('../../../lib/net/ws/session-load.ts',import.meta.url).href,shortCircuit:true};
  if(context.parentURL?.endsWith('/runtime-bridge/session/session-load.ts') && (specifier==='@/lib/net/ws/socket'||specifier==='@/lib/session-store')) return {url:'data:text/javascript,'+encodeURIComponent(specifier==='@/lib/net/ws/socket'?'export const getSocket=()=>globalThis.__wsFixture.exports.getSocket();':'export const useSessionStore=globalThis.__wsFixture.exports.useSessionStore;export const selectServerRows=()=>()=>({});'),shortCircuit:true};
  if(ownFile(context.parentURL) && (real.has(specifier) || specifier.startsWith('.'))) {
    const path=specifier==='./frames'?'./frames/index':specifier;
    return {url:path.startsWith('@/')?new URL(`../../../${path.slice(2)}.ts`,import.meta.url).href:new URL(`${path}.ts`,context.parentURL).href,shortCircuit:true};
  }
  if(ownFile(context.parentURL) && exportsByModule.has(specifier)) {
    const names=[...new Set(exportsByModule.get(specifier))];
    return {url:'data:text/javascript,'+encodeURIComponent(names.map(n=>`export const ${n}=globalThis.__wsFixture.exports[${JSON.stringify(n)}] ?? (()=>undefined);`).join('\n')),shortCircuit:true};
  }
  return next(specifier,context);
}});
const jobs = new Map();let timerId=0;
const realSetTimeout=globalThis.setTimeout, realClearTimeout=globalThis.clearTimeout;
const realSetInterval=globalThis.setInterval, realClearInterval=globalThis.clearInterval;
const orders={};
const store={currentSessionId:'s',executionUpdateOrders:{},conversations:{},heads:{},setCurrentConv(){},messageOrder:{},setTranscriptReadStatus(){},runningTasks:{},rowsByView:{},pendingDecisions:[],composerSettingsBySession:{},
  acceptExecutionUpdate(id,seq,status,sid,ids){const d=decideExecutionUpdateOrder(orders[id],seq,status,sid,ids);if(d.next)orders[id]=d.next;return d.accepted;},
  setRunningTaskFor(sid,task){store.runningTasks[sid]=task;},setAdditionalWorkingDirs(){},setComposerSettings(){},dequeueDecision(){},enqueueDecision(){},
};
let localeChanged=null;let mobile=null;let held=null;let cleanup;const loaded=[];const connections=[];
const attentionRequests=[];let inDesktopApp=false;
globalThis.__wsFixture={exports:{
  pageLocale:()=> 'zh', onLocaleChange:listener=>{localeChanged=listener;return ()=>{localeChanged=null;};},
  useEffect:fn=>{cleanup=fn();}, setSocket:s=>{held=s;}, getSocket:()=>held,
  useSessionStore:{getState:()=>store}, asOneWrite:work=>work(), useSendQueue:{getState:()=>({queues:{}})},
  waitForOwnerAuthBootstrap:async()=>{},loadProgramsMeta:async()=>{},
  restoreCachedSessionList:async()=>null,mobileBridge:()=>mobile,
  loadSessionData:d=>loaded.push(d.id), getQueryClient:()=>null,
  consumeCommandErrorFrame:()=>false,interfaceWindowId:()=> 'test-window',
  reportAttention:event=>{attentionRequests.push(event);return inDesktopApp;},reportNotifiesDesktop:frame=>frame.notify_desktop,
}};
const values=new Map([['openprogram.runtime.execution-cursors.v1',JSON.stringify(Array.from({length:20},(_,i)=>({execution_id:`old-${i}`,next_sequence:2,snapshot_status_version:1})))]]);
globalThis.window=new EventTarget();window.location={pathname:'/s/s'};window.sessionStorage={getItem:k=>values.get(k)??null,setItem:(k,v)=>values.set(k,v)};
globalThis.location={protocol:'http:',host:'test.invalid'};
globalThis.document={visibilityState:'visible'};
globalThis.fetch=async()=>({status:200,ok:true,json:async()=>({questions:[]})});
class Socket extends EventTarget {
  static OPEN=1;readyState=1;sent=[];
  constructor(url){super();this.url=url;connections.push(this);}
  send(raw){if(raw!=='ping')this.sent.push(JSON.parse(raw));}
  close(){this.readyState=3;this.onclose?.();}
  receive(frame){if(frame.type==='session_loaded' && !frame.data.request_id)frame.data.request_id=this.sent.findLast(r=>r.action==='load_session'&&r.session_id===frame.data.id)?.request_id;this.onmessage?.({data:JSON.stringify(frame)});}
}
globalThis.WebSocket=Socket;globalThis.CloseEvent??=class extends Event{};
const { useWS }=await import(hookURL);
const flush=async()=>{for(let i=0;i<12;i++)await Promise.resolve();};
// A frame handler's lazy import takes real turns of the event loop.
const realNow=Date.now;
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(resolve=>setImmediate(resolve));};
const tick=async(delay=0)=>{for(const[id,job]of [...jobs])if(job.delay===delay){jobs.delete(id);job.callback();}await flush();};
const replay=(id,status='completed',sequence=2)=>({type:'execution.replay',execution_id:id,data:{snapshot:{execution_id:id,session_id:'s',status,event_sequence:sequence},event_cursor:{execution_id:id,next_sequence:sequence+1,snapshot_status_version:sequence}}});

/** Bring the page back to the front of `hostname`; returns its connection. */
async function returnToPage(hostname,bridge=null){
  globalThis.setTimeout=(callback,delay)=>{jobs.set(++timerId,{callback,delay});return timerId;};
  globalThis.clearTimeout=id=>jobs.delete(id);
  location.hostname=hostname;mobile=bridge;
  useWS();await flush();const connection=connections.at(-1);connection.onopen();await flush();
  window.dispatchEvent(new Event('online'));
  return connection;
}
function leavePage(){
  cleanup();jobs.clear();mobile=null;Date.now=realNow;delete location.hostname;
  globalThis.setTimeout=realSetTimeout;globalThis.clearTimeout=realClearTimeout;
}

test('a busy worker on this computer keeps its connection when the page returns to the front',async()=>{
  for(const hostname of ['127.0.0.1','localhost','[::1]']){
    const connection=await returnToPage(hostname);
    try{
      await tick(2000);
      assert.equal(connection.readyState,1,`${hostname} is not dropped two seconds later`);
      assert.equal(connections.at(-1),connection);
      // The ping is answered five seconds late.
      connection.receive({type:'pong'});
      await tick(25_000);
      assert.equal(connection.readyState,1,'a late answer keeps the connection');
      Date.now=()=>realNow()+1000;window.dispatchEvent(new Event('online'));
      await tick(25_000);
      assert.equal(connection.readyState,3,'a connection silent for the whole deadline is replaced');
    }finally{leavePage();}
  }
});

test('the page names its language as it connects and when it is changed, until it is left',async()=>{
  const connection=await returnToPage('127.0.0.1');
  try{
    assert.deepEqual(connection.sent[0],{action:'framework_interface_register',window_id:'test-window',language:'zh'});
    localeChanged('en');
    assert.deepEqual(connection.sent.at(-1),{action:'client_language',language:'en'});
    const before=connection.sent.length;connection.readyState=0;localeChanged('zh');
    assert.equal(connection.sent.length,before,'a connection that is not open tells it as it opens');
    connection.readyState=1;
  }finally{leavePage();}
  assert.equal(localeChanged,null);
});

test('returning again before the deadline does not postpone the replacement of a silent connection',async()=>{
  const connection=await returnToPage('127.0.0.1');
  try{
    const deadline=()=>[...jobs].filter(([,job])=>job.delay===25_000).map(([id])=>id);
    const first=deadline();
    assert.equal(first.length,1);
    Date.now=()=>realNow()+10_000;window.dispatchEvent(new Event('online'));
    assert.deepEqual(deadline(),first,'an unanswered ping keeps its deadline');
    connection.receive({type:'pong'});
    Date.now=()=>realNow()+20_000;window.dispatchEvent(new Event('online'));
    assert.notDeepEqual(deadline(),first,'an answered one starts the next deadline');
    await tick(25_000);
    assert.equal(connection.readyState,3);
  }finally{leavePage();}
});

test('a phone or a remote page replaces a silent connection after two seconds',async()=>{
  for(const [hostname,bridge] of [['app',{socket:{url:'ws://computer/ws',protocols:[]}}],['computer.lan',null]]){
    const connection=await returnToPage(hostname,bridge);
    let closes=0;connection.addEventListener('close',()=>{closes+=1;});
    try{
      connection.url=bridge?.socket.url;
      await tick(2000);
      assert.equal(closes,1,'requests waiting on it end at once');
      assert.equal(connection.readyState,3);
      await tick(0);
      assert.notEqual(connections.at(-1),connection,'the next connection opens at once');
    }finally{leavePage();}
  }
});

// First: the lazily imported stubs resolve only while the hooks are registered.
test('the desktop App answers a report it took; a browser or a muted report does not',async()=>{
  useWS();await flush();const socket=connections.at(-1);
  const report=(id,notify_desktop)=>({type:'always_on_report',data:{session_id:'s',agent_name:'Scout',kind:'finding',notify_desktop,report:{id,session_id:'s',title:'Found'}}});
  const answers=()=>socket.sent.filter(r=>r.action==='reminder_shown').map(r=>r.id);
  try {
    socket.receive(report('in-browser',true));await settle();
    assert.deepEqual(answers(),[],'a browser has no notification to claim, so the worker must post it');
    assert.equal(attentionRequests.at(-1).key,'always-on-report:in-browser');
    inDesktopApp=true;
    socket.receive(report('in-app',true));await settle();
    assert.deepEqual(answers(),['in-app']);
    const before=attentionRequests.length;
    socket.receive(report('muted',false));await settle();
    assert.equal(attentionRequests.length,before);
    assert.deepEqual(answers(),['in-app']);
  } finally {
    cleanup();inDesktopApp=false;
  }
});

test('mounted socket prioritizes history, never reloads on a terminal replay, and releases connection work',async()=>{
  globalThis.setTimeout=(callback,delay)=>{jobs.set(++timerId,{callback,delay});return timerId;};
  globalThis.clearTimeout=id=>jobs.delete(id);
  globalThis.setInterval=()=>++timerId;globalThis.clearInterval=()=>{};
  try {
    useWS();await flush();const first=connections.at(-1);first.onopen();await flush();await tick();
    assert.equal(first.sent.filter(r=>r.action==='load_session').length,1);
    assert.equal(first.sent.some(r=>r.action==='execution.replay'),false);
    first.receive({type:'session_loaded',data:{id:'s',messages:[],run_active:false}});await tick();
    assert.equal(first.sent.filter(r=>r.action==='execution.replay').length,1);
    assert.equal(first.sent.find(r=>r.action==='execution.replay').snapshot_only,true);
    for(let i=0;i<20;i++){first.receive(replay(`old-${i}`));await tick();}
    assert.equal(first.sent.filter(r=>r.action==='load_session').length,1,'twenty old completions must not reload transcript');
    assert.deepEqual(loaded,['s']);
    // A task observed running can finish while disconnected: its slot goes and its row comes as an update.
    store.runningTasks.s={execution_id:'was-live'};
    first.receive(replay('was-live'));await flush();
    assert.equal(first.sent.filter(r=>r.action==='load_session').length,1);
    first.close();await tick(2000);const second=connections.at(-1);assert.notEqual(second,first);
    second.onopen();second.receive({type:'session_loaded',data:{id:'s',messages:[]}});await tick();
    assert.equal(second.sent.some(r=>r.action==='execution.replay'),false,'terminal cursors must not replay again');
    const count=loaded.length;first.receive({type:'session_loaded',data:{id:'obsolete'}});assert.equal(loaded.length,count);
    store.runningTasks.background={execution_id:'gap-terminal'};
    second.receive({type:'execution.updated',execution:{execution_id:'gap-terminal',session_id:'background',status:'running',event_sequence:1},event_cursor:{execution_id:'gap-terminal',next_sequence:2,snapshot_status_version:1}});await flush();
    second.receive({type:'execution.updated',execution:{execution_id:'gap-terminal',session_id:'background',status:'completed',event_sequence:4},event_cursor:{execution_id:'gap-terminal',next_sequence:5,snapshot_status_version:4}});
    assert.ok(store.runningTasks.background,'gap terminal is held back until recovery');
    second.close();await tick(2000);const third=connections.at(-1);third.onopen();third.receive({type:'session_loaded',data:{id:'s',messages:[]}});await tick();
    assert.equal(third.sent.some(r=>r.action==='execution.replay'&&r.execution_id==='gap-terminal'),true,'a terminal frame not delivered to the store must remain recoverable after disconnect');
    cleanup();await tick();assert.equal(jobs.size,0);
  } finally {
    cleanup?.();globalThis.setTimeout=realSetTimeout;globalThis.clearTimeout=realClearTimeout;
    globalThis.setInterval=realSetInterval;globalThis.clearInterval=realClearInterval;hooks.deregister();
  }
});
