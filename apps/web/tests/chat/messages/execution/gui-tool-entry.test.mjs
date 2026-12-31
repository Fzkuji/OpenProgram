import assert from 'node:assert/strict';
import test from "node:test";
import {join,dirname} from 'node:path';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {build} from 'esbuild';
import {act,createElement} from 'react';
import {createRoot} from 'react-dom/client';
import {parseHTML} from 'linkedom';
import {guiToolView} from '../../../../components/chat/messages/execution/gui-tool-view.ts';

import { scratchDir } from "../../../scratch-dir.mjs";

const web=dirname(fileURLToPath(new URL('../../../../package.json',import.meta.url)));
const dir = scratchDir(web, "gui-entry");
const file=join(dir,'entry.mjs');
const mocks={
  '@/lib/session-store': 'export const selectRow=()=>()=>undefined;export const useSessionStore=s=>s(globalThis.guiEntryStore);useSessionStore.getState=()=>globalThis.guiEntryStore;useSessionStore.subscribe=()=>()=>{};',
  '@/lib/i18n': 'export const useTranslation=()=>({text:(en)=>en}), translateText=(en)=>en;',
  '@/components/solar-icons': 'export const SolarIcon=()=>null;',
  '@/lib/execution-stream': 'export const useExecutionStreamStore=s=>s({byNodeId:{}}),streamPreviewForNode=()=>({});',
  '@/lib/net/tool-output': 'export const fetchFullToolOutput=(...args)=>globalThis.guiFetch(...args);',
  '@/lib/runtime-bridge/session/session-load': 'export const sendRuntimeCommand=()=>false;',
  '@/lib/runtime-bridge/session/conversations': 'export const openSessionAtBranch=async()=>({ok:false,split:false});',
  '@/lib/runtime-bridge/session/checkout': 'export const checkoutBranch=async()=>({ok:false}), switchBranch=async()=>({ok:false});',
  '@/lib/chat/transcript/sub-agent-transcripts': 'export const loadSubAgentTranscript=async()=>null,subAgentChatKey=(s,k)=>s+k;',
  '../cards/sub-agent-transcript': 'export const SubAgentTranscript=()=>null,subAgentKey=c=>c.id;',
  './llm-node-content': 'export const LlmNodeContent=()=>null;',
  '../bubbles/markdown': 'export const renderMarkdown=t=>t,useMarkdownReady=()=>{};',
  '../bubbles/message-actions': 'export const MessageTimestamp=()=>null;',
  '@/lib/clipboard': 'export const copyText=async(v)=>globalThis.guiCopy?globalThis.guiCopy(v):true;',
  '@/lib/format-utils/toast': 'export const showToast=(...args)=>globalThis.guiToasts?.push(args);',
};
await build({absWorkingDir:web,entryPoints:['components/chat/messages/execution/execution-strip.tsx'],outfile:file,
  bundle:true,packages:'external',platform:'node',format:'esm',jsx:'automatic',plugins:[{name:'services',setup(b){
    b.onResolve({filter:/.*/},a=>mocks[a.path]?{path:a.path,namespace:'mock'}:null);
    b.onLoad({filter:/.*/,namespace:'mock'},a=>({contents:mocks[a.path],resolveDir:web}));
  }}]});
const {FunctionStep,TreeStep}=await import(pathToFileURL(file));
async function mount(run){
  const {window}=parseHTML('<html><body><main id="root"></main></body></html>');
  const before={window:globalThis.window,document:globalThis.document,act:globalThis.IS_REACT_ACT_ENVIRONMENT};
  Object.assign(globalThis,{window,document:window.document,IS_REACT_ACT_ENVIRONMENT:true});
  const store={currentSessionId:'wrong-session',llmContentOpen:{},showDetail:n=>{store.detailNode=n;},populateDetail:n=>{store.detailNode=n;}};
  globalThis.guiEntryStore=store;
  const root=createRoot(window.document.getElementById('root'));
  try{await run({store,root,document:window.document});}finally{
    await act(async()=>root.unmount());
    Object.assign(globalThis,{window:before.window,document:before.document,IS_REACT_ACT_ENVIRONMENT:before.act});
  }
}
test('model-call entry supplies its tree, owner and subsequent result to selected details',async()=>mount(async({root,document,store})=>{
  const block={type:'tool',tool:'gui_agent',tool_call_id:'g1',input:'{"task":"Inspect window"}',state:'running'};
  const tree={name:'gui_agent',children:[{name:'vm_use',status:'running'}]};
  await act(async()=>root.render(createElement(FunctionStep,{block,tree,running:true,sessionId:'owner'})));
  await act(async()=>document.querySelector('.tl-step-link').click());
  assert.equal(store.detailNode.session_id,'owner');
  assert.equal(guiToolView(store.detailNode).steps[0].status,'running');
  await act(async()=>root.render(createElement(FunctionStep,{block:{...block,state:'done',result:'{"status":"infeasible","handoff_instruction":"Reopen app"}'},tree,running:false,sessionId:'owner'})));
  assert.equal(guiToolView(store.detailNode).handoff,'Reopen app');
  assert.equal(store.detailNode.status,'completed');
  const selected=store.detailNode;
  await act(async()=>root.render(createElement(FunctionStep,{block:{...block,state:'done',result:'{"status":"succeeded"}'},tree,running:false,sessionId:'another-owner'})));
  assert.equal(store.detailNode,selected,'the same call ID in another conversation cannot replace the selection');
  store.detailNode={path:'different'};
  await act(async()=>root.render(createElement(FunctionStep,{block:{...block,state:'done',result:'{"status":"succeeded"}'},tree,running:false,sessionId:'owner'})));
  assert.equal(store.detailNode.path,'different');
}));
test('manual tree entry preserves structured output and source conversation',async()=>mount(async({root,document,store})=>{
  const node={path:'manual',name:'vm_use',status:'completed',params:{app_name:'TextEdit'},output:{status:'applied',success:true,step:{plan:{call:'window_press'}}}};
  await act(async()=>root.render(createElement(TreeStep,{node,sessionId:'manual-owner'})));
  await act(async()=>document.querySelector('.tl-step-link').click());
  assert.equal(store.detailNode.session_id,'manual-owner');
  assert.equal(guiToolView(store.detailNode).status,'applied');
  assert.doesNotMatch(store.detailNode.output,/\[object Object\]/);
}));
test('full-output loading does not replace another selected call',async()=>mount(async({root,document,store})=>{
  let resolve;
  globalThis.guiFetch=(session)=>{assert.equal(session,'owner');return new Promise(r=>{resolve=r;});};
  const block={type:'tool',tool:'gui_agent',tool_call_id:'g1',node_id:'n1',message_id:'m1',truncated:true,state:'done',result:'{"history":['};
  await act(async()=>root.render(createElement(FunctionStep,{block,sessionId:'owner'})));
  await act(async()=>document.querySelector('.tl-step-link').click());
  // The head already held shows at once, with no Loading text standing in.
  assert.equal(store.detailNode.output,'{"history":[');
  assert.doesNotMatch(String(store.detailNode.output),/Loading/);
  store.detailNode={path:'different'};
  await act(async()=>resolve({result:'{"status":"succeeded"}'}));
  assert.equal(store.detailNode.path,'different');
}));

test('an open detail keeps the result that a later update sends cut',async()=>mount(async({root,document,store})=>{
  const whole='line of output\n'.repeat(200);
  const block={type:'tool',tool:'bash',tool_call_id:'b1',input:'{"command":"ls"}',state:'done',result:whole};
  await act(async()=>root.render(createElement(FunctionStep,{block,sessionId:'owner'})));
  await act(async()=>document.querySelector('.tl-step-link').click());
  assert.equal(store.detailNode.output,whole);
  const cut={...block,result:whole.slice(0,256),truncated:true,message_id:'m-cut',node_id:'b1'};
  await act(async()=>root.render(createElement(FunctionStep,{block:cut,sessionId:'owner'})));
  assert.equal(store.detailNode.output,whole);
  assert.equal(document.querySelector('.tl-step-note').textContent,'line of output');
}));

test('a failed full-output read keeps the head without a notice and a later click can retry',async()=>mount(async({root,document,store})=>{
  globalThis.guiFetch=async()=>({error:'Result no longer available'});
  const warn=console.warn;console.warn=()=>{};
  const block={type:'tool',tool:'gui_agent',tool_call_id:'g1',node_id:'n1',message_id:'m-fail',truncated:true,state:'done',result:'{"history":['};
  await act(async()=>root.render(createElement(FunctionStep,{block,sessionId:'owner'})));
  await act(async()=>document.querySelector('.tl-step-link').click());
  console.warn=warn;
  assert.equal(store.detailNode.error,undefined);
  assert.equal(store.detailNode.output,'{"history":[');
  assert.equal(store.detailNode.status,'completed','a failed fetch is not a failed tool call');
  globalThis.guiFetch=async()=>({result:{status:'infeasible',handoff_instruction:'Open app'}});
  await act(async()=>document.querySelector('.tl-step-link').click());
  assert.equal(store.detailNode.error,undefined);
  assert.equal(guiToolView(store.detailNode).status,'infeasible');
}));

test('the detail of a call shows its state',async()=>mount(async({root,document,store})=>{
  const block={type:'tool',tool:'bash',tool_call_id:'b1',input:'{"command":"sleep 9"}'};
  const open=async(state)=>{
    await act(async()=>root.render(createElement(FunctionStep,{block:{...block,...state},sessionId:'owner'})));
    await act(async()=>document.querySelector('.tl-step-link').click());
    return [store.detailNode.status,store.detailNode.name,document.querySelector('.tl-step-note').textContent];
  };
  assert.deepEqual(await open({state:'waiting',reason:'approval'}),['pending','bash','Waits for approval']);
  assert.deepEqual(await open({state:'running'}),['running','bash','']);
  assert.deepEqual(await open({state:'stopped'}),['cancelled','bash','Stopped']);
  assert.deepEqual(await open({state:'unknown'}),['unknown','bash','Result unknown']);
  assert.deepEqual(await open({state:'not_run',reason:'blocked'}),['not_run','bash','Not allowed']);
  assert.deepEqual(await open({state:'done',result:'ok'}),['completed','bash','ok']);
}));

test('Copy says Copied only when the text reached the clipboard',async(t)=>mount(async({root,document})=>{
  t.mock.timers.enable({apis:['setTimeout']});
  const block={type:'tool',tool:'bash',tool_call_id:'b1',state:'done',result:'ok'};
  globalThis.guiToasts=[];
  globalThis.guiCopy=async()=>false;
  await act(async()=>root.render(createElement(FunctionStep,{block,sessionId:'owner'})));
  const button=document.querySelector('.tl-btn');
  await act(async()=>button.click());
  assert.equal(button.getAttribute('aria-label'),'Copy');
  assert.equal(globalThis.guiToasts.length,1);
  globalThis.guiCopy=async()=>true;
  await act(async()=>button.click());
  assert.equal(button.getAttribute('aria-label'),'Copied');
  await act(async()=>t.mock.timers.tick(1200));
  assert.equal(button.getAttribute('aria-label'),'Copy');
  delete globalThis.guiCopy;
}));
