import assert from 'node:assert/strict';
import test from 'node:test';
import { build } from 'esbuild';
import { createRequire } from 'node:module';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { parseHTML } from 'linkedom';
const require = createRequire(import.meta.url);
const mocks = {
  '@/lib/i18n': 'export const useTranslation=()=>({text:en=>en}); export const translateText=(en)=>en;',
  '@/lib/net/ws/ws-request': `export const wsRequest=(action,payload)=>globalThis.host.query(action,payload);
    export const idempotencyKeyFor=()=>"key"; export class MutationRegistryCapacityError extends Error {}
    export const reconcileWsMutation=()=>{}; export const wsMutationRequest=(_key,run)=>run();`,
  '@/lib/session-store': 'const state={currentSessionId:null}; export const useSessionStore=Object.assign(fn=>fn(state),{getState:()=>state,subscribe:()=>()=>{}});',
  '@/lib/nav/navigate': 'export const navigate=()=>{};',
  '@/lib/tabs/center-tabs-store': `const state={tabs:[],activeId:null,openFileTab:(...args)=>globalThis.host.opened.push(args),closeTab:()=>{}};
    export const useCenterTabs=Object.assign(fn=>fn(state),{getState:()=>state});`,
  '@/lib/files/drafts/file-drafts': `export const hasDocumentDraftsForPath=async()=>globalThis.host.drafted;
    export const renameWithoutDrafts=async(_p,_a,_b,run)=>({ok:(await run()).status==='ready'});`,
  '@/lib/files/files-shared': 'export const fileResponseMatchesOwner=()=>true;',
  // The tree's ContextMenu, flattened: the content of the last right-clicked
  // row renders inline, its items as plain buttons.
  '@/components/ui/context-menu': `import React from 'react';
    export const ContextMenu=({children})=><>{children}</>; export const ContextMenuTrigger=({children})=>children;
    export const ContextMenuContent=({children})=><div data-menu>{children}</div>; export const ContextMenuSeparator=()=>null;
    export const ContextMenuSub=()=>null; export const ContextMenuSubContent=()=>null; export const ContextMenuSubTrigger=()=>null;
    export const ContextMenuItem=({children,disabled,onSelect})=><button data-menu-item disabled={disabled} onClick={onSelect}>{children}</button>;`,
  '@/components/ui/confirm-dialog': `import React from 'react'; export const chooseAction = async () => 'cancel';
    export const ConfirmDialog=({onConfirm})=><button data-confirm onClick={onConfirm}>Confirm</button>;`,
  '../explorer/pierre-file-tree': `import React,{forwardRef,useImperativeHandle} from 'react';
    const Tree=forwardRef(({entries=[],matches=[],onContextMenu},ref)=>{
      useImperativeHandle(ref,()=>({getScrollState:()=>null,scrollToTop:()=>{},reveal:()=>true}));
      return <div>{(entries.length?entries:matches).map(e=><button key={e.path} data-entry={e.path}
        onContextMenu={event=>onContextMenu(event,e.path,e.type)}>{e.path}</button>)}</div>;
    }); export const PierreFileTree=Tree; export const PierreSearchTree=Tree;`,
  '../explorer/explorer-header': `import React from 'react'; export const copyText=async()=>true;
    export const ExplorerHeader=({actions,onQueryChange,onModeChange,onSearchOpenChange,onMoveResult,onOpenResult,textOptions,folder,resultCount,resultIndex})=><div
      data-count={resultCount} data-index={resultIndex} data-folder={folder}>{actions}
      <button data-search onClick={()=>onQueryChange('apple')}>Search apple</button>
      <button data-contents onClick={()=>{onSearchOpenChange(true);onModeChange('contents');}}>Contents</button>
      <button data-regex onClick={()=>textOptions.onRegexChange(true)}>Regex</button>
      <button data-next onClick={()=>onMoveResult(1)}>Next</button><button data-open onClick={()=>onOpenResult()}>Open</button></div>;`,
  '../file-management': `import React from 'react'; export const FileBreadcrumb=()=>null; export const FileDetails=()=>null;
    export const FileSortMenu=()=>null; export const useFileSort=()=>['name:asc:folders:hidden:ignored',()=>{}];
    export const invalidateFolderSizes=()=>{};`,
};
const bundle=await build({stdin:{contents:'export {FileTree} from "./components/files/tree/file-tree"; export {dispatchChanged} from "./lib/net/ws/changes";',resolveDir:fileURLToPath(new URL('../../../',import.meta.url)),loader:'tsx'},bundle:true,write:false,format:'cjs',platform:'node',jsx:'automatic',plugins:[{name:'host',setup(b){
  b.onResolve({filter:/.*/},({path})=>path in mocks?{path,namespace:'mock'}:undefined);
  b.onLoad({filter:/.*/,namespace:'mock'},({path})=>({contents:mocks[path],loader:'tsx'}));
  b.onResolve({filter:/^react(?:-dom)?(?:\/.*)?$/},({path})=>({path:require.resolve(path),external:true}));
  b.onLoad({filter:/\.css$/},()=>({contents:'export default {};',loader:'js'}));
}}]});
const temporary=mkdtempSync(join(tmpdir(),'op-tree-safety-'));
let FileTree,dispatchChanged;
try{const output=join(temporary,'tree.cjs');writeFileSync(output,bundle.outputFiles[0].text);({FileTree,dispatchChanged}=require(output));}finally{rmSync(temporary,{recursive:true,force:true});}
async function mounted(run){
  const {window}=parseHTML('<html><body><div id="root"></div></body></html>');
  const saved={};for(const key of ['window','document','ResizeObserver','CustomEvent','IS_REACT_ACT_ENVIRONMENT','host'])saved[key]=globalThis[key];
  Object.assign(globalThis,{window,document:window.document,CustomEvent:window.CustomEvent,ResizeObserver:class{observe(){}disconnect(){}},IS_REACT_ACT_ENVIRONMENT:true});
  const requests=[];
  const host=globalThis.host={drafted:false,opened:[],query:async(action,payload)=>{
    requests.push({action,...payload});
    if(action==='list_projects')return {projects:[{id:'A',path:'/A'},{id:'B',path:'/B'}]};
    if(action==='project_file_tree')return {...payload,watch:'top',entries:[{name:'apple.txt',type:'file',size:3,mtime:1},{name:'dest',type:'dir',size:0,mtime:1}]};
    if(action==='project_file_search')return {...payload,results:host.ignoredOnly&&!payload.include_ignored?[]:[{path:'apple.txt',name:'apple.txt',type:'file',size:3,mtime:1}]};
    if(action==='project_text_search')return host.text(payload);
    return {...payload,status:'ready',ok:true};
  }};
  window.alert=()=>{};
  const root=createRoot(window.document.getElementById('root'));
  const render=async projectId=>act(async()=>root.render(React.createElement(FileTree,{projectId})));
  const click=async selector=>act(async()=>{const element=document.querySelector(selector);assert.ok(element,selector);element.dispatchEvent(new window.Event('click',{bubbles:true}));});
  const labels={searchIn:'Search in Folder',copy:'Copy',cut:'Cut',paste:'Paste',delete:'Delete'};
  const menu=async(path,action)=>{
    await act(async()=>document.querySelector(`[data-entry="${path}"]`).dispatchEvent(new window.Event('contextmenu',{bubbles:true})));
    const item=[...document.querySelectorAll('[data-menu-item]')].find(x=>x.textContent===labels[action]);
    assert.ok(item,action);host.menuDisabled=item.disabled;
    if(!item.disabled)await act(async()=>item.dispatchEvent(new window.Event('click',{bubbles:true})));
  };
  try{await render('A');await run({host,requests,render,click,menu,window});}finally{await act(async()=>root.unmount());Object.assign(globalThis,saved);}
}
for(const op of ['copy','cut'])test(`${op} in project A cannot paste the same relative path in B`,()=>mounted(async({render,menu,host,requests})=>{
  await menu('apple.txt',op);await render('B');await menu('dest','paste');
  assert.equal(host.menuDisabled,true);
  assert.equal(requests.filter(x=>['project_file_copy','project_file_rename'].includes(x.action)).length,0);
  await render('A');await menu('dest','paste');
  assert.equal(host.menuDisabled,false);
  assert.ok(requests.some(x=>x.action===`project_file_${op==='cut'?'rename':'copy'}`&&x.project_id==='A'&&x.new_path==='dest/apple.txt'));
}));
test('refresh and an operation in the tree repeat an open search, a change the Worker tells does not',()=>mounted(async({click,menu,requests})=>{
  // The production debounce is driven to its callback; no wall-clock sleeps.
  const original=globalThis.setTimeout;
  globalThis.setTimeout=(callback,delay,...args)=>delay===200?original(callback,0,...args):original(callback,delay,...args);
  const settle=()=>act(async()=>new Promise(resolve=>original(resolve,0)));
  try{
    await click('[data-search]');await settle();
    assert.equal(requests.filter(x=>x.action==='project_file_search').length,1);
    await click('[aria-label="Refresh"]');await settle();
    assert.equal(requests.filter(x=>x.action==='project_file_search').length,2);
    const listed=()=>requests.filter(x=>x.action==='project_file_tree').length, before=listed();
    await act(async()=>dispatchChanged('files',['top']));await settle();
    assert.equal(listed(),before+1);
    assert.equal(requests.filter(x=>x.action==='project_file_search').length,2);
    await menu('apple.txt','delete');await click('[data-confirm]');await settle();
    assert.equal(requests.filter(x=>x.action==='project_file_search').length,3);
    assert.ok(document.querySelector('[data-entry="apple.txt"]'));
  }finally{globalThis.setTimeout=original;}
}));
test('a search without a match offers the ignored files',()=>mounted(async({host,requests})=>{
  const original=globalThis.setTimeout;
  globalThis.setTimeout=(callback,delay,...args)=>delay===200?original(callback,0,...args):original(callback,delay,...args);
  const settle=()=>act(async()=>new Promise(resolve=>original(resolve,0)));
  const press=async label=>act(async()=>[...document.querySelectorAll('button')].find(node=>node.textContent.trim()===label)
    .dispatchEvent(new window.Event('click',{bubbles:true})));
  try{
    host.ignoredOnly=true;
    await press('Search apple');await settle();
    assert.match(document.body.textContent,/No matches/);
    await press('Search ignored files too');await settle();
    assert.deepEqual(requests.filter(x=>x.action==='project_file_search').map(x=>x.include_ignored),[false,true]);
    assert.ok(document.querySelector('[data-entry="apple.txt"]'));
    assert.doesNotMatch(document.body.textContent,/No matches/);
  }finally{globalThis.setTimeout=original;}
}));
const quick=async run=>{
  const original=globalThis.setTimeout;
  globalThis.setTimeout=(callback,delay,...args)=>[200,300].includes(delay)?original(callback,0,...args):original(callback,delay,...args);
  try{await run(()=>act(async()=>new Promise(resolve=>original(resolve,5))));}finally{globalThis.setTimeout=original;}
};
test('a text search lists the lines, moves through them and opens one at its line',()=>mounted(({click,requests,host})=>quick(async settle=>{
  host.text=payload=>({...payload,files:[{path:'src/a.py',lines:[{line:3,text:'  apple = 1'},{line:9,text:'print(apple)'}]},{path:'b.md',lines:[{line:1,text:'Apple'}]}],
    count:3,more:false,incomplete:[],error_code:null});
  await click('[data-contents]');await click('[data-search]');await settle();
  const asked=requests.find(x=>x.action==='project_text_search');
  assert.deepEqual([asked.query,asked.regex,asked.match_case,asked.include_ignored,asked.path],['apple',false,false,false,'']);
  // Names are not searched meanwhile.
  assert.equal(requests.some(x=>x.action==='project_file_search'),false);
  assert.match(document.body.textContent,/3 lines in 2 files/);
  assert.equal(document.querySelector('[data-count]').getAttribute('data-count'),'3');
  await click('[data-next]');await click('[data-next]');
  assert.equal(document.querySelector('[aria-current]').textContent,'1Apple');
  await click('[data-open]');
  assert.deepEqual(host.opened.at(-1),['A','b.md',{scrollToLine:1}]);
  await act(async()=>[...document.querySelectorAll('button')].find(node=>node.textContent==='9print(apple)').dispatchEvent(new window.Event('click',{bubbles:true})));
  assert.deepEqual(host.opened.at(-1),['A','src/a.py',{scrollToLine:9}]);
  // The results stay beside the opened file.
  assert.match(document.body.textContent,/3 lines in 2 files/);
})));
test('a text search says what went wrong and what it left out',()=>mounted(({click,host})=>quick(async settle=>{
  host.text=payload=>({...payload,files:[],error_code:'INVALID_PATTERN',error:'unclosed group'});
  await click('[data-contents]');await click('[data-regex]');await click('[data-search]');await settle();
  assert.match(document.body.textContent,/not a valid regular expression. unclosed group/);
  host.text=payload=>({...payload,files:[],count:0,more:false,incomplete:['TIMEOUT'],error_code:null});
  await click('[aria-label="Refresh"]');await settle();
  assert.match(document.body.textContent,/No matches/);assert.match(document.body.textContent,/stopped after 60 seconds/);
  assert.match(document.body.textContent,/Search ignored files too/);
})));
test('a search can be limited to a folder from its menu',()=>mounted(({click,menu,requests})=>quick(async settle=>{
  await menu('dest','searchIn');
  assert.equal(document.querySelector('[data-folder]').getAttribute('data-folder'),'dest');
  await click('[data-search]');await settle();
  assert.equal(requests.find(x=>x.action==='project_file_search').path,'dest');
})));
test('a file or folder with unsaved changes is not deleted',()=>mounted(async({host,menu,click,requests})=>{
  host.drafted=true;
  await menu('apple.txt','delete');await click('[data-confirm]');
  assert.equal(requests.some(x=>x.action==='project_file_delete'),false);
  host.drafted=false;
  await menu('apple.txt','delete');await click('[data-confirm]');
  assert.ok(requests.some(x=>x.action==='project_file_delete'));
}));
