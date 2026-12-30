import assert from 'node:assert/strict';
import test from "node:test";
import { join, dirname } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

import { scratchDir } from "../../../scratch-dir.mjs";

const web = dirname(fileURLToPath(new URL('../../../../package.json', import.meta.url)));
const dir = scratchDir(web, "approval-status");
const file = join(dir, 'bubble.mjs');
await build({
  absWorkingDir: web, entryPoints: ['components/chat/messages/bubbles/assistant-bubble.tsx'],
  external: ['react'], bundle: true, platform: 'node', format: 'esm', packages: 'external', jsx: 'automatic', outfile: file,
  plugins: [{ name: 'bubble-services', setup(b) {
    b.onResolve({ filter: /^(@\/|\.\.?\/)/ }, a => a.importer.endsWith('assistant-bubble.tsx') && !['@/lib/format-utils/format','@/lib/chat/transcript/owned-children','@/lib/chat/transcript/model/row-status','@/lib/chat/transcript/model/call-state','@/lib/chat/transcript/task-blocks','@/lib/chat/transcript/tool-schema-error','@/lib/chat/rewind/rewind-logic','@/lib/net/ws/wire.generated'].includes(a.path) ? { path: a.path, namespace: 'stub' } : null);
    b.onLoad({ filter: /.*/, namespace: 'stub' }, a => ({ resolveDir: web, contents:
      a.path.includes('session-store') ? 'export const useSessionStore = selector => selector(globalThis.approvalState); export const selectRow = () => () => undefined, selectViewRows = () => () => (globalThis.approvalState.rows ?? {});' :
      a.path.endsWith('/user-bubble') ? 'export const goesOnFrom=()=>false; export const UserBubble=()=>null;' :
      a.path.includes('pending-steers') ? 'export const PendingSteers=()=>null;' :
      a.path.includes('rewind-error-actions') ? 'export const RewindErrorActions=()=>null;' :
      a.path.includes('agent-style') ? 'export const agentColor=()=>"", agentInitial=()=>"", agentDisplayName=()=>"Agent", useAgentProfile=()=>({name:"Agent"});' :
      a.path.includes('i18n') ? 'export const useTranslation=()=>({text:(en,zh)=>globalThis.approvalState?.chinese?zh:en});' :
      a.path.includes('saved-routines') ? 'export const savedRoutines=()=>[];' :
      a.path.includes('interface-view/') ? 'export const useSimpleView=()=>false, ShowAllDetails=()=>null;' :
      a.path.includes('machines/store') ? 'export const useMachineNames=()=>{};' :
      a.path.includes('use-avatar-align') ? 'export const useAvatarAlign=()=>({containerRef:null,avatarTop:0});' :
      a.path.endsWith('/markdown') ? 'export const useMarkdownReady=()=>{};' :
      a.path.includes('markdown-text') ? 'import {createElement} from "react"; export const MarkdownText=({text})=>createElement("div",{className:"chat-text message-content"},text);' :
      a.path.includes('message-attachments') ? 'export const parseAttachments=text=>({attachments:[],text});' :
      a.path.includes('turn-files-presentation') ? 'export const shouldRenderTurnFiles=()=>false;' :
      a.path.includes('assistant-file-cards') ? 'export const AssistantFileCards=()=>null; export const sentFilePath=()=>null;' :
      a.path.includes('prose-file-links') ? 'export const ProseFileLinks=({children})=>children;' :
      // Provider-run web searches and their citations are not part of these renders.
      a.path.includes('web-sources') ? 'export const CitationSources=()=>null, isProviderSearch=()=>false;' :
      // A restart's continuation: these tests render single replies with no predecessor.
      a.path.includes('restart-continuation') ? 'export const continuedRows=()=>[], fallbackBlocks=()=>[], joinedReply=(cut,reply)=>reply;' :
      // The thinking status as a marker the tests look for.
      // The retry pieces as markers: where each lands is what these tests check.
      a.path.includes('retry-status') ? 'import {createElement} from "react"; export const RetryTag=({retry})=>createElement("span",{className:"retry-tag"},retry.reason||""), RetryStep=({retry})=>createElement("span",{className:"retry-step"},retry.reason||""), RetryStrip=({retry})=>createElement("div",{className:"retry-strip"},retry.reason||"");' :
      // These replies declare no task: the real layout runs over no segments.
      a.path.includes('use-row-tasks') ? 'export const useRowTasks=()=>({segments:[],legacy:[],earlierAnchor:{}});' :
      a.path.includes('/task-block') ? 'export const TaskBlock=()=>null;' :
      a.path.includes('transcript-view-scope') ? 'export const useRowSessionId=(own)=>own??globalThis.approvalState.currentSessionId;' :
      a.path.includes('run-operation') ? 'export const operationStatusText=()=>null, isEmptyStreamingAssistant=()=>false;' :
      a.path.includes('disclosure-motion') ? 'import {createElement} from "react"; export const MotionDrawer=({open,children})=>createElement("div",{"data-motion-drawer":String(!!open)},children);' :
      a.path.includes('lib/utils') ? 'export const cn=(...xs)=>xs.filter(Boolean).join(" ");' :
      a.path.includes('tool-preparing') ? 'export const useToolPreparing=()=>[], filterUnreconciledPreparing=()=>[];' :
      a.path.includes('thinking-status') ? 'import {createElement} from "react"; export const ThinkingStatus=()=>createElement("span",{className:"thinking-status"}); export const OperationDivider=({label})=>createElement("div",{className:"compaction-live-bar"},label);' :
      'import {createElement} from "react"; export const Avatar=()=>null, AgentAvatarById=()=>null, CredentialNotices=()=>null, ModelSwitchNotice=()=>null, BackgroundExitStep=()=>null, UserBubble=()=>null, AttachCard=()=>null, ExecutionStrip=({children,streaming,status})=>createElement("section",{"data-active":String(!!streaming)},status,children), livePhrase=()=>"", summarizeToolGroup=()=>({label:"",failed:0,added:null,removed:null}), FunctionStep=()=>null, PreparingStep=()=>null, preparingStripLabel=()=>"", ProviderSearchStep=()=>null, StepRow=()=>null, SubAgentStep=()=>null, SubAgentStrip=()=>null, StepExpansionScope=({children})=>children, useOpenText=(text)=>text, RestartStep=()=>null, ThinkingStep=({text})=>text, MessageActions=()=>null, MessageTimestamp=()=>null, RuntimeBlock=()=>null, TurnFilesChips=()=>null;'
    }));
  }}],
});
const { AssistantBubble } = await import(pathToFileURL(file));
const decision = { kind:'approval', sessionId:'s1', executionId:'e1' };
const order = { sessionId:'s1', messageIds:['m1'], terminal:false };
function render(decisions, orders, sessionId='s1', messageId='m1', blocks) {
  globalThis.approvalState={currentSessionId:sessionId,pendingDecisions:decisions,executionUpdateOrders:orders};
  return renderToStaticMarkup(createElement(AssistantBubble,{msg:{id:messageId,content:'',status:'running',blocks},sessionIdOverride:sessionId}));
}
test('only the canonical approval owner shows a waiting status, removed on resolution', () => {
  assert.match(render([decision],{e1:order}), /Waits for approval/);
  assert.doesNotMatch(render([],{e1:order}), /Waits for approval/);
  assert.doesNotMatch(render([decision],{e1:order},'s1','old-message'), /Waits for approval/);
  assert.doesNotMatch(render([decision],{e1:order},'s2'), /Waits for approval/);
  assert.doesNotMatch(render([decision],{e1:{...order,sessionId:'s2'}}), /Waits for approval/);
  assert.doesNotMatch(render([decision],{e1:{...order,terminal:true}}), /Waits for approval/);
  assert.doesNotMatch(render([{...decision,kind:'ask'}],{e1:order}), /Waits for approval/);
  assert.doesNotMatch(render([decision],{}), /Waits for approval/);
  // A call of the reply that waits says it itself.
  assert.doesNotMatch(render([decision],{e1:order},'s1','m1',[{type:'tool',tool:'bash',tool_call_id:'c',state:'waiting',reason:'approval'}]), /Waits for approval/);
  assert.match(render([decision],{e1:order},'s1','m1',[{type:'tool',tool:'bash',tool_call_id:'c',state:'running'}]), /Waits for approval/);
});

test('a failed assistant retains the streamed text alongside the error notice', () => {
  globalThis.approvalState={currentSessionId:'s1',pendingDecisions:[],executionUpdateOrders:{}};
  const html = renderToStaticMarkup(createElement(AssistantBubble,{msg:{
    id:'failed', role:'assistant',rowKind:'assistant', status:'error', content:'provider disconnected',
    blocks:[{type:'thinking',text:'Checking evidence'},{type:'text',text:'Partial response'}],
  },sessionIdOverride:'s1'}));
  assert.match(html, /Checking evidence/);
  assert.match(html, /Partial response/);
  assert.match(html, /provider disconnected/);
});

test('historical tool-schema errors render recovery copy while keeping diagnostics in details', () => {
  const upstream = `API Error: HTTP 400: Invalid schema for function 'Workflow': At schema path /properties/path, schema must specify a type`;
  const legacyDetail = `[error] LLMError: Claude Code: API Error: 502 HTTP 400: {"message":"Invalid schema for function 'Workflow': At schema path /properties/path, schema must specify a type", "type":"invalid_request_error", "param":"tools[16].parameters", "code":"invalid_function_parameters"}`;
  globalThis.approvalState={currentSessionId:'s1',pendingDecisions:[],executionUpdateOrders:{}};

  const said = { errorHeadline: 'The model rejected the definition of Workflow’s path parameter before it could reply.' };
  for (const msg of [
    { id:'current', role:'assistant', rowKind:'assistant', status:'error', content:upstream, errorDetail:upstream, ...said, blocks:[{type:'text',text:upstream}] },
    { id:'legacy', role:'assistant', rowKind:'assistant', status:'error', content:legacyDetail, errorDetail:legacyDetail, ...said },
  ]) {
    const html = renderToStaticMarkup(createElement(AssistantBubble,{msg,sessionIdOverride:'s1'}));
    const detailsAt = html.indexOf('class="turn-error-details"');
    assert.ok(detailsAt > 0, html);
    assert.match(html.slice(0, detailsAt), /The model rejected the definition of Workflow’s path parameter before it could reply/);
    assert.doesNotMatch(html.slice(0, detailsAt), /API Error|Invalid schema for function/);
    assert.match(html.slice(detailsAt), /aria-expanded="false"/);
    assert.match(html.slice(detailsAt), /data-motion-drawer="false"/);
    assert.match(html.slice(detailsAt), /Invalid schema for function/);
  }
  const partial = "API Error: a 429 means the earlier request was throttled. I added backoff.";
  const msg = { id: "partial", role: "assistant", rowKind: "assistant", status: "error",
    content: partial, errorDetail: legacyDetail, blocks: [{ type: "text", text: partial }] };
  const html = renderToStaticMarkup(createElement(AssistantBubble, { msg, sessionIdOverride: "s1" }));
  assert.ok(html.slice(0, html.indexOf('class="turn-error-details"')).includes(partial));

});

function renderBlocks(blocks, status='running', usage) {
  globalThis.approvalState={currentSessionId:'s1',pendingDecisions:[],executionUpdateOrders:{}};
  return renderToStaticMarkup(createElement(AssistantBubble,{msg:{id:'m1',role:'assistant',rowKind:'assistant',status,blocks,usage},sessionIdOverride:'s1'}));
}
test('only the final active execution segment animates and text ends that animation', () => {
  const blocks=[{type:'thinking',text:'Earlier'},{type:'text',text:'Update'},{type:'thinking',text:'Current'}];
  assert.deepEqual([...renderBlocks(blocks).matchAll(/data-active="(true|false)"/g)].map(m=>m[1]),['false','true']);
  assert.doesNotMatch(renderBlocks([...blocks,{type:'text',text:'Answer'}]), /data-active="true"/);
  assert.doesNotMatch(renderBlocks(blocks,'done'), /data-active="true"/);
});
test('assistant replies do not display the usage footer', () => {
  assert.doesNotMatch(renderBlocks([{type:'text',text:'Answer'}],'done',{input_tokens:89000,output_tokens:327,service_tiers:['priority']}), /runtime-usage-footer|Fast served|89.0k/);
});

test('only the original empty reply placeholder has the new logo', () => {
  assert.match(renderBlocks([]), /class="thinking-status"/);
  assert.doesNotMatch(renderBlocks([{type:'thinking',text:'Current'}]), /class="thinking-status"/);
  assert.doesNotMatch(renderBlocks([{type:'text',text:'Answer'}]), /class="thinking-status"/);
  globalThis.approvalState={currentSessionId:'s1',pendingDecisions:[],executionUpdateOrders:{}};
  const activeTool=renderToStaticMarkup(createElement(AssistantBubble,{msg:{
    id:'m1',role:'assistant',rowKind:'assistant',status:'running',content:'Update',
    blocks:[{type:'text',text:'Update'},{type:'tool',tool:'search',tool_call_id:'t1',state:'running'}],
  }}));
  assert.doesNotMatch(activeTool, /class="thinking-status"/);
  for (const status of ['done','error','cancelled','interrupted']) {
    assert.doesNotMatch(renderBlocks([{type:'thinking',text:'Current'}],status), /class="thinking-status"/);
  }
  assert.doesNotMatch(render([decision],{e1:order}), /class="thinking-status"/);
});

test('live tools suppress motion alongside text and retry keeps its status label', () => {
  globalThis.approvalState={currentSessionId:'s1',pendingDecisions:[],executionUpdateOrders:{}};
  const msg={id:'m1',role:'assistant',rowKind:'assistant',status:'running',content:'Update',
    blocks:[{type:'tool',tool:'search',tool_call_id:'t1',state:'running'},{type:'text',text:'Update'}]};
  const html=renderToStaticMarkup(createElement(AssistantBubble,{msg}));
  assert.doesNotMatch(html, /class="thinking-status"/);
  assert.doesNotMatch(html, /class="thinking-status"/);
  const parallelThinking=renderToStaticMarkup(createElement(AssistantBubble,{msg:{...msg,
    blocks:[...msg.blocks,{type:'thinking',text:'Current'}]}}));
  assert.equal([...parallelThinking.matchAll(/data-active="true"/g)].length,1);
  // The reply ends in text: the retry is a row of its own after it.
  const retry=renderToStaticMarkup(createElement(AssistantBubble,{msg:{...msg,retryStatus:{attempt:2,reason:'transport'}}}));
  assert.match(retry,/class="retry-strip">transport/);
  assert.doesNotMatch(retry,/retry-tag|retry-step/);
  assert.doesNotMatch(retry,/class="thinking-status"/);
  // The reply ends in a tool group: its row carries the tag and its
  // timeline ends with the retry row; no row of its own.
  const inGroup=renderToStaticMarkup(createElement(AssistantBubble,{msg:{...msg,content:'',
    blocks:[{type:'tool',tool:'search',tool_call_id:'t1',state:'running'}],retryStatus:{attempt:3,reason:'network_wait',delayMs:20000}}}));
  assert.match(inGroup,/<section data-active="false"><span class="retry-tag">network_wait<\/span><span class="retry-step">network_wait<\/span><\/section>/);
  assert.doesNotMatch(inGroup,/retry-strip/);
  // A finished reply shows no retry.
  assert.doesNotMatch(renderToStaticMarkup(createElement(AssistantBubble,{msg:{...msg,status:'cancelled',retryStatus:{attempt:2,reason:'transport'}}})),/retry-/);
  const modelRetry=renderToStaticMarkup(createElement(AssistantBubble,{msg:{id:"m1",role:"assistant",status:"running",retryStatus:{attempt:2}}}));
  assert.doesNotMatch(modelRetry,/class="thinking-status"/);
  assert.match(modelRetry,/class="retry-strip"/);
  assert.doesNotMatch(renderToStaticMarkup(createElement(AssistantBubble,{msg:{...msg,status:'cancelled'}})),/class="thinking-status"/);
});

test('interrupted empty and partial replies show terminal status', () => {
  const label = 'This reply was interrupted';
  for (const blocks of [[],[{type:'text',text:'Saved partial reply'}]]) {
    const html=renderBlocks(blocks,'interrupted');
    assert.match(html, new RegExp(label));
    assert.doesNotMatch(html, /data-active="true"|typing-indicator/);
    if (blocks.length) assert.match(html,/Saved partial reply/);
  }
  assert.doesNotMatch(renderBlocks([],'done'),new RegExp(label));
});

test('a reply the reader stopped carries no note, and one stopped before any output leaves no row', () => {
  assert.equal(renderBlocks([],'cancelled'), '');
  const partial=renderBlocks([{type:'text',text:'Saved partial reply'}],'cancelled');
  assert.match(partial,/Saved partial reply/);
  assert.doesNotMatch(partial,/You stopped this reply|turn-stopped-note|data-active="true"|typing-indicator/);
});

test('a split pane keeps its own sub-agent cards in its timeline, whatever session has focus', () => {
  globalThis.approvalState={currentSessionId:'focused',pendingDecisions:[],executionUpdateOrders:{}};
  // The server decides which cards are this conversation's (transcript/rows.py).
  const card=(session)=>({id:'card1',role:'assistant',rowKind:session==='peer'?'sub_agent_step':'external_reference',content:'',attach:{session_id:session,label:'Helper',status:'running'}});
  const draw=(session)=>renderToStaticMarkup(createElement(AssistantBubble,{msg:{
    id:'m1',role:'assistant',rowKind:'assistant',status:'done',blocks:[{type:'text',text:'Done'}],attachCards:[card(session)],
  },sessionIdOverride:'peer'}));
  assert.doesNotMatch(draw('peer'), /attach-row/);
  assert.match(draw('other'), /attach-row/);
});

test('a failed reply stops showing its error once a newer message follows it', () => {
  const failed = { id:'failed', role:'assistant', rowKind:'assistant', status:'error', content:'', errorDetail:'[error] refused' };
  const draw = (messageOrder, rows, msg = failed, chinese = false) => {
    globalThis.approvalState={chinese,currentSessionId:'s1',pendingDecisions:[],executionUpdateOrders:{},messageOrder:{s1:messageOrder},rows};
    return renderToStaticMarkup(createElement(AssistantBubble,{msg,sessionIdOverride:'s1'}));
  };
  const rows = { u1:{id:'u1',role:'user'}, failed, u2:{id:'u2',role:'user'} };
  assert.match(draw(['u1','failed'], rows), /could not be completed/);
  assert.match(draw(['u1','failed'], rows, failed, true), /本次回复未能完成。/);
  // The headline is the Worker's sentence, whatever the reason or the raw text says.
  const told = { ...failed, errorReason:'auth', errorHeadline:'Cursor is not signed in.', errorHeadlineZh:'Cursor 没有登录。' };
  const title = (chinese) => /turn-error-title">([^<]*)</.exec(draw(['u1','failed'], { ...rows, failed: told }, told, chinese))[1];
  assert.deepEqual([title(false), title(true)], ['Cursor is not signed in.', 'Cursor 没有登录。']);
  // Nothing but the error: no row at all.
  assert.equal(draw(['u1','failed','u2'], rows), '');
  // What it wrote before failing stays, without the notice.
  const partial = { ...failed, blocks:[{type:'text',text:'Partial response'}] };
  const html = draw(['u1','failed','u2'], { ...rows, failed: partial }, partial);
  assert.match(html, /Partial response/);
  assert.doesNotMatch(html, /could not be completed/);
});
