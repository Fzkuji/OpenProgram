// Opening Settings, switching its tabs or going back to a chat must not
// rebuild the sidebar: the conversation list and favourites draw nothing from
// the route, the fixed links redraw only when their active link changes, and
// date labels reuse one Intl formatter instead of building one per row.
import assert from 'node:assert/strict';
import test from 'node:test';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { parseHTML } from 'linkedom';

import { installLoader } from '../../_support/load.mjs';
import { scratchDir } from '../../scratch-dir.mjs';

installLoader({
  replace: {
    '/lib/chat/transcript/message-attachments.ts': 'export const parseAttachments = (text) => ({ text, attachments: [] });',
    '/lib/runtime-bridge/session/session-load.ts': 'export const sendRuntimeCommand = () => true;',
  },
});

const web = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));
const at = (y, m, d, h = 12) => Math.floor(new Date(y, m - 1, d, h).getTime() / 1000);

const en = (english) => english;
const zh = (_english, chinese) => chinese;

/** Counts `new Intl.DateTimeFormat` while `run` runs. */
async function countFormatters(run) {
  const Original = Intl.DateTimeFormat;
  let made = 0;
  Intl.DateTimeFormat = function (...args) { made += 1; return new Original(...args); };
  try { await run(); } finally { Intl.DateTimeFormat = Original; }
  return made;
}

test('month labels are built with one formatter per locale and stay the same', async () => {
  const { bucketLabel } = await import('../../../components/sidebar/sessions/helpers.ts');
  const { listSections, listView } = await import('../../../components/sidebar/sessions/sections.ts');
  const { ConversationView } = await import('../../../lib/session-store/conversation-views.ts');
  const now = at(2026, 11, 29);
  const convs = Array.from({ length: 60 }, (_, i) => ({ id: `c${i}`, updated_at: at(2026, 1 + (i % 9), 3) }));
  const options = {
    groupBy: 'none', status: 'active', source: 'all', lastActivity: 'all', sort: 'recency', sortDirection: 'desc',
    onlyIn: null, projectOf: () => null, isRunning: () => false, today: now,
    labels: { pinned: 'Pinned', recents: 'Recents', today: 'Today', past7: 'Last 7 days', working: 'Working', completed: 'Completed' },
  };
  const view = new ConversationView(listView(options));
  view.sync(Object.fromEntries(convs.map((conv) => [conv.id, conv])));
  const sectionLabels = (text) => listSections(view.content, { ...options, text }).map((s) => s.label);
  let first;
  const made = await countFormatters(() => {
    first = sectionLabels(en);
    for (let i = 0; i < 5; i++) assert.deepEqual(sectionLabels(en), first);
    sectionLabels(zh);
  });
  assert.ok(made <= 2, `one formatter per locale, not one per row (${made} built)`);
  assert.deepEqual(first.slice(0, 3), ['September', 'August', 'July']);
  const fixed = { today: 'Today', past7: 'Last 7 days' };
  assert.equal(bucketLabel('m-2026-6', en, fixed), 'July');
  assert.equal(bucketLabel('m-2026-6', zh, fixed), new Intl.DateTimeFormat('zh-CN', { month: 'long' }).format(new Date(2026, 6, 1)));
  assert.equal(bucketLabel('y-2025', zh, fixed), '2025 年');
  assert.equal(bucketLabel('today', en, fixed), 'Today');
});

async function bundle(name, entry, stubs) {
  const dir = scratchDir(web, name);
  await build({
    absWorkingDir: web,
    stdin: { contents: entry, resolveDir: web },
    bundle: true, format: 'esm', platform: 'node', packages: 'external', jsx: 'automatic',
    outfile: join(dir, 'test.mjs'), tsconfig: join(web, 'tsconfig.json'), loader: { '.css': 'empty' },
    plugins: [{ name: 'fixtures', setup(b) {
      b.onResolve({ filter: /.*/ }, (a) => (a.path in stubs ? { path: a.path, namespace: 'fixture' } : null));
      b.onLoad({ filter: /.*/, namespace: 'fixture' }, (a) => ({ contents: stubs[a.path], resolveDir: web }));
    } }],
  });
  return import(pathToFileURL(join(dir, 'test.mjs')));
}

function installDom() {
  const { window } = parseHTML('<html><body></body></html>');
  window.location = { pathname: '/settings', search: '', hash: '', href: 'http://localhost/settings', origin: 'http://localhost' };
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  Object.assign(globalThis, {
    window, document: window.document, HTMLElement: window.HTMLElement, customElements: window.customElements, CustomEvent: window.CustomEvent,
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    requestAnimationFrame: (fn) => setTimeout(fn, 0), IS_REACT_ACT_ENVIRONMENT: true,
  });
}

test('the conversation list and favourites do not follow the route', async () => {
  const { SessionsList, FavoritesList } = await bundle('sidebar-nav-cost-list',
    "export {SessionsList} from './components/sidebar/sessions/sessions-list'; export {FavoritesList} from './components/sidebar/sessions/favorites-list';",
    {
      'next/navigation': 'export const usePathname=()=>{ throw new Error("subscribed to the route"); }; export const useRouter=()=>{ throw new Error("subscribed to the route through useRouter"); };',
      '@/lib/nav/use-app-router': 'export const useAppRouter=()=>({push(){},replace(){}});',
      '@/lib/net/ws/ws-request': 'export async function wsRequest(){ return {projects: []}; } export const wsFire=()=>{}; export const wsListen=()=>()=>{};',
    });
  installDom();
  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(createElement('div', null,
    createElement(SessionsList, { onNewChat: () => 'draft' }), createElement(FavoritesList))));
  await act(async () => root.unmount());
});

test('the fixed links redraw only when the active link changes', async () => {
  const renders = { count: 0 };
  globalThis.navRenders = renders;
  globalThis.navPath = '/s/a';
  const icon = 'globalThis.navRenders.count+=1; return null;';
  const { SidebarPrimaryNav, navSectionFor } = await bundle('sidebar-nav-cost-links',
    "export {SidebarPrimaryNav, navSectionFor} from './components/sidebar/sidebar-primary-nav';",
    {
      'next/navigation': 'export const usePathname=()=>globalThis.navPath;',
      'next/link': 'export default function Link({children}){ return children; }',
      '../animated-icons': `const I=()=>{${icon}}; export const BotIcon=I, CpuIcon=I, BlocksIcon=I, CalendarDaysIcon=I, HistoryIcon=I;`,
      '@/lib/agents/pending-inbox': 'export const usePendingInbox=()=>({items:[]});',
      '@/lib/net/ws/changes': 'export const useChanged=()=>{};',
      '@/lib/abilities/functions-actions': 'export const refreshFunctionsList=async()=>{};',
      '@/lib/abilities/page-prefetch': 'export const prefetchPage=()=>{}; export const prefetchPagesWhenIdle=()=>()=>{};',
    });
  installDom();
  assert.equal(navSectionFor('/settings'), '');
  assert.equal(navSectionFor('/mcp/servers'), 'ability');
  assert.equal(navSectionFor('/projects'), 'history');
  assert.equal(navSectionFor('/tasks'), 'tasks');

  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  // Each root.render stands in for a navigation: the wrapper reads the route again.
  const go = async (path) => { globalThis.navPath = path; await act(async () => root.render(createElement(SidebarPrimaryNav))); };
  await go('/s/a');
  const drawn = renders.count;
  assert.ok(drawn > 0);
  await go('/settings');
  await go('/settings/models');
  await go('/s/b');
  assert.equal(renders.count, drawn, 'Settings and another chat leave the links as they are');
  await go('/tasks');
  assert.ok(renders.count > drawn, 'entering Tasks marks its link');
  await act(async () => root.unmount());
});

const offline = {
  '@/lib/nav/use-app-router': 'export const useAppRouter=()=>({push(){},replace(){}});',
  '@/lib/net/ws/ws-request': 'export const wsRequest=(...args)=>globalThis.sidebarWs(...args), wsFire=()=>{}, wsListen=()=>()=>{};',
};

async function view(t) {
  const { act, createElement, Profiler } = await import('react');
  const { createRoot } = await import('react-dom/client');
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  t.after(async () => {
    await act(async () => root.unmount());
    host.remove();
    delete globalThis.sidebarWs;
  });
  let commits = 0;
  return {
    act, createElement, host, count: () => commits,
    mount: element => act(async () => root.render(createElement(Profiler, { id: 'sidebar', onRender: () => commits++ }, element))),
  };
}

test('pinned navigation ignores unrelated catalogues and does no project work on a conversation switch', async t => {
  installDom();
  const reads = [];
  globalThis.sidebarWs = async (action, payload) => {
    if (action === 'list_projects') reads.push(payload.session_id);
    return { projects: [], session_id: payload?.session_id };
  };
  const { FavoritesList, useFunctions, useSessionStore } = await bundle('sidebar-pinned-cost', [
    "export {FavoritesList} from './components/sidebar/sessions/favorites-list';",
    "export {useFunctions} from './lib/abilities/functions-store';",
    "export {useSessionStore} from './lib/session-store';",
  ].join('\n'), offline);
  const { act, createElement, count, mount, host } = await view(t);
  await mount(createElement(FavoritesList));
  const initial = count();
  await act(async () => useFunctions.getState().setFunctions([{ name: 'daily_report' }]));
  await act(async () => useFunctions.getState().setMeta({ favorites: [], folders: {} }));
  const catalogueCommits = count() - initial;
  await act(async () => useFunctions.getState().setMeta({ favorites: ['daily_report'], folders: {} }));
  assert.match(host.textContent, /Daily Report/);
  const pinned = count();
  for (const id of ['a', 'b', null, 'b']) {
    await act(async () => useSessionStore.getState().setCurrentConv(id));
  }
  assert.deepEqual({ catalogueCommits, switchCommits: count() - pinned, reads },
    { catalogueCommits: 0, switchCommits: 0, reads: [] }, 'idle pinned navigation ignores unrelated projects and programs');
  await act(async () => useFunctions.getState().setFunctions([]));
  assert.equal(host.textContent, '', 'removing the pinned function removes its row');
});

test('the narrow rail and a field that still fits do not redraw as capacity changes', async t => {
  installDom();
  const { useSearchField, useListColumns } = await bundle('sidebar-line-cost',
    "export {useSearchField,useListColumns} from './components/sidebar/use-wide-list';", {});
  const { act, createElement, count, mount, host } = await view(t);
  const box = document.createElement('div');
  box.id = 'convSection';
  document.body.append(box);
  let resize;
  globalThis.ResizeObserver = class {
    constructor(fn) { resize = width => fn([{ contentRect: { width } }]); }
    observe(node) { assert.equal(node, box); }
    disconnect() {}
  };
  t.after(() => { box.remove(); delete globalThis.ResizeObserver; });
  function Line() {
    const columns = useListColumns();
    const field = useSearchField(4);
    return columns && field ? 'field' : 'icon';
  }
  await mount(createElement(Line));
  const narrow = count();
  for (const width of [280, 315, 335]) await act(() => resize(width));
  assert.equal(count(), narrow, 'search is always an icon on a narrow rail');
  await act(() => resize(470));
  assert.equal(host.textContent, 'field');
  const wide = count();
  await act(() => resize(515));
  assert.equal(count(), wide, 'same number of columns and search still fits');
  await act(() => resize(420));
  assert.equal(host.textContent, 'icon');
});

test('clicking a conversation changes its visible selection once, even when previous opens arrive late', async t => {
  installDom();
  globalThis.sidebarWs = async () => ({ projects: [] });
  const { SessionsList, useSessionStore } = await bundle('sidebar-list-picks', [
    "export {SessionsList} from './components/sidebar/sessions/sessions-list';",
    "export {useSessionStore} from './lib/session-store';",
  ].join('\n'), {
    ...offline,
    'next/navigation': 'export const usePathname=()=>"/s/a"; export const useRouter=()=>({push(){},replace(){}});',
    '@/lib/nav/after-paint': 'export const afterNextPaint=() => () => {};',
  });
  const { act, createElement, count, mount, host } = await view(t);
  const now = Math.floor(Date.now() / 1000);
  useSessionStore.getState().setConversations(['a', 'b', 'c', 'd'].map(id => ({
    id, title: 'Chat ' + id, updated_at: now, created_at: now,
  })));
  useSessionStore.setState({ currentSessionId: 'a', lastSessionId: 'a' });
  await mount(createElement('div', { id: 'convList' }, createElement(SessionsList, { onNewChat: () => 'draft' })));
  const selected = () => host.querySelector('[data-conv-row][aria-current]')?.dataset.convRow;
  const click = id => act(() => host.querySelector('[data-conv-row="' + id + '"]').click());
  const arrive = id => act(() => useSessionStore.getState().setCurrentConv(id));
  assert.equal(selected(), 'a');
  await click('b');
  assert.equal(selected(), 'b', 'the pick paints before navigation');
  assert.equal(useSessionStore.getState().currentSessionId, 'a');
  await click('c');
  assert.equal(selected(), 'c');
  const picked = count();
  await arrive('b');
  assert.equal(selected(), 'c', 'the old open cannot take selection back');
  await arrive('c');
  assert.equal(selected(), 'c');
  assert.equal(count(), picked, 'an older open and the matching route both leave the displayed selection alone');
  await arrive('a');
  assert.equal(selected(), 'a', 'Back works after the pick is acknowledged');
  await click('b');
  await arrive('d');
  assert.equal(selected(), 'd', 'an independent navigation replaces the pick');
  await arrive('a');
  assert.equal(selected(), 'a');
});

test('the click selects details in the row commit, while hover still waits and touch does not point', async t => {
  installDom();
  window.matchMedia = q => ({ matches: q === '(hover: hover)', addEventListener() {}, removeEventListener() {} });
  globalThis.sidebarWs = async action => action === 'get_session_glance' ? new Promise(() => {}) : { items: [] };
  const { SessionDetail, useSessionStore } = await bundle('sidebar-detail-cost', [
    "export {SessionDetail} from './components/sidebar/sessions/session-detail';",
    "export {useSessionStore} from './lib/session-store';",
  ].join('\n'), offline);
  const { act, createElement, count, mount, host } = await view(t);
  const { useState } = await import('react');
  const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query');
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } });
  t.after(() => client.clear());
  useSessionStore.setState({ currentSessionId: 'a', conversations: { a: { id: 'a', title: 'First' }, b: { id: 'b', title: 'Next' } } });
  const detailClickRef = { current: null };
  function List() {
    const [picked, setPicked] = useState('a');
    return createElement('div', { id: 'convList', 'data-picked': picked, onClick: event => detailClickRef.current?.(event.nativeEvent) },
      ...['a', 'b'].map(id => createElement('div', { key: id, 'data-conv-row': id, onClick: () => setPicked(id) }, id)));
  }
  await mount(createElement(QueryClientProvider, { client }, createElement(List), createElement(SessionDetail, { detailClickRef })));
  const detail = () => host.querySelector('[data-session-detail]')?.dataset.sessionDetail;
  const row = id => host.querySelector('[data-conv-row="' + id + '"]');
  const over = (id, pointerType = 'mouse') => row(id).dispatchEvent(Object.assign(
    new window.Event('pointerover', { bubbles: true }), { pointerType }));
  const settlePoint = () => act(() => new Promise(resolve => setTimeout(resolve, 100)));
  assert.equal(detail(), 'a');
  // The browser may drain React's pending discrete update between a native
  // #convList listener and the delegated click at the React root.
  const { flushSync } = await import('react-dom');
  host.querySelector('#convList').addEventListener('click', () => flushSync(() => {}));
  const initial = count();
  await act(() => {
    over('b');
    const event = new window.Event('click', { bubbles: true });
    window.event = event;
    try { row('b').dispatchEvent(event); } finally { delete window.event; }
  });
  assert.equal(host.querySelector('#convList').dataset.picked, 'b');
  assert.equal(detail(), 'b', 'the picked row and the details change together');
  await settlePoint();
  await act(() => useSessionStore.getState().setCurrentConv('b'));
  assert.equal(count(), initial + 1, 'neither an old hover timer nor catching up to the click needs another commit');
  await act(() => over('a', 'touch'));
  await settlePoint();
  assert.equal(detail(), 'b');
  await act(() => over('a'));
  assert.equal(detail(), 'b', 'crossing rows does not immediately change the details');
  await settlePoint();
  assert.equal(detail(), 'a');
  await act(() => host.querySelector('#convList').dispatchEvent(new window.Event('pointerleave')));
  await act(() => new Promise(resolve => setTimeout(resolve, 270)));
  assert.equal(detail(), 'b', 'leaving restores the current conversation');
});

test('a pinned project application uses one click owner through lookup and selection, and fails closed on read errors', async t => {
  installDom();
  const { act, createElement, mount, host } = await view(t);
  const errors = [];
  const toast = e => errors.push(e.detail.message);
  window.addEventListener('op:toast', toast);
  t.after(() => window.removeEventListener('op:toast', toast));
  const { useApplicationLauncher, useSessionStore, useCenterTabs } = await bundle('sidebar-launch', [
    "export {useApplicationLauncher} from './components/applications/use-application-launcher';",
    "export {useSessionStore} from './lib/session-store';",
    "export {useCenterTabs} from './lib/tabs/center-tabs-store';",
  ].join('\n'), {
    ...offline,
    '@/lib/net/applications': 'export const applicationRequest=(...args)=>globalThis.sidebarRequest(...args);',
    '@/components/ui/dialog': 'const D=({children})=>children;export const Dialog=({open,children})=>open?children:null; export {D as DialogContent,D as DialogDescription,D as DialogFooter,D as DialogHeader,D as DialogTitle};',
    '@/components/ui/select': 'export const SimpleSelect=()=>null;',
  });
  const app = { id: 'editor', title: 'Editor', scope: 'project' };
  const projects = ['a', 'b'].map(id => ({ id, name: id, path: '/' + id }));
  const session = id => useSessionStore.getState().setCurrentConv(id);
  const reads = [], opened = [], tabs = [];
  const context = Promise.withResolvers();
  let reply = context.promise;
  useCenterTabs.setState({ openApplicationTab: (...args) => tabs.push(args) });
  globalThis.sidebarWs = async (action, { session_id }) => {
    if (action !== 'list_projects') return null;
    reads.push(session_id);
    if (session_id === 'unavailable') return null;
    if (session_id === 'empty') return { projects: [], session_id };
    if (session_id === 'failed') throw new Error('read failed');
    return { projects, current_project_id: session_id, session_id: session_id || null };
  };
  globalThis.sidebarRequest = async (url, method, payload) => {
    if (url.endsWith('/launch-context')) return reply;
    assert.equal(method, 'POST');
    opened.push(payload);
    return { instance_id: 'instance' };
  };
  t.after(() => { delete globalThis.sidebarRequest; });
  let launch;
  function Launcher() {
    const ui = useApplicationLauncher();
    launch = ui.launch;
    return ui.dialog;
  }
  session('a');
  await mount(createElement(Launcher));
  let pending;
  await act(() => { pending = Promise.all([launch(app), launch(app)]); });
  await act(() => session('b'));
  await act(async () => { context.resolve({ projects, bindings: ['b'] }); await pending; });
  assert.deepEqual(opened, [{ session_id: 'a', project_id: 'a' }]);
  assert.equal(tabs[0][3], 'a');
  assert.deepEqual(reads, ['a']);
  reply = { projects, bindings: ['b', 'a'] };
  await act(() => session('remote'));
  await act(() => launch(app));
  assert.equal(opened.length, 1, 'the unbound conversation asks for a project');
  await act(() => session('b'));
  await act(async () => host.querySelector('button:last-child').click());
  assert.deepEqual(opened[1], { session_id: 'remote', project_id: 'b' });
  assert.equal(tabs[1][3], 'remote');
  reply = { projects, bindings: ['b'] };
  await act(() => session('empty'));
  await act(() => launch(app));
  assert.deepEqual(opened.at(-1), { session_id: 'empty', project_id: 'b' }, 'a successful empty read preserves the sole local binding');
  const beforeDraft = opened.length;
  await act(() => {
    useSessionStore.getState().setCurrentDraft('draft');
    useSessionStore.getState().setPendingProject('draft', 'a');
  });
  await act(() => launch(app));
  assert.equal(opened.length, beforeDraft + 1);
  assert.equal(opened.at(-1).project_id, 'a', 'the selected draft folder wins over the saved binding');
  const beforeGlobal = reads.length;
  await act(() => session('without-project'));
  await act(() => launch({ ...app, id: 'clock', scope: 'global' }));
  assert.equal(reads.length, beforeGlobal, 'global applications need no project');
  assert.deepEqual(opened.at(-1), { session_id: 'without-project', project_id: '' });
  const beforeFailure = opened.length;
  for (const id of ['unavailable', 'failed']) {
    await act(() => session(id));
    await act(() => launch(app));
  }
  assert.equal(opened.length, beforeFailure, 'a failed project read cannot fall back to a previous folder');
  assert.equal(errors.length, 2);
  await act(() => session('a'));
  globalThis.sidebarRequest = async () => { throw new Error('denied'); };
  await act(() => launch(app));
  assert.equal(tabs.length, beforeFailure, 'a rejected launch cannot open a tab');
  assert.match(errors.at(-1), /denied/);
});

test('details of a kept list are asked for once the page is connected, not before', async t => {
  installDom();
  window.matchMedia = q => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  const asked = [];
  globalThis.sidebarWs = async (action, payload) => {
    if (action !== 'get_session_glance') return { items: [] };
    asked.push(payload.session_id);
    return { session_id: payload.session_id, prompt: 'Why?', reply: 'Because.', turns: 2 };
  };
  const { SessionDetail, useSessionStore } = await bundle('sidebar-detail-connect', [
    "export {SessionDetail} from './components/sidebar/sessions/session-detail';",
    "export {useSessionStore} from './lib/session-store';",
  ].join('\n'), offline);
  const { act, createElement, mount, host } = await view(t);
  const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query');
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } });
  t.after(() => client.clear());
  useSessionStore.setState({ wsStatus: 'connecting', currentSessionId: 'a', conversations: { a: { id: 'a', title: 'First' } } });
  await mount(createElement(QueryClientProvider, { client }, createElement(SessionDetail, { detailClickRef: { current: null } })));
  assert.deepEqual(asked, []);
  await act(async () => { useSessionStore.setState({ wsStatus: 'open' }); });
  // Until the answer shows, however busy the computer is.
  for (let turn = 0; turn < 500 && !/Because\./.test(host.textContent); turn += 1) {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); });
  }
  assert.deepEqual(asked, ['a']);
  assert.match(host.textContent, /Because\./);
});

test('a running chat this page holds says what it does from its own rows, and is asked about rarely', async t => {
  installDom();
  window.matchMedia = q => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  let asked = 0;
  globalThis.sidebarWs = async (action, payload) => {
    if (action !== 'get_session_glance') return { items: [] };
    asked += 1;
    return { session_id: payload.session_id, prompt: 'Why?', reply: '', turns: 1, now: [{ type: 'thinking', text: '' }] };
  };
  const { SessionDetail, useSessionStore } = await bundle('sidebar-detail-held', [
    "export {SessionDetail} from './components/sidebar/sessions/session-detail';",
    "export {useSessionStore} from './lib/session-store';",
  ].join('\n'), offline);
  const { act, createElement, mount, host } = await view(t);
  const { QueryClient, QueryClientProvider, environmentManager } = await import('@tanstack/react-query');
  environmentManager.setIsServer(() => false);
  t.after(() => environmentManager.setIsServer(() => true));
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } });
  t.after(() => client.clear());
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: Date.UTC(2026, 5, 20) });
  const tick = ms => act(async () => { t.mock.timers.tick(ms); });
  const reply = (command) => ({ messageOrder: { a: ['r'] }, rowsByView: { a: { r: { id: 'r', role: 'assistant', status: 'streaming',
    blocks: [{ type: 'tool', tool: 'bash', tool_call_id: 'c', state: 'running', input: JSON.stringify({ command }) }] } } } });
  useSessionStore.setState({ wsStatus: 'open', currentSessionId: 'a', conversations: { a: { id: 'a', title: 'First' } },
    runningTasks: { a: { session_id: 'a', started_at: Date.now() / 1000 } }, ...reply('make one') });
  await mount(createElement(QueryClientProvider, { client }, createElement(SessionDetail, { detailClickRef: { current: null } })));
  const doing = () => host.querySelector('[data-detail-doing]')?.textContent ?? '';
  assert.match(doing(), /make one/);
  await act(() => { useSessionStore.setState(reply('make two')); });
  assert.match(doing(), /make two/, 'at once, without asking the server');
  for (let second = 0; second < 9; second += 1) await tick(1_000);
  assert.equal(asked, 1);
  for (let second = 0; second < 3; second += 1) await tick(1_000);
  assert.equal(asked, 2);
});

test('conversation details redraw only when their displayed time changes', async t => {
  installDom();
  globalThis.sidebarWs = async () => ({ items: [] });
  const { SessionDetail, useSessionStore, clockTimersForTest, setLocale } = await bundle('sidebar-detail-clock', [
    "export {SessionDetail} from './components/sidebar/sessions/session-detail';",
    "export {useSessionStore} from './lib/session-store';",
    "export {setLocale} from './lib/i18n';",
    "export {clockTimersForTest} from './lib/clock/use-now';",
  ].join('\n'), offline);
  const { act, createElement, count, mount, host } = await view(t);
  const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query');
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } });
  t.after(() => client.clear());
  const start = Date.UTC(2026, 5, 20, 12, 0, 59);
  const day = 86_400_000;
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: start });
  const tick = ms => act(() => { t.mock.timers.tick(ms); });
  const select = (id, updated_at, task) => act(() => {
    useSessionStore.setState({ currentSessionId: id, conversations: { [id]: { id, title: id, updated_at } },
      runningTasks: task ? { [id]: task } : {} });
  });
  useSessionStore.setState({ wsStatus: 'connecting' });
  await select('old', (start - 38 * day) / 1000);
  await mount(createElement(QueryClientProvider, { client }, createElement(SessionDetail, { detailClickRef: { current: null } })));
  assert.match(host.textContent, /1 mo ago/);
  const initial = count();
  await tick(1000);
  assert.equal(count(), initial, 'a wall-clock minute cannot change a month label');
  await tick(day - 1000);
  assert.equal(count(), initial, 'another day with the same month label');

  await act(() => { setLocale('zh'); });
  assert.match(host.textContent, /1 个月前/);
  await act(() => { setLocale('en'); });
  assert.match(host.textContent, /1 mo ago/);

  await select('new', (Date.now() - 59_500) / 1000);
  assert.match(host.textContent, /just now/);
  await tick(500);
  assert.match(host.textContent, /1 min ago/);
  document.visibilityState = 'hidden';
  document.dispatchEvent(new window.Event('visibilitychange'));
  assert.equal(clockTimersForTest().armed, false);
  await tick(60_000);
  assert.match(host.textContent, /1 min ago/);
  document.visibilityState = 'visible';
  await act(() => { document.dispatchEvent(new window.Event('visibilitychange')); });
  assert.match(host.textContent, /2 min ago/);

  for (const [days, before, after] of [[30, '29 d ago', '1 mo ago'], [365, '12 mo ago', '1 y ago']]) {
    await select('boundary', Date.now() - days * day + 1);
    assert.ok(host.textContent.includes(before));
    await tick(1);
    assert.ok(host.textContent.includes(after));
  }
  await select('future', Date.now() + 1000);
  assert.match(host.textContent, /just now/);
  const future = count();
  await tick(1000);
  assert.equal(count(), future);
  await tick(60_000);
  assert.match(host.textContent, /1 min ago/);

  await select('working', undefined, { started_at: Date.now() / 1000 + 2 });
  assert.match(host.textContent, /0s/);
  await tick(2000);
  assert.match(host.textContent, /0s/);
  await tick(500);
  assert.match(host.textContent, /1s/);
  await tick(60_000);
  assert.match(host.textContent, /1m 1s/);
  await select('working', start, {});
  assert.equal(clockTimersForTest().slots, 0, 'no start time yet');
  for (const invalid of [undefined, -1, NaN, Infinity]) {
    await select('missing', invalid);
    assert.equal(clockTimersForTest().slots, 0);
    assert.doesNotMatch(host.textContent, /ago|NaN/);
  }
});
