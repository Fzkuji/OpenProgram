import assert from "node:assert/strict";
import test from "node:test";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";
const root = new URL("../../../", import.meta.url);
registerHooks({ resolve(specifier, context, nextResolve) {
  const base = specifier.startsWith("@/") ? new URL(specifier.slice(2), root)
    : specifier.startsWith(".") ? new URL(specifier, context.parentURL) : null;
  if (base) for (const suffix of [".ts", ".tsx", "/index.ts"]) {
    const url = `${base.href}${suffix}`;
    if (existsSync(fileURLToPath(url))) return { url, shortCircuit: true };
  }
  return nextResolve(specifier, context);
} });
const { DocumentController, canDownloadDisk, getOrCreateDocumentController, documentControllers } = await import("../../../lib/files/document/document-controller.ts");
const { isTextBlob } = await import("../../../lib/files/document/document-types.ts");
const a="a".repeat(64), b="b".repeat(64), c="c".repeat(64);
const committed = revision => new Response(JSON.stringify({ok:true,status:"committed",revision}));
class Records {
  values=new Map(); fail=false;
  async get(key) { return structuredClone(this.values.get(key) ?? null); }
  async put(record) {
    if(this.fail) throw new Error("storage unavailable");
    const old=this.values.get(record.key);
    assert.equal(record.storageVersion,old?.storageVersion??0);
    const version=(old?.storageVersion??0)+1;
    this.values.set(record.key,structuredClone({...record,storageVersion:version}));return version;
  }
  async delete(key,version) {
    if(this.fail) throw new Error("storage unavailable");
    assert.equal(version,this.values.get(key)?.storageVersion??0);
    this.values.delete(key);
  }
}
function controller(fetchImpl,store=new Records(),path="notes.txt") {
  return new DocumentController({projectId:"p",path,fetchImpl,draftStore:store,debounceMs:60000,maxDebounceMs:60000});
}

test("real committed envelope publishes the captured bytes and removes the draft",async()=>{
  const calls=[];const store=new Records();
  const value=controller(async(_url,init)=>{calls.push(init);return committed(b)},store);
  await value.hydrate({bytes:"old",revision:a});value.update("new");await value.flush();
  assert.equal(calls.length,1);assert.equal(await calls[0].body.text(),"new");
  assert.equal(calls[0].headers["x-baseline-revision"],a);
  assert.equal(value.getState().draft,null);assert.equal(store.values.size,0);await value.close();
});

test("an edit while a request is pending publishes against the confirmed revision",async()=>{
  let release,started;const hold=new Promise(r=>release=r), start=new Promise(r=>started=r);const calls=[];
  const value=controller(async(_url,init)=>{calls.push(init);if(calls.length===1){started();await hold;}return committed(calls.length===1?b:c)});
  await value.hydrate({bytes:"old",revision:a});value.update("A");const saving=value.flush();await start;
  value.update("A+B");release();await saving;
  assert.deepEqual(await Promise.all(calls.map(call=>call.body.text())),["A","A+B"]);
  assert.deepEqual(calls.map(call=>call.headers["x-baseline-revision"]),[a,b]);await value.close();
});

test("a text the encoding of its file lacks is refused with the reason, and the next one is saved",async()=>{
  const calls=[];
  const value=controller(async(_url,init)=>{calls.push(init);return calls.length===1
    ? Response.json({error:"NOT_IN_ENCODING",message:"no code for: \u{1f600}"},{status:422}) : committed(b)});
  await value.hydrate({bytes:"old",revision:a});value.update("a\u{1f600}");
  await assert.rejects(value.flush(),/no code for/);
  assert.equal(await value.currentDraft().text(),"a\u{1f600}");
  value.update("a");assert.match(value.getState().error.message,/no code for/,"the reason stays until a save succeeds");
  await value.flush();assert.equal(value.getState().error,null);
  assert.deepEqual(await Promise.all(calls.map(call=>call.body.text())),["a\u{1f600}","a"]);
  assert.equal(calls[1].headers["x-document-text"],"true");
  assert.equal(value.getState().status,"idle");await value.close();
});

test("a failed storage transaction blocks PUT and retry persists before sending",async()=>{
  const store=new Records();let calls=0;const value=controller(async()=>{calls++;return committed(b)},store);
  await value.hydrate({bytes:"old",revision:a});store.fail=true;value.update("draft");
  await assert.rejects(value.flush(),/storage unavailable/);assert.equal(calls,0);
  assert.equal(await value.currentDraft().text(),"draft");store.fail=false;await value.flush();assert.equal(calls,1);await value.close();
});

test("conflict blocks close and retains the draft",async()=>{
  const value=controller(async()=>Response.json({error:"CONFLICT"},{status:409}));
  await value.hydrate({bytes:"old",revision:a});value.update("draft");await assert.rejects(value.close(),/Another program changed this file/);
  assert.deepEqual([value.getState().status,value.getState().externalChanged],["error",true]);assert.equal(await value.currentDraft().text(),"draft");
});

test("an uncertain restore survives reconstruction and retries POST with its original identity",async()=>{
  const store=new Records();const posts=[];
  const first=controller(async(url,init)=>{
    if(url.includes("history/content"))return new Response("historic");
    posts.push(init);throw new Error("reply lost");
  },store,"restore.txt");
  await first.hydrate({bytes:"old",revision:a});await assert.rejects(first.restore("v1","before"),/reply lost/);
  assert.equal(posts.length,2);const original=JSON.parse(posts[0].body);
  const calls=[];const second=controller(async(url,init)=>{calls.push({url,init});return committed(b)},store,"restore.txt");
  await second.hydrate({bytes:"historic",revision:b});await second.flush();
  assert.equal(calls.length,1);assert.equal(calls[0].init.method,"POST");
  assert.deepEqual(JSON.parse(calls[0].init.body),original);
  assert.equal(store.values.size,0);assert.equal(await second.getState().snapshot.bytes.text(),"historic");await second.close();
});

test("content for which the Worker names no encoding is not a text",async()=>{
  const value=controller(async()=>new Response(new Uint8Array([0xff,0x00,0xfe]),{headers:{"x-document-revision":a}}),new Records(),"binary.txt");
  const snapshot=await value.load();assert.equal(snapshot.encoding,undefined);assert.equal(isTextBlob(snapshot.bytes),false);await value.close();
});

test("discard waits for an in-flight write before reading the disk version",async()=>{
  let release,started;const hold=new Promise(r=>release=r),start=new Promise(r=>started=r);
  let disk="old";
  const value=controller(async(_url,init)=>{
    if(init?.method==="PUT"){started();await hold;disk="new";return committed(b);}
    return new Response(disk,{headers:{"x-document-revision":disk==="old"?a:b}});
  },new Records(),"discard.txt");
  await value.hydrate({bytes:"old",revision:a});value.update("new");const saving=value.flush();await start;
  const discarding=value.discardDraft();release();await Promise.all([saving,discarding]);
  assert.equal(await value.getState().snapshot.bytes.text(),"new");await value.close();
});

test("rich editor dirty notification requests an export and stages durable bytes",async()=>{
  const records=new Records(); let saves=0;
  const value=controller(async()=>committed(b),records,"office.docx");
  await value.hydrate({bytes:"old",revision:a});
  const editor={getState:()=>({dirty:false}),setReadonly(){},flushPendingSaves:async()=>{},destroy:async()=>{},
    save:async()=>{saves++;await value.stageRichExport(new Blob(["office draft"]));return new File(["office draft"],"office.docx");}};
  value.attachRichEditor(editor); value.markRichEditorDirty(true,editor);
  await value.flush();
  assert.equal(saves,1); assert.equal(await value.getState().snapshot.bytes.text(),"office draft");
  await value.close();
});

test("rich close freezes input before final export and reopens it on failure",async()=>{
  const records=new Records(); let frozen=[]; let value;
  value=controller(async()=>new Response("offline",{status:503}),records,"office.xlsx");
  await value.hydrate({bytes:"old",revision:a});
  const editor={setInputEnabled:(enabled)=>frozen.push(enabled),setReadonly(){},flushPendingSaves:async()=>{},destroy:async()=>{},
    save:async()=>{await value.stageRichExport(new Blob(["draft"]));return new File(["draft"],"office.xlsx");}};
  value.attachRichEditor(editor); value.markRichEditorDirty(true,editor);
  await assert.rejects(value.close());
  assert.deepEqual(frozen,[false,true]); assert.equal(await value.currentDraft().text(),"draft");
});

test("discard revokes the old rich editor callback before clearing durable draft",async()=>{
  const records=new Records();const value=controller(async()=>committed(b),records,"discard-office.docx");
  await value.hydrate({bytes:"old",revision:a});let generation;
  const editor={getState:()=>({dirty:false,readonly:false}),setReadonly(){},flushPendingSaves:async()=>{},destroy:async()=>{},save:async()=>{}};
  value.attachRichEditor(editor);generation=value.getState().editorRevision;
  await value.stageRichExport("draft",generation);await value.discard();
  await assert.rejects(value.stageRichExport("STALE",generation),/generation/);
  assert.equal(value.currentDraft(),null);assert.equal(records.values.size,0);
});

test("discard retains a failed native destroy for an explicit retry",async()=>{
  const records=new Records();const value=controller(async()=>committed(b),records,"discard-retry.docx");
  await value.hydrate({bytes:"old",revision:a});let failed=true;let destroys=0;
  const editor={getState:()=>({dirty:false,readonly:true}),setReadonly(){},flushPendingSaves:async()=>{},destroy:async()=>{destroys++;if(failed)throw new Error("destroy failed");}};
  value.attachRichEditor(editor);await value.stageRichExport("draft");
  await assert.rejects(value.discard(),/destroy failed/);assert.equal(await value.currentDraft().text(),"draft");
  failed=false;await value.discard();assert.equal(destroys,2);assert.equal(value.currentDraft(),null);assert.equal(records.values.size,0);
});

test("closing waits for a pending cell and keeps the editor open when the cell refuses to commit", async () => {
  let refused = true, destroyed = false;
  const saved = [], input = [];
  const value = controller(async (_url, init) => { saved.push(await init.body.text()); return committed(b); }, new Records(), "pending.xlsx");
  await value.hydrate({ bytes: "old", revision: a });
  value.attachRichEditor({
    getState: () => ({ dirty: false, readonly: false }),
    setInputEnabled: enabled => input.push(enabled),
    commitPendingChanges: async () => {
      if (refused) throw new Error("invalid cell");
      return true;
    },
    save: async () => value.stageRichExport("committed"),
    flushPendingSaves: async () => {},
    destroy() { destroyed = true; },
  });
  await assert.rejects(value.close(), /invalid cell/);
  assert.equal(destroyed, false);
  assert.deepEqual(input, [false, true]);
  assert.deepEqual(saved, []);
  refused = false;
  await value.close();
  assert.deepEqual(saved, ["committed"]);
  assert.equal(destroyed, true);
});

test("close exports a native editor only for changes it reported",async()=>{
  for(const dirty of [false,true]){
    const requests=[];
    const value=controller(async(_url,init)=>{requests.push(init?.method);return committed(b);},new Records(),`close-${dirty}.xlsx`);
    await value.hydrate({bytes:"old",revision:a});let exports=0;
    value.attachRichEditor({getState:()=>({dirty,readonly:false}),setReadonly(){},flushPendingSaves:async()=>{},destroy(){},
      save:async(_format,options)=>{assert.notEqual(options?.commitPendingInput,false);exports++;await value.stageRichExport("edited");}});
    await value.close();
    if(dirty){assert.equal(exports,1);assert.equal(await value.getState().snapshot.bytes.text(),"edited");}
    else{assert.equal(exports,0,"a writable editor nobody changed is closed without writing the file");assert.deepEqual(requests,[]);}
  }
});

test("closing asks only about edits the file does not hold, and Don't Save writes nothing",async()=>{
  const requests=[];
  const value=controller(async(_url,init)=>{requests.push(init?.method);return committed(b);},new Records(),"ask.pptx");
  await value.hydrate({bytes:"old",revision:a});let dirty=false;let exports=0;
  value.attachRichEditor({getState:()=>({dirty,readonly:false}),setReadonly(){},flushPendingSaves:async()=>{},destroy(){},
    save:async()=>{exports++;await value.stageRichExport("edited");}});
  assert.equal(value.hasUnsavedChanges(),false,"an opened file nobody changed has nothing to save");
  dirty=true;value.markRichEditorDirty(true);
  assert.equal(value.hasUnsavedChanges(),true,"an engine edit not yet exported is unsaved");
  await value.discard();
  assert.equal(value.hasUnsavedChanges(),false);
  await value.close();
  assert.equal(exports,0,"Don't Save never exports the engine");assert.deepEqual(requests,[]);
  assert.equal(await value.getState().snapshot.bytes.text(),"old");
});

test("restoring history first publishes native edits before replacing the engine", async()=>{
  const published=[];let destroyed=false;
  const value=controller(async(url,init)=>{
    if(url.includes("history/content"))return new Response("history bytes");
    published.push(init.method === "PUT" ? await init.body.text() : "restore");
    return committed(init.method === "PUT" ? b : c);
  },new Records(),"restore-native.docx");
  await value.hydrate({bytes:"old",revision:a});
  value.attachRichEditor({getState:()=>({readonly:false,dirty:true}),setReadonly(){},flushPendingSaves:async()=>{},
    save:async()=>{await value.stageRichExport("native edit");},destroy(){destroyed=true;}});
  await value.restore("version");
  assert.deepEqual(published,["native edit","restore"]);assert.equal(destroyed,true);
  assert.equal(await value.getState().snapshot.bytes.text(),"history bytes");await value.close();
});

test("failed native destruction leaves close retryable and input enabled",async()=>{
  const value=controller(async()=>committed(b),new Records(),"destroy-retry.docx");
  await value.hydrate({bytes:"old",revision:a});let failed=true;const enabled=[];
  value.attachRichEditor({getState:()=>({readonly:true,dirty:false}),setReadonly(){},setInputEnabled:(v)=>enabled.push(v),
    flushPendingSaves:async()=>{},destroy(){if(failed)throw new Error("destroy failed");}});
  await assert.rejects(value.close(),/destroy failed/);assert.deepEqual(enabled,[false,true]);
  assert.notEqual(value.getState().status,"closed");failed=false;await value.close();
  assert.equal(value.getState().status,"closed");
});

test("conversion publishes a new path with absent CAS and preserves source state",async()=>{
  const calls=[];const value=controller(async(url,init)=>{calls.push({url,init});return committed(b);},new Records(),"legacy.doc");
  await value.hydrate({bytes:"legacy",revision:a});
  await value.publishNewDocument("legacy.docx",new Blob(["converted"]),"conversion-id");
  assert.match(calls[0].url,/path=legacy.docx/);
  assert.equal(calls[0].init.headers["x-baseline-revision"],"absent");
  assert.equal(calls[0].init.headers["idempotency-key"],"conversion-id");
  assert.equal(await value.getState().snapshot.bytes.text(),"legacy");
  await assert.rejects(value.publishNewDocument("legacy.doc",new Blob(),"id"),/different file/);
  await value.close();
});

test('another content on disk is told and not shown; refresh coalesces and reads uncached latest bytes',async()=>{
  let body='old',version='v1';const calls=[];
  const value=controller(async(url,init)=>{calls.push({url,init});return url.includes('/stat?')?new Response(JSON.stringify({version})):new Response(body,{headers:{'x-document-revision':body==='old'?a:b,'x-document-version':version}});},new Records(),'refresh.txt');
  await value.load();body='new';version='v2';await value.checkForUpdates();
  assert.equal(value.getState().externalChanged,true);assert.equal(await value.getState().snapshot.bytes.text(),'old');
  const refresh=value.refresh();assert.equal(value.refresh(),refresh);await refresh;
  assert.equal(await value.getState().snapshot.bytes.text(),'new');assert.equal(value.getState().externalChanged,false);
  assert.ok(calls.every(call=>call.init.cache==='no-store'));await value.close();
});
test('refresh failure and local drafts retain the displayed bytes',async()=>{
  let failed=false;const value=controller(async()=>failed?new Response('',{status:503}):new Response('old',{headers:{'x-document-revision':a,'x-document-version':'v1'}}),new Records(),'refresh-draft.txt');
  await value.load();failed=true;await assert.rejects(value.refresh(),/Unable to read/);
  assert.equal(await value.getState().snapshot.bytes.text(),'old');assert.equal(value.getState().restoring,false);
  value.update('local');await assert.rejects(value.refresh(),/draft was retained/);
  assert.equal(await value.currentDraft().text(),'local');await value.discard();
});
test('confirmed autosave reacquires metadata without hiding a later external edit',async()=>{
  let disk='new';const value=controller(async(url,init)=>init?.method==='PUT'?committed(b):url.includes('/stat?')?Response.json({version:disk}):new Response(disk,{headers:{'x-document-revision':disk==='new'?b:c,'x-document-version':disk}}),new Records(),'save-refresh.txt');
  await value.hydrate({bytes:'old',revision:a});value.update('new');await value.flush();
  await value.checkForUpdates();assert.equal(value.getState().snapshot.diskVersion,'new');
  disk='external';await value.refresh();assert.equal(await value.getState().snapshot.bytes.text(),'external');await value.close();
});
test('only another content counts as a changed file: it ends the automatic save, and one that is asked for is compared by the Worker',async()=>{
  const revision={old:a,mine:b,theirs:c};let disk='old',version='v1';const puts=[];
  const value=new DocumentController({projectId:'p',path:'looked-at.txt',draftStore:new Records(),debounceMs:5,maxDebounceMs:5,fetchImpl:async(url,init)=>{
    if(init?.method==='PUT'){puts.push(init.headers['x-baseline-revision']);
      if(puts.at(-1)!==revision[disk])return Response.json({error:'CONFLICT'},{status:409});
      disk=await init.body.text();version='saved';return committed(revision[disk]);}
    return url.includes('/stat?')?Response.json({version}):new Response(disk,{headers:{'x-document-revision':revision[disk],'x-document-version':version,'x-document-encoding':'utf-8'}});
  }});
  const pause=()=>new Promise(resolve=>setTimeout(resolve,40));
  await value.load();version='touched';await value.checkForUpdates();
  assert.deepEqual([value.getState().externalChanged,value.getState().snapshot.diskVersion],[false,'touched']);
  value.update('mine');await pause();assert.deepEqual([disk,puts],['mine',[a]]);
  disk='theirs';version='v3';await value.checkForUpdates();assert.equal(value.getState().externalChanged,true);
  value.update('old');await pause();assert.deepEqual([puts.length,value.getState().status],[1,'dirty']);
  await assert.rejects(value.flush(),/Another program changed this file/);
  await assert.rejects(value.close(),/Another program changed this file/);
  assert.deepEqual([disk,puts,await value.currentDraft().text()],['theirs',[a,b,b],'old']);
  disk='mine';await value.flush();
  assert.deepEqual([disk,value.getState().externalChanged,value.getState().error],['old',false,null]);await value.close();
});
test('refresh replaces a native editor nobody changed without writing the file',async()=>{
  let disk='old';const value=controller(async(_url,init)=>{
    if(init?.method==='PUT'){disk=await init.body.text();return committed(b);}
    return new Response(disk,{headers:{'x-document-revision':disk==='old'?a:b}});
  },new Records(),'refresh-cell.xlsx');await value.load();
  let destroyed=false;value.attachRichEditor({getState:()=>({dirty:false,readonly:false}),setInputEnabled(){},setReadonly(){},flushPendingSaves:async()=>{},
    save:async()=>{await value.stageRichExport('pending cell');},destroy(){destroyed=true;}});
  disk='changed outside';await value.refresh();assert.equal(destroyed,true);
  assert.equal(await value.getState().snapshot.bytes.text(),'changed outside','the disk version is read, not overwritten');await value.close();
});

test("a file reopened while its closed tab is still releasing the document gets a fresh controller", async () => {
  let release;
  const old = getOrCreateDocumentController({ projectId: "p", path: "reopen.txt", fetchImpl: async () => committed(a), draftStore: new Records() });
  old.richEditor = { setInputEnabled() {}, destroy: () => new Promise(resolve => { release = resolve; }) };
  const closing = old.close();
  const reopened = getOrCreateDocumentController({ projectId: "p", path: "reopen.txt", fetchImpl: async () => committed(a), draftStore: new Records() });
  assert.notEqual(reopened, old, "the closing controller is not handed to the new tab");
  await new Promise(resolve => setTimeout(resolve, 0));
  release();
  await closing;
  assert.equal(old.getState().status, "closed");
  assert.notEqual(reopened.getState().status, "closed", "the old close does not close the reopened view");
  assert.equal([...documentControllers.values()].includes(reopened), true, "the reopened controller stays registered");
});

test("a confirmed oversized project read keeps the original available only for that document", async () => {
  const tooLarge = () => Response.json({ error: "PAYLOAD_TOO_LARGE" }, { status: 413 });
  let reply;
  let response = new Promise(resolve => { reply = resolve; });
  const first = controller(() => response, new Records(), "large.docx");
  const other = controller(async () => new Response(null, { status: 403 }), new Records(), "private.docx");
  const late = first.load();
  await assert.rejects(other.load(), { status: 403 });
  reply(tooLarge());
  await assert.rejects(late, { status: 413, code: "PAYLOAD_TOO_LARGE" });
  assert.equal(first.getState().snapshot, null);
  assert.equal(canDownloadDisk(first.getState()), true);
  assert.equal(canDownloadDisk(other.getState()), false);
  response = Promise.resolve(new Response(null, { status: 404 }));
  const retry = first.load();
  assert.equal(canDownloadDisk(first.getState()), false);
  await assert.rejects(retry, { status: 404 });
  assert.equal(canDownloadDisk(first.getState()), false);
  await Promise.all([first.close(), other.close()]);
});

test("a size error from another operation, attachment or proxy does not enable a project download", async () => {
  for (const [status, body] of [[403, "PAYLOAD_TOO_LARGE"], [413, "OTHER"], [413, null], [500, "PAYLOAD_TOO_LARGE"]]) {
    const value = controller(async () => body ? Response.json({ error: body }, { status }) : new Response("proxy", { status }));
    await assert.rejects(value.load(), { status });
    assert.equal(canDownloadDisk(value.getState()), false);
    await value.close();
  }
  const attachment = new DocumentController({ path: "/attachment.docx", sessionId: "s", readOnly: true,
    fetchImpl: async () => Response.json({ error: "PAYLOAD_TOO_LARGE" }, { status: 413 }) });
  await assert.rejects(attachment.load(), { status: 413 });
  assert.equal(canDownloadDisk(attachment.getState()), false);
  await attachment.close();
  const unrelated = controller(async () => { throw Object.assign(new Error("unrelated"), { status: 413, code: "PAYLOAD_TOO_LARGE" }); });
  await assert.rejects(unrelated.load(), { status: 413 });
  assert.equal(canDownloadDisk(unrelated.getState()), false);
  await unrelated.close();
});
