import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync, existsSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';
import { parseHTML } from 'linkedom';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { useStore } from 'zustand';
const rootURL = new URL('../../../../', import.meta.url);
const Scope = React.createContext(null);
globalThis.searchScopeHook = selector => useStore(React.useContext(Scope), selector);
registerHooks({
 resolve(s,c,next) {
  const mocks = {
   '@/lib/agents/branch-settings': 'export const persistBranchSettings = () => {}; export const draftTouchedPatch = () => ({})',
   '@/lib/session-store/session-scope': 'export const useSessionScope = s => globalThis.searchScopeHook(s)',
   '@/lib/i18n': 'export const useTranslation = () => globalThis.searchTranslation; export const translateText = en => en',
   '@/lib/prefs/settings-cache': 'export const cachedFetch = async () => globalThis.searchCatalog; export const useSettingsData = () => globalThis.searchCatalog; export const refreshSettings = async () => true; export const setCachedSettings = () => {}; export const prefetchSettings = () => {}; export const invalidate = () => {}',
   '@/components/ui/search-input': 'export const SearchInput = () => null',
   './owner-auth-bootstrap.ts': 'export const waitForOwnerAuthBootstrap = async () => {}; export const adoptOwnerAuthToken = async () => {}',
   './auth/owner-auth-bootstrap.ts': 'export const waitForOwnerAuthBootstrap = async () => {}; export const adoptOwnerAuthToken = async () => {}',
   '@/lib/net/ws/socket': 'export const getSocket = () => globalThis.searchSocket',
  };
  if (s.endsWith('.module.css')) return {url:'data:text/javascript,export default {}',shortCircuit:true};
  if(c.parentURL?.endsWith('/settings/search-providers/index.tsx') && ['./detail','./item'].includes(s)) {
   return {url:'data:text/javascript,'+encodeURIComponent(s==='./detail'?'export const SearchProviderDetail = props => {globalThis.searchDetail = props; return null}':'export const SearchProviderItem = () => null'),shortCircuit:true};
  }
  if (mocks[s]) return {url:'data:text/javascript,'+encodeURIComponent(mocks[s]),shortCircuit:true};
  const base=s.startsWith('@/')?new URL(s.slice(2),rootURL).href:s.startsWith('.')&&!/\.[a-z]+$/i.test(s)?new URL(s,c.parentURL).href:null;
  if(base) for(const suffix of ['.ts','.tsx','/index.ts']) if(existsSync(fileURLToPath(base+suffix)))return {url:base+suffix,shortCircuit:true};
  return next(s,c);
 },
 load(url,c,next) {
  if(url.endsWith('.tsx'))return {format:'module',shortCircuit:true,source:ts.transpileModule(readFileSync(fileURLToPath(url),'utf8'),{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.ESNext}}).outputText};
  return next(url,c);
 }
});
const {window}=parseHTML('<!doctype html><html><body></body></html>');
window.location={href:'http://localhost/settings',pathname:'/settings',search:'',hash:'',origin:'http://localhost'};
Object.assign(globalThis,{window,document:window.document,HTMLElement:window.HTMLElement,IS_REACT_ACT_ENVIRONMENT:true,WebSocket:{OPEN:1}});
const {getSessionStore,dropSessionStore,DEFAULT_SCOPE_SETTINGS}=await import('../../../../lib/session-store/session-scope-registry.ts');
const {useToolsToggles}=await import('../../../../components/chat/composer/controls/toggles/use-tools-toggles.ts');
const {useSandboxToggle}=await import('../../../../components/chat/composer/controls/toggles/use-sandbox-toggle.ts');
async function fixture(fn) {
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
 const stores=Object.fromEntries(['A','B'].map(id=>[id,getSessionStore(id,{draft:'',settings:{...DEFAULT_SCOPE_SETTINGS,sandbox:id==='A'},running:null})]));
 const hooks={};const listeners=new Map();const frames=[];
 globalThis.searchSocket={readyState:1,send:s=>frames.push(JSON.parse(s)),addEventListener:(n,f)=>{if(!listeners.has(n))listeners.set(n,new Set());listeners.get(n).add(f)},removeEventListener:(n,f)=>listeners.get(n)?.delete(f)};
 const reply=(frame,sandbox)=>{for(const f of [...listeners.get('message')||[]])f({data:JSON.stringify({type:'sandbox_changed',data:{session_id:frame.session_id,action:frame.action,request_id:frame.request_id,sandbox,sandbox_available:true}})});};
 function Probe({id,persisted}) {hooks[id]={...useToolsToggles(),...useSandboxToggle(id,persisted)};return null;}
 const render=async (ids,persisted=true)=>act(async()=>root.render(React.createElement(React.Fragment,null,...ids.map((id,i)=>React.createElement(Scope.Provider,{key:i,value:stores[id]},React.createElement(Probe,{id,persisted}))))));
 try {await fn({hooks,stores,frames,reply,render});}finally{await act(async()=>root.unmount());host.remove();dropSessionStore('A');dropSessionStore('B');}
}
test('Search follows the current scope when both sessions have equal values',()=>fixture(async({hooks,stores,render,frames,reply})=>{
 await render(['A']);await act(async()=>reply(frames.at(-1),true));await render(['B']);await act(async()=>reply(frames.at(-1),false));
 await act(async()=>{hooks.B.toggleWebSearch();});
 assert.equal(stores.A.getState().settings.webSearch,true);
 assert.equal(stores.B.getState().settings.webSearch,false);
}));
test('concurrent Sandbox changes accept only their own replies',()=>fixture(async({hooks,render,frames,reply})=>{
 await render(['A','B']);await act(async()=>{reply(frames[0],true);reply(frames[1],false);});
 await act(async()=>{hooks.A.toggleSandbox();hooks.B.toggleSandbox();});const writes=frames.filter(f=>'sandbox_enabled'in f);
 await act(async()=>reply(writes[0],false));await act(async()=>reply(writes[1],true));
 assert.equal(hooks.A.sandbox,false);assert.equal(hooks.B.sandbox,true);
}));

test('late Sandbox read cannot overwrite a confirmed mutation',()=>fixture(async({hooks,render,frames,reply})=>{
 await render(['A']);const read=frames[0];await act(async()=>hooks.A.toggleSandbox());const write=frames.at(-1);
 await act(async()=>reply(write,false));await act(async()=>reply(read,true));assert.equal(hooks.A.sandbox,false);
}));
test('Sandbox disconnect retains the confirmed selection',()=>fixture(async({hooks,render,frames,reply})=>{
 await render(['A']);await act(async()=>reply(frames[0],true));globalThis.searchSocket.readyState=3;
 await act(async()=>hooks.A.toggleSandbox());assert.equal(hooks.A.sandbox,true);assert.match(hooks.A.sandboxReason,/Could not update/);
}));
test('provisional draft keeps its local Sandbox choice without an inherited read',()=>fixture(async({hooks,render,frames})=>{
 await render(['B'],false);assert.equal(frames.length,0);assert.equal(hooks.B.sandbox,false);
}));
test('during a switch of branch the Sandbox control sends nothing and drops the answers of the branch left',()=>fixture(async({hooks,stores,render,frames,reply})=>{
 const {useSessionStore}=await import('../../../../lib/session-store/index.ts');
 const store=settings=>act(async()=>useSessionStore.getState().setComposerSettings(settings,'B'));
 await store({active_branch_id:'a',branchSettingsPending:false,sandbox:false});
 await render(['B']);await act(async()=>reply(frames.at(-1),false));
 await act(async()=>hooks.B.toggleSandbox());const write=frames.at(-1);
 assert.deepEqual([write.branch_id,write.sandbox_enabled],['a',true]);
 const sent=frames.length;
 await store({active_branch_id:'b',branchSettingsPending:true,sandbox:undefined});
 await act(async()=>reply(write,true));
 assert.equal(stores.B.getState().settings.sandbox,undefined,'the answer for the branch left is not this one\'s');
 await act(async()=>hooks.B.toggleSandbox());
 assert.equal(frames.length,sent,'nothing is read or written until the branch is read');
 await store({branchSettingsPending:false,sandbox:true});
 await act(async()=>reply(frames.at(-1),true));await act(async()=>hooks.B.toggleSandbox());
 assert.deepEqual([frames.at(-1).branch_id,frames.at(-1).sandbox_enabled],['b',false]);
}));
test('defers initial set_sandbox read while session load is in flight without re-rendering on status transitions',()=>fixture(async({render,frames})=>{
 const {useSessionStore}=await import('../../../../lib/session-store/index.ts');
 let renders=0;
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
 const {getSessionStore,dropSessionStore,DEFAULT_SCOPE_SETTINGS}=await import('../../../../lib/session-store/session-scope-registry.ts');
 const store=getSessionStore('S',{draft:'',settings:{...DEFAULT_SCOPE_SETTINGS},running:null});
 function Counter(){renders++;useSandboxToggle('S',true);return null;}
 await act(async()=>useSessionStore.getState().setTranscriptReadStatus('S','loading'));
 try {
  await act(async()=>root.render(React.createElement(Scope.Provider,{value:store},React.createElement(Counter))));
  const afterMount=renders;
  assert.equal(frames.length,0,'must not send set_sandbox while load_session is pending');
  await act(async()=>useSessionStore.getState().setTranscriptReadStatus('S','ready'));
  assert.equal(renders,afterMount,'transcriptReadStatus transitions must not re-render Composer');
  assert.equal(frames.length,1,'sends set_sandbox once loading finishes if unseeded');
 } finally {
  await act(async()=>root.unmount());host.remove();dropSessionStore('S');
 }
}));
test('failed default-provider save keeps the prior selection and shows an error',async()=>{
 globalThis.searchTranslation={t:x=>x,text:x=>x};
 globalThis.searchCatalog={providers:[{id:'tavily',name:'Tavily',available:true,priority:100},{id:'exa',name:'Exa',available:true,priority:90}],default:'tavily'};
 globalThis.fetch=async()=>Response.json({error:'test failure'},{status:500});
 const {SearchProvidersSection}=await import('../../../../components/settings/search-providers/index.tsx');
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
 try {
  await act(async()=>root.render(React.createElement(SearchProvidersSection)));
  await act(async()=>globalThis.searchDetail.onSetDefault('exa'));
  assert.equal(globalThis.searchDetail.defaultId,'tavily');assert.ok(host.querySelector('[role="alert"]'));
 } finally {await act(async()=>root.unmount());host.remove();}
});
