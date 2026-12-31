"""The code loaded into Playwright MCP: an empty tab list is an answer, and a call acts only on its own tab."""
import subprocess
from pathlib import Path
from tests.support.needs import node


@node
def test_empty_tab_response_does_not_dereference_a_missing_header():
    root = Path(__file__).resolve().parents[4]
    shim = root / "openprogram/programs/applications/browser/playwright_background_tabs.cjs"
    fixture = root / "tests/fixtures/browser/response-0079.cjs"
    script = r'''
const Module = require('module'), fs = require('fs');
const fixture = fs.readFileSync(process.argv[1], 'utf8') + "\nclass Backend { async callTool(name, rawArguments = {}, signal) { } }";
function load() {
  const m = new Module('fixture');
  m.filename = '/fixture/playwright-core/lib/coreBundle.js';
  m._compile(fixture, m.filename);
  return m.exports;
}
function response() {
  return {_errors:[],_results:[],_code:[],_includeSnapshot:'explicit',
    _context:{config:{codegen:'none'},currentTab:()=>null,tabs:()=>[],debugger:()=>({pausedDetails:()=>null})}};
}
(async()=>{
  let failed=false;
  try {await load().call(response());} catch(e) {failed=e instanceof TypeError && e.message.includes("reading 'url'");}
  if (!failed) throw Error('original upstream reproduction missing');
  require(process.argv[2]);
  const result=await load().call(response());
  if (result.some(x=>x.isError) || result[0].title!=='Open tabs' || !result[0].content[0].includes('No open tabs.'))
    throw Error('empty-tab response must be a valid observation');
})();
'''
    subprocess.run(["node", "-e", script, str(fixture), str(shim)], check=True, capture_output=True, text=True)


@node
def test_a_call_acts_only_on_the_tab_it_names_and_closes_the_dialog_it_meets():
    shim = Path(__file__).resolve().parents[4] / "openprogram/programs/applications/browser/playwright_background_tabs.cjs"
    script = r'''
const {EventEmitter} = require('events'), assert = require('assert');
const Module = require('module');
require(process.argv[1]);
const hooks = globalThis.__openprogramBrowser;
function tab(context, url) {
  const page = Object.assign(new EventEmitter(), {url: () => url, isClosed: () => false, mainFrame: () => page});
  return {page, context, modalStates: () => [], isCurrentTab: () => context.currentTab()?.page === page, _dialogShown: () => {}};
}
(async () => {
  const context = {tabs: () => tabs, currentTab: () => context._currentTab};
  const tabs = [tab(context, 'https://a.test/'), tab(context, 'https://b.test/')];
  context._currentTab = tabs[0];
  let ran = [], act = () => {};
  const backend = {_context: context, _callTool: async (name) => { ran.push([name, context._currentTab.page.url()]); act(); return {content: []}; }};
  const step = async (about) => (await hooks.call(backend, 'click', {_meta: {openprogram: about}}));
  const listed = (await step({}))._meta.openprogram.tabs;
  assert.deepEqual(listed.map((row) => row.url), ['https://a.test/', 'https://b.test/']);
  ran = [];
  await step({tab: listed[1].key, url: 'https://b.test/'});
  assert.deepEqual(ran, [['click', 'https://b.test/']]);
  for (const about of [{tab: listed[1].key, url: 'https://elsewhere.test/'}, {tab: 'gone'}]) {
    const answer = await step(about);
    assert(answer.isError && answer._meta.openprogram.refused);
  }
  assert.equal(ran.length, 1);
  let dismissed = 0;
  const dialog = {type: () => 'confirm', message: () => 'Sure?', dismiss: async () => { dismissed += 1; }};
  act = () => hooks.dialog(tabs[1], dialog);
  const answer = await step({tab: listed[1].key});
  assert(dismissed === 1 && answer.content.at(-1).text.includes('Sure?'));
  hooks.dialog(tabs[1], dialog);  // between steps it is the user's to answer
  assert.equal(dismissed, 1);
})().catch((error) => { console.error(error); process.exit(1); });
'''
    done = subprocess.run(["node", "-e", script, str(shim)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@node
def test_a_page_whose_deferred_scripts_have_not_run_is_not_read_yet():
    # Such a script draws the whole page in most web apps: reading before it shows an empty page.
    quiet = Path(__file__).resolve().parents[4] / "openprogram/programs/applications/browser/page_quiet.js"
    script = r'''
const assert = require('assert');
globalThis.document = {readyState: 'interactive'};
globalThis.MutationObserver = class { observe() {} };
const timing = {domContentLoadedEventEnd: 0};
Object.defineProperty(globalThis, 'performance', {value: {now: () => 1000, timing}});
const asked = eval(require('fs').readFileSync(process.argv[1], 'utf8'));
assert.equal(asked().quiet, null);
timing.domContentLoadedEventEnd = 7;
assert.equal(asked().quiet, 0);
'''
    done = subprocess.run(["node", "-e", script, str(quiet)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
