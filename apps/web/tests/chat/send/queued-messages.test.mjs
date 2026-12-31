import assert from 'node:assert/strict';
import test from "node:test";
import { join, dirname } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { parseHTML } from 'linkedom';

import { scratchDir } from "../../scratch-dir.mjs";

const web = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));
const dir = scratchDir(web, "queue-ui-test");
await build({absWorkingDir:web, stdin:{contents:`export { QueuedMessages } from './components/chat/messages/editing/queued-messages'; export { useSendQueue, registerChatSender } from './lib/chat/send/send-queue'; export { applyWaitingMessages, useWaitingMessages } from './lib/chat/send/waiting-messages'; export { noteWorkerCapabilities } from './lib/net/ws/worker-capabilities'; export { queuedMessagePayload } from './lib/chat/send/queued-attachments';`,resolveDir:web},bundle:true,format:'esm',platform:'node',packages:'external',outfile:join(dir,'test.mjs'),jsx:'automatic',tsconfig:join(web,'tsconfig.json'),plugins:[{name:'ports',setup(b){
 b.onResolve({filter:/^react$/},()=>({path:'react',external:true}));
 b.onResolve({filter:/\.module\.css$/},()=>({path:'css',namespace:'stub'}));
 b.onResolve({filter:/desktop-bridge$/},()=>({path:'bridge',namespace:'stub'}));
 b.onResolve({filter:/\/i18n$/},()=>({path:'i18n',namespace:'stub'}));
 b.onResolve({filter:/\/session-store$/},()=>({path:'session',namespace:'stub'}));
 b.onResolve({filter:/lazy-document-window$/},()=>({path:'viewer',namespace:'stub'}));
 b.onResolve({filter:/\/file-type-icon$/},()=>({path:'icon',namespace:'stub'}));
 b.onResolve({filter:/\/ws-request$/},()=>({path:'request',namespace:'stub'}));
 b.onLoad({filter:/.*/,namespace:'stub'},({path})=>({contents:({
 css:`export default new Proxy({}, {get:(_,key)=>String(key)});`,
 bridge:`export const desktopBridge=()=>({getPathForFile:file=>'/fixture/'+file.name});`,
 i18n:`export const useTranslation=()=>({text:(en)=>en}); export const translateText=(en)=>en;`,
 session:`export const selectRow=()=>()=>undefined; export const useSessionStore=selector=>selector(globalThis.sessions); useSessionStore.getState=()=>globalThis.sessions; useSessionStore.subscribe=()=>()=>{};`,
 request:`export const wsRequest=async(action,payload)=>globalThis.ask(action,payload);`,
 icon:`export const FileTypeIcon=()=>null;`,
 viewer:`import {createElement} from 'react'; export const DocumentWindow=props=>createElement('div',{'data-document-path':props.path,'data-document-session':props.sessionId},'Document preview');`,
 })[path]}));
}}]});
const {window}=parseHTML('<html><body></body></html>');
window.getComputedStyle ??= () => ({ getPropertyValue: () => "", paddingRight: "0px", paddingTop: "0px", paddingLeft: "0px", marginRight: "0px", marginTop: "0px", marginLeft: "0px" });
class NoopObserver { observe() {} unobserve() {} disconnect() {} }
const FallbackNodeFilter = { SHOW_ELEMENT: 1, FILTER_ACCEPT: 1, FILTER_SKIP: 3 };
Object.assign(globalThis,{window,document:window.document,HTMLElement:window.HTMLElement,HTMLInputElement:window.HTMLInputElement,HTMLButtonElement:window.HTMLButtonElement,HTMLTextAreaElement:window.HTMLTextAreaElement,Element:window.Element,Node:window.Node,NodeFilter:window.NodeFilter ?? FallbackNodeFilter,CustomEvent:window.CustomEvent,MutationObserver:window.MutationObserver ?? NoopObserver,ResizeObserver:window.ResizeObserver ?? NoopObserver,getComputedStyle:window.getComputedStyle,IS_REACT_ACT_ENVIRONMENT:true,requestAnimationFrame:cb=>cb()});
Object.defineProperty(globalThis,'localStorage',{value:{getItem:()=>null,setItem(){},removeItem(){}},configurable:true});
globalThis.sessions={messageOrder:{},rowsByView:{},composerSettingsBySession:{},activeChatKey:'A',currentSessionId:'A',wsStatus:'open',runningTasks:{A:{msg_id:'busy',reply_id:'busy_reply'}}};
window.location={pathname:'/s/A'};
const {createElement:h,act}=await import('react');
const {dateText}=await import('../../../lib/i18n/format.ts');
const {createRoot}=await import('react-dom/client');
const {QueuedMessages,useSendQueue,registerChatSender,queuedMessagePayload,applyWaitingMessages,useWaitingMessages,noteWorkerCapabilities}=await import(pathToFileURL(join(dir,'test.mjs')));

test('queued bubble previews attachments and edits files without changing order or another draft',async()=>{
 const doc={id:'old',filename:'old.txt',ext:'txt',sizeBytes:3,content:'old',sourcePath:'/fixture/old.txt',order:0};
 const settings={thinking:'medium',webSearchEnabled:false,background:false};
 const id=useSendQueue.getState().enqueue('A',{...settings,text:'first',docs:[doc]});
 const second=useSendQueue.getState().enqueue('A',{...settings,text:'second'});
 useSendQueue.getState().enqueue('B',{...settings,text:'other session'});
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
 const click=async el=>{assert.ok(el);await act(async()=>el.dispatchEvent(new window.Event('click',{bubbles:true})));};
 const button=name=>[...host.querySelectorAll('button')].find(el=>el.getAttribute('aria-label')===name || el.textContent===name);
 const sent=[];registerChatSender(args=>{sent.push(args);return true;});
 try {
 await act(async()=>root.render(h(QueuedMessages,{sessionId:'A'})));
 assert.equal(host.querySelectorAll('[data-queued-message]').length,2);
 assert.doesNotMatch(host.textContent,/other session/);
 // Rows are one line; clicking the text expands the message and its files.
 assert.equal(host.querySelector('[data-attachment-preview]'),null);
 await click(host.querySelector('[data-queued-message] button[aria-expanded]'));
 globalThis.sessions.currentSessionId='B'; // Preview remains local even while a peer has focus.
 await click(host.querySelector('[data-attachment-preview]'));
 assert.equal(Boolean(document.querySelector('[data-document-path]')),false, 'unsent native files must not request backend path access');
 assert.match(document.querySelector('[role="dialog"]').textContent,/old/);
 await click(document.querySelector('[aria-label="Close preview"]'));
 assert.equal(document.querySelector('[role="dialog"]'),null);
 await click(button('Edit queued message'));
 assert.equal(useSendQueue.getState().queues.A[0].editing,true);
 await click(host.querySelector('[data-attachment-remove]'));
 // The queue snapshot remains unchanged until Save.
 assert.equal(useSendQueue.getState().queues.A[0].docs[0].filename,'old.txt');
 const input=host.querySelector('input[type="file"]');
 Object.defineProperty(input,'files',{value:[{name:'new.txt',type:'text/plain',size:3,text:async()=> 'new'}],configurable:true});
 await act(async()=>input.dispatchEvent(new window.Event('change',{bubbles:true})));
 assert.match(host.textContent,/new.txt/);
 await click(button('Save'));
 assert.equal(useSendQueue.getState().queues.A[0].id,id);
 assert.equal(useSendQueue.getState().queues.A[0].docs[0].filename,'new.txt');
 assert.equal(useSendQueue.getState().queues.A[1].id,second);
 await click(button('Edit queued message'));
 await click(host.querySelector('[data-attachment-remove]'));
 await click(button('Cancel'));
 assert.equal(useSendQueue.getState().queues.A[0].docs[0].filename,'new.txt');
 // Native PDF bytes are preview-only and are snapshotted before drain.
 const pdfBytes=Buffer.from('%PDF-1.4\nfixture').toString('base64');
 globalThis.FileReader=class { readAsDataURL(){this.result='data:application/pdf;base64,'+pdfBytes;queueMicrotask(()=>this.onload());} };
 await click(button('Edit queued message'));
 const pdfInput=host.querySelector('input[type="file"]');
 Object.defineProperty(pdfInput,'files',{value:[{name:'local.pdf',type:'application/pdf',size:17}],configurable:true});
 await act(async()=>pdfInput.dispatchEvent(new window.Event('change',{bubbles:true})));
 await click(button('Save'));
 const queued=useSendQueue.getState().queues.A[0];
 assert.equal(queued.docs[1].dataB64,pdfBytes);
 assert.equal(queued.docs[1].loading,false);
 assert.equal(queuedMessagePayload(queued).attachments.length,0,'native PDF remains a path reference');
 await click([...host.querySelectorAll('[data-attachment-preview]')].find(el=>el.textContent.includes('local.pdf')));
 assert.match(document.querySelector('iframe')?.getAttribute('src') || '',/^blob:/);
 assert.equal(Boolean(document.querySelector('[data-document-path]')),false);
 await click(document.querySelector('[aria-label="Close preview"]'));
 await click(button('Remove from queue'));
 assert.equal(useSendQueue.getState().queues.A[0].id,second);
 assert.equal(useSendQueue.getState().queues.B[0].text,'other session');
 assert.equal(sent.length,0);
 await click(button('1 queued message'));
 assert.equal(host.querySelectorAll('[data-queued-message]').length,0);
 } finally {await act(async()=>root.unmount());host.remove();useSendQueue.setState({queues:{}});}
});


// The Worker's side of `waiting_message`: every command is recorded and
// answered with the list after `change`, or with its refusal.
const waiting=(id,text,more={})=>({id,branch_id:'',text,files:[],queued_at:1_700_000_000,state:'waiting',waits_for:'turn',...more});
function worker(messages){
 const kept={messages,revision:100,asked:[],refuse:null};
 globalThis.ask=async(action,{session_id,id,do:what,...rest})=>{
  assert.equal(action,'waiting_message');
  kept.asked.push({id,do:what,...rest});
  const refusal=kept.refuse?.(what,id);
  if(!refusal&&what==='withdraw')kept.messages=kept.messages.filter(m=>m.id!==id);
  if(!refusal&&what==='move'){
   const moved=kept.messages.find(m=>m.id===id);const others=kept.messages.filter(m=>m.id!==id);
   const at=rest.before?others.findIndex(m=>m.id===rest.before):others.length;
   kept.messages=[...others.slice(0,at),moved,...others.slice(at)];
  }
  return {session_id,revision:++kept.revision,messages:kept.messages,...refusal};
 };
 applyWaitingMessages('A',{revision:kept.revision,messages});
 return kept;
}
async function card(){
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
 await act(async()=>root.render(h(QueuedMessages,{sessionId:'A'})));
 const row=id=>host.querySelector(`[data-queued-message="${id}"]`);
 const button=(name,within=host)=>[...within.querySelectorAll('button')].find(b=>b.getAttribute('aria-label')===name||b.textContent===name);
 const fire=(el,event,more={})=>act(async()=>{el.dispatchEvent(Object.assign(new window.Event(event,{bubbles:true}),more));await new Promise(r=>setTimeout(r,0));});
 const type=async value=>{const el=host.querySelector('textarea');
  await act(async()=>{el.value=value;el[Object.keys(el).find(k=>k.startsWith('__reactProps'))].onChange({target:el});});};
 return {host,row,button,fire,type,click:async el=>{assert.ok(el);await fire(el,'click');},
  rows:()=>[...host.querySelectorAll('[data-queued-message]')].map(el=>el.dataset.queuedMessage),
  tag:id=>row(id).querySelector('[data-tone]').textContent,
  close:async()=>{await act(async()=>root.unmount());host.remove();useSendQueue.setState({queues:{}});useWaitingMessages.setState({lists:{}});}};
}

test('the card shows the list of the Worker for the selected branch, then the rows not taken yet',async()=>{
 const previous=globalThis.sessions;
 globalThis.sessions={...previous,composerSettingsBySession:{A:{active_branch_id:'main'}},
  messageOrder:{A:['u1']},rowsByView:{A:{u1:{id:'u1',clientRequestId:'started'}}}};
 worker([waiting('one','first',{branch_id:'main'}),waiting('two','from the phone',{branch_id:'main',state:'into_turn'}),
  waiting('other','elsewhere',{branch_id:'side'}),waiting('started','already a turn',{branch_id:'main'}),
  waiting('three','later',{branch_id:'main',waits_for:'limit',until:1_700_003_600}),
  waiting('four','refused',{branch_id:'main',state:'held',code:'attachment_refused',note:'The file is gone.'})]);
 const own=useSendQueue.getState().enqueue('A',{text:'not taken',branchId:'main',thinking:'',webSearchEnabled:false,background:false,deliveryError:true,deliveryReason:'waiting_full',note:'50 messages wait already.'});
 const view=await card();
 try {
  assert.deepEqual(view.rows(),['one','two','three','four',own]);
  assert.deepEqual(['one','two','three','four',own].map(view.tag),['Next turn','This turn','Usage limit','Not sent','Not sent']);
  assert.match(view.host.textContent,/The file is gone\./);
  assert.match(view.host.textContent,/50 messages wait already\./);
  assert.match(view.host.textContent,/1 adding to this turn/);
  // An older frame that arrives late changes nothing.
  await act(async()=>{assert.equal(applyWaitingMessages('A',{revision:99,messages:[]}),false);});
  assert.equal(view.rows().length,5);
  await act(async()=>{applyWaitingMessages('A',{revision:200,messages:[]});});
  assert.deepEqual(view.rows(),[own]);
 } finally {await view.close();globalThis.sessions=previous;}
});

test('row actions ask the Worker, and its refusal is said',async()=>{
 const kept=worker([waiting('a','a'),waiting('b','b',{state:'held',code:'stopped'}),waiting('c','c')]);
 const view=await card();
 try {
  assert.equal(view.button('Add to this turn',view.row('b')),undefined);
  await view.click(view.button('Add to this turn',view.row('a')));
  await view.click(view.button('Retry send',view.row('b')));
  await view.click(view.button('Remove from queue',view.row('c')));
  assert.deepEqual(kept.asked,[{id:'a',do:'now'},{id:'b',do:'start'},{id:'c',do:'withdraw'}]);
  assert.deepEqual(view.rows(),['a','b']);
  // From the last, so that the turn's end cannot start one about to go.
  kept.asked.length=0;
  await view.click(view.button('Clear all'));
  assert.deepEqual(kept.asked.map(({id})=>id),['b','a']);
  assert.deepEqual(view.rows(),[]);
 } finally {await view.close();}
});

test('Alt+arrows move a message past one that cannot be moved',async()=>{
 const kept=worker([waiting('a','a'),waiting('b','b',{state:'into_turn'}),waiting('c','c'),waiting('d','d')]);
 const view=await card();
 const key=(id,name)=>view.fire(view.row(id).querySelector('button[aria-expanded]'),'keydown',{key:name,altKey:true});
 try {
  await key('a','ArrowDown');
  assert.deepEqual(view.rows(),['b','c','a','d']);
  await key('d','ArrowUp');
  assert.deepEqual(view.rows(),['b','c','d','a']);
  await key('c','ArrowUp');
  assert.deepEqual(view.rows(),['b','c','d','a'],'the first row cannot move up');
  assert.ok(kept.asked.every(({do:what})=>what==='move'));
 } finally {await view.close();}
});

test('an edit opens at the Worker first, keeps its files by path and saves text and files at once',async()=>{
 const marker='[attachment: notes.txt (txt, 3 KB) @json "/kept/notes.txt"]';
 const other='[attachment: old.txt (txt, 1 KB) @json "/kept/old.txt"]';
 const kept=worker([waiting('a',`${marker}\n${other}\n\nread these`,{files:[{name:'notes.txt',path:'/kept/notes.txt'},{name:'old.txt',path:'/kept/old.txt'}]})]);
 const view=await card();
 try {
  await view.click(view.button('Edit queued message'));
  assert.deepEqual(kept.asked,[{id:'a',do:'edit'}]);
  assert.equal(view.host.querySelector('textarea').value,'read these');
  await view.click(view.button('Remove old.txt'));
  await view.type('read this');
  await view.click(view.button('Save'));
  assert.deepEqual(kept.asked[1],{id:'a',do:'edit',text:`${marker}\n\nread this`,files:['/kept/notes.txt']});
  assert.equal(view.host.querySelector('textarea'),null);
  // Given up: the message waits again as it was.
  await view.click(view.button('Edit queued message'));
  await view.click(view.button('Cancel'));
  assert.deepEqual(kept.asked.slice(2).map(({do:what})=>what),['edit','release']);
 } finally {await view.close();}
});

test('an edit of a message that started meanwhile keeps its text, which can go as a new message',async()=>{
 const kept=worker([waiting('a','before')]);
 const view=await card();
 try {
  await view.click(view.button('Edit queued message'));
  await view.type('after');
  kept.messages=[];
  kept.refuse=()=>({code:'waiting_message_gone',error:'This message does not wait any more.'});
  await view.click(view.button('Save'));
  assert.deepEqual(view.rows(),['a'],'the editor outlives the entry');
  assert.equal(view.host.querySelector('textarea').value,'after');
  assert.match(view.host.textContent,/does not wait any more/);
  await view.click(view.button('Send as a new message'));
  assert.equal(view.host.querySelector('textarea'),null);
  assert.deepEqual(useSendQueue.getState().queues.A.map(row=>row.text),['after']);
 } finally {await view.close();}
});

test("a conflicting request can be edited or removed, never retried", async () => {
  useSendQueue.setState({ queues: {} });
  useSendQueue.getState().enqueue("A", {
    text: "different", thinking: "medium", webSearchEnabled: false, background: false,
    deliveryError: true, deliveryReason: "request_conflict",
  });
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  const action = label => host.querySelector(`[aria-label="${label}"]`);
  try {
    await act(async () => root.render(h(QueuedMessages, { sessionId: "A" })));
    assert.equal(action("Retry send"), null);
    assert.equal(action("Add to this turn"), null);
    assert.equal(action("Edit queued message").disabled, false);
    assert.equal(action("Remove from queue").disabled, false);
    assert.match(host.textContent, /request ID was used for a different message/);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    useSendQueue.setState({ queues: {} });
  }
});

test("branch queue restores an unowned draft only after explicit assignment", async () => {
  const previous = globalThis.sessions;
  globalThis.sessions = {
    ...previous, runningTasks: {}, composerSettingsBySession: {
      A: { active_branch_id: "chosen", thinking: "medium", webSearch: false, fast: false },
    },
  };
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  noteWorkerCapabilities({ capabilities: ["waiting_messages", "repeat_send"] });
  useSendQueue.setState({ queues: { A: [{
    request: { requestId: "r", branchId: null, outcome: "unsent" }, id: "unowned", text: "review me", queuedAt: 1, thinking: "high", webSearchEnabled: true, background: false,
  }] } });
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  const click = async button => {
    assert.ok(button);
    await act(async () => button.dispatchEvent(new window.Event("click", { bubbles: true })));
  };
  try {
    await act(async () => root.render(h(QueuedMessages, { sessionId: "A" })));
    assert.match(host.textContent, /Branch unknown/);
    await click(host.querySelector('[aria-label="Edit queued message"]'));
    assert.equal(host.querySelector("textarea").value, "review me");
    assert.equal(sent.length, 0);
    await click([...host.querySelectorAll("button")].find(b => b.textContent === "Queue on this branch"));
    assert.deepEqual(sent.map(m => [m.text, m.branchId, m.thinking, m.webSearchEnabled]), [["review me", "chosen", "medium", false]]);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    useSendQueue.setState({ queues: {} });
    globalThis.sessions = previous;
  }
});

test("an unreadable attachment explains recovery and prevents saving a bare caption", async () => {
  const id = "missing-file";
  useSendQueue.setState({ queues: { A: [{
    id, request: { requestId: "r", branchId: null, outcome: "unsent" }, text: "see this", branchId: null, queuedAt: 1, deliveryError: true, storedAttachmentIds: ["img"],
    thinking: "medium", webSearchEnabled: false, background: false,
  }] } });
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  const button = label => [...host.querySelectorAll("button")].find(el => el.getAttribute("aria-label") === label || el.textContent === label);
  const click = async el => act(async () => el.dispatchEvent(new window.Event("click", { bubbles: true })));
  try {
    await act(async () => root.render(h(QueuedMessages, { sessionId: "A" })));
    assert.match(host.textContent, /couldn.t load attachments/i);
    assert.ok(button("Retry with attachments"));
    assert.equal(button("Add to this turn"), undefined);
    await click(button("Edit queued message"));
    assert.match(host.textContent, /attach the files again/i);
    assert.equal(button("Save").disabled, true);
    await click(button("Cancel"));
    assert.ok(button("Retry with attachments"));
    await click(button("Remove from queue"));
    assert.equal(host.querySelector("[data-queued-message]"), null);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    useSendQueue.setState({ queues: {} });
  }
});
