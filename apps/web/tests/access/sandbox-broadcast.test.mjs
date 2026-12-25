import {readFileSync,readdirSync} from 'node:fs';
import {registerHooks,createRequire} from 'node:module';
import assert from 'node:assert/strict';
import test from 'node:test';
import {fileURLToPath,pathToFileURL} from 'node:url';
const web=fileURLToPath(new URL('../../',import.meta.url));
const ts=createRequire(web+'package.json')('typescript');
// The hook and the frame handlers stay real; what they import is stubbed.
const own=['use-ws.ts',...readdirSync(web+'lib/net/ws/frames').map(name=>'frames/'+name)].map(name=>web+'lib/net/ws/'+name);
const code=new Map(own.map(path=>[pathToFileURL(path).href,ts.transpileModule(readFileSync(path,'utf8'),{compilerOptions:{module:ts.ModuleKind.ESNext}}).outputText]));
const target=pathToFileURL(own[0]).href;
const mocks=new Map();
for(const source of code.values()) for(const m of source.matchAll(/import\s*\{([^}]+)\}\s*from\s*["']([^"']+)["']/g)) {
 if(m[2].startsWith('.')) continue;
 const names=m[1].split(',').map(x=>x.trim().split(/\s+as\s+/)[0]).filter(Boolean);
 mocks.set(m[2],new Set([...(mocks.get(m[2])??[]),...names]));
}
const stub=names=>[...names].map(n=>`export const ${n} = globalThis.probeValues[${JSON.stringify(n)}] ?? (()=>{});`).join('\n');
let cleanup, socket;
const state={sandbox:true};
globalThis.probeValues={
 useEffect:fn=>{cleanup=fn()},
 sameSettingsBranch:(current,data)=>data.active_branch_id===undefined||data.active_branch_id===current.active_branch_id,
 useSessionStore:{getState:()=>({composerSettingsBySession:{A:{active_branch_id:"a"}},setComposerSettings:(patch,id)=>{Object.assign(state,patch);void id}})},
 recordExecutionCursor:()=>({}),consumeCommandErrorFrame:()=>false,
 createSocketFrameReader:(_ws,inOrder)=>({receive:raw=>inOrder([JSON.parse(raw)]),clear(){}}),
 restoreCachedSessionList:async()=>null,
 onLocaleChange:()=>()=>{},
 createExecutionRecovery:()=>({dispose(){}}),
 setSocket:s=>{socket=s},getSocket:()=>socket,waitForOwnerAuthBootstrap:async()=>{},
};
globalThis.location={protocol:'http:',host:'unused'};
// The socket wakes on visibility and network changes; a quiet visible page here.
globalThis.document={visibilityState:'visible',addEventListener(){},removeEventListener(){}};
globalThis.window??=new EventTarget();
window.location??={pathname:'/chat'};
globalThis.WebSocket=class {static OPEN=1;readyState=1;send(){}close(){}};
registerHooks({resolve(s,c,next){
 if(code.has(c.parentURL)&&s.startsWith('.'))return{url:new URL((s==='./frames'?'./frames/index':s)+'.ts',c.parentURL).href,shortCircuit:true};
 if(mocks.has(s))return{url:'data:text/javascript,'+encodeURIComponent(stub(mocks.get(s))),shortCircuit:true};
 return next(s,c);
},load(url,c,next){return code.has(url)?{format:'module',source:code.get(url),shortCircuit:true}:next(url,c)}});
test('global Sandbox updates accept mutations but ignore correlated read/write replies',async()=>{
 const {useWS}=await import(target);useWS();
 await new Promise(resolve=>setImmediate(resolve));
 const reply=(id,value,branch)=>socket.onmessage({data:JSON.stringify({type:'sandbox_changed',data:{session_id:'A',action:'set_sandbox',...(id?{request_id:id}:{}),sandbox:value,...(branch?{active_branch_id:branch}:{})}})});
 try {
  reply(null,false);await new Promise(resolve=>setImmediate(resolve));assert.equal(state.sandbox,false);
  reply(null,true,'b');await new Promise(resolve=>setImmediate(resolve));assert.equal(state.sandbox,false);
  reply('old-read',true);await new Promise(resolve=>setImmediate(resolve));assert.equal(state.sandbox,false);
  reply('old-write',true);await new Promise(resolve=>setImmediate(resolve));assert.equal(state.sandbox,false);
 } finally {cleanup();}
});
