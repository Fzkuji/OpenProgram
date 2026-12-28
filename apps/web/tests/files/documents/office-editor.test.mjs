import test from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const moduleUrl = `/api/documents/office-module/${'a'.repeat(64)}.js`;
registerHooks({ resolve(specifier, context, next) {
  if (specifier === moduleUrl) return {url: 'data:text/javascript,' + encodeURIComponent(`
    export const mountOfficeEditor = (...args) => globalThis.officeFixture.mount(...args);
    export const createOfficeEditor = (...args) => globalThis.officeFixture.mount(...args).activate();
  `), shortCircuit: true};
  if (specifier === '@/lib/i18n') return {url: 'data:text/javascript,export const translateText = (en) => en;', shortCircuit: true};
  // Sibling modules are imported without their extension.
  if (specifier.startsWith('./') && !/\.[a-z]+$/i.test(specifier) && context.parentURL?.includes('/lib/')) {
    const url = new URL(specifier + '.ts', context.parentURL);
    if (existsSync(fileURLToPath(url))) return {url: url.href, shortCircuit: true};
  }
  return next(specifier, context);
} });
const {createBoundOfficeEditor, officeHostAvailability, OFFICE_EDITOR_DISABLED} = await import('../../../lib/documents/office-editor.ts');
function fixture(status = 'ready') {
  let resolveActivation, started;
  const mounted = new Promise(resolve => {started = resolve;});
  const activation = new Promise(resolve => {resolveActivation = resolve;});
  const state = {destroyed: 0, attached: 0};
  const editor = {getState: () => ({status}), destroy: async () => {state.destroyed++;}};
  globalThis.officeFixture = {mount() {started(); return {activate: () => activation, destroy: editor.destroy};}};
  const options = {container: {}, bytes: new Blob(['pptx']), fileName:'slides.pptx', moduleUrl,
    hostUrl:'http://host-test.office.localhost:18100/office-host.html',
    controller:{getState:()=>({editorRevision:0}),attachRichEditor:()=>{state.attached++;return ()=>{};}}};
  return {options,state,mounted,finish:()=>resolveActivation(editor)};
}

test('closing a document destroys its pending Office host before activation finishes', async () => {
  const f=fixture(), abort=new AbortController();
  const pending=createBoundOfficeEditor({...f.options,signal:abort.signal});
  void pending.catch(()=>{});
  await f.mounted;
  abort.abort();
  try {
    assert.equal(f.state.destroyed,1,'pending mount must stop immediately');
    await assert.rejects(pending,{name:'AbortError'});
    assert.equal(f.state.attached,0);
  } finally {f.finish(); await pending.catch(()=>{});delete globalThis.officeFixture;}
});

test('startup deadline covers activation and never attaches a timed-out editor', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const f=fixture();
  const pending=createBoundOfficeEditor(f.options);
  void pending.catch(()=>{});
  await f.mounted;
  t.mock.timers.tick(45000);
  try {
    assert.equal(f.state.destroyed,1,'deadline must destroy a pending mount');
    await assert.rejects(pending,/did not finish loading/);
    assert.equal(f.state.attached,0);
  } finally {f.finish();await pending.catch(()=>{});delete globalThis.officeFixture;}
});


test('host activation alone does not publish an opening native document', async () => {
  let options, instance;
  const f=fixture();
  globalThis.officeFixture.mount=(_container, value)=>{
    options=value;
    instance={getState:()=>({status:'opening'}),destroy:async()=>{}};
    return {activate:async()=>instance,destroy:instance.destroy};
  };
  let published=false;
  const pending=createBoundOfficeEditor(f.options).then(value=>{published=true;return value;});
  while (!options) await Promise.resolve();
  for(let i=0;i<8;i++) await Promise.resolve();
  assert.equal(published,false);
  assert.equal(f.state.attached,0);
  options.onReady();
  assert.equal(await pending,instance);
  assert.equal(f.state.attached,1);
  delete globalThis.officeFixture;
});

for (const reason of ['abort', 'timeout']) {
  test(`native readiness remains cancellable by ${reason} after activation`, async t => {
    t.mock.timers.enable({apis:['setTimeout']});
    const f=fixture('opening'), abort=new AbortController();
    const pending=createBoundOfficeEditor({...f.options,signal:abort.signal});
    void pending.catch(()=>{});
    await f.mounted;
    f.finish();
    for(let i=0;i<8;i++) await Promise.resolve();
    if(reason === 'abort') abort.abort();
    else t.mock.timers.tick(45000);
    await assert.rejects(pending, reason === 'abort' ? {name:'AbortError'} : /did not finish loading/);
    assert.equal(f.state.destroyed,1);
    assert.equal(f.state.attached,0);
    delete globalThis.officeFixture;
  });
}

test('the selection is read by the plugin, whose failures are the caller\'s and not errors of the document', async t => {
  let options, answer = async () => ({touched:true}); const shown = [], asked = [];
  const f = fixture();
  globalThis.officeFixture.mount = (_container, value) => {
    options = value;
    const instance = {getState:()=>({status:'ready',readonly:false}), destroy:async()=>{}, invokePlugin:(...given)=>{asked.push(given); return answer();}};
    return {activate:async()=>instance, destroy:instance.destroy};
  };
  const selection = {plugin:'asc.{1}', configUrl:'/internal/x/config.json'};
  const open = (more) => createBoundOfficeEditor({...f.options, onError:(error)=>shown.push(error.message), ...more});
  try {
    assert.equal(await (await open({})).readSelection('word'), null);
    assert.equal('plugins' in options, false, 'an editor opened for something else gets no plugin');
    const editor = await open({selection});
    assert.deepEqual(options.plugins, {configUrls:['/internal/x/config.json'], autostart:['asc.{1}']});
    options.onPluginReady('asc.{1}');
    assert.deepEqual(await editor.readSelection('cell'), {touched:true});
    assert.deepEqual(asked, [['asc.{1}', {editor:'cell', editable:true}]]);
    answer = () => { const error = new Error('plugin failed'); const failed = Promise.reject(error); options.onError(error); options.onError(new Error('engine failed')); return failed; };
    await assert.rejects(editor.readSelection('cell'), /plugin failed/);
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.deepEqual(shown, ['engine failed']);
    answer = async () => undefined;
    await assert.rejects(editor.readSelection('cell'), /did not tell/);
    // A plugin that never started: the caller goes on without it.
    const without = await open({selection});
    t.mock.timers.enable({apis:['setTimeout']});
    const waiting = without.readSelection('cell');
    t.mock.timers.tick(3000);
    assert.equal(await waiting, null);
  } finally { delete globalThis.officeFixture; }
});

test('a disabled ONLYOFFICE application is reported, not thrown as a startup failure', async () => {
  const answer = (body) => async () => new Response(JSON.stringify(body), {status: 200});
  const disabled = await officeHostAvailability('abc', answer({available:false, reason:OFFICE_EDITOR_DISABLED}));
  assert.equal(disabled.reason, 'office_editor_disabled');
  await assert.rejects(officeHostAvailability('abc', answer({available:false, reason:'invalid_session_id'})), /invalid_session_id/);
});

test("a sheet checkpoints exports before serialization and advances only after successful staging", async () => {
  let point = "start", during, reject = false, readonly = false;
  const selection = { plugin: "sheet", configUrl: "/internal/sheet/config.json" };
  const requests = [];
  const f = fixture();
  globalThis.officeFixture.mount = (_, options) => {
    const instance = {
      getState: () => ({ status: "ready", readonly, dirty: false }),
      invokePlugin: async (name, request) => {
        assert.equal(name, selection.plugin);
        assert.equal(request.editor, "cell");
        assert.equal(request.checkpoint, true);
        requests.push(request.editable);
        return { point };
      },
      async save() {
        if (reject) throw new Error("staging failed");
        if (during) point = during;
        return new File(["sheet"], "book.ods");
      },
      destroy: async () => {},
    };
    options.onPluginReady(selection.plugin);
    return { activate: async () => instance, destroy: instance.destroy };
  };
  const open = options => createBoundOfficeEditor({ ...f.options, fileName: "book.ods", selection, ...options });
  try {
    const editor = await open({});
    assert.equal(await editor.commitPendingChanges(), false);
    point = "first";
    during = "second";
    await editor.save(undefined, { commitPendingInput: false });
    assert.equal(await editor.commitPendingChanges(), true, "newer input was not serialized");
    reject = true;
    await assert.rejects(editor.save(), /staging failed/);
    assert.equal(await editor.commitPendingChanges(), true);
    reject = false;
    await editor.save();
    assert.equal(await editor.commitPendingChanges(), false);
    point = "start";
    assert.equal(await editor.commitPendingChanges(), true, "undo after a save still needs an export");
    assert.deepEqual(requests, [true, false, true, false, true, false, true, true]);
    readonly = true;
    assert.equal(await editor.commitPendingChanges(), false);
    assert.equal(requests.length, 8);
    for (const kind of [{ readonly: true }, { exportOnly: true }, { fileName: "a.docx" }]) {
      assert.equal((await open(kind)).commitPendingChanges, undefined);
    }
  } finally { delete globalThis.officeFixture; }
});
