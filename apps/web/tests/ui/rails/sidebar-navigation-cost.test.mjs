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
    labels: { pinned: 'Pinned', recents: 'Recents', today: 'Today', past7: 'Past 7 days', working: 'Working', completed: 'Completed' },
  };
  const view = new ConversationView(listView(options));
  view.sync(Object.fromEntries(convs.map((conv) => [conv.id, conv])));
  const sectionLabels = (locale) => listSections(view.content, { ...options, locale }).map((s) => s.label);
  let first;
  const made = await countFormatters(() => {
    first = sectionLabels('en');
    for (let i = 0; i < 5; i++) assert.deepEqual(sectionLabels('en'), first);
    sectionLabels('zh');
  });
  assert.ok(made <= 2, `one formatter per locale, not one per row (${made} built)`);
  assert.deepEqual(first.slice(0, 3), ['September', 'August', 'July']);
  const fixed = { today: 'Today', past7: 'Past 7 days' };
  assert.equal(bucketLabel('m-2026-6', 'en', fixed), 'July');
  assert.equal(bucketLabel('m-2026-6', 'zh', fixed), new Intl.DateTimeFormat('zh-CN', { month: 'long' }).format(new Date(2026, 6, 1)));
  assert.equal(bucketLabel('y-2025', 'zh', fixed), '2025 年');
  assert.equal(bucketLabel('today', 'en', fixed), 'Today');
});

test('Activity day labels reuse one formatter across renders', async () => {
  const { activitySections, activityView } = await import('../../../components/sidebar/sessions/activity.ts');
  const { ConversationView } = await import('../../../lib/session-store/conversation-views.ts');
  const now = Math.floor(new Date().setHours(15, 0, 0, 0) / 1000);
  const convs = [1, 2, 3, 4, 5].map((d) => ({ id: `u${d}`, unread: true, updated_at: now - d * 86400 }));
  const view = new ConversationView(activityView(() => false));
  view.sync(Object.fromEntries(convs.map((conv) => [conv.id, conv])));
  const opts = { today: now, locale: 'en', labels: { today: 'Today', yesterday: 'Yesterday' } };
  let labels;
  const made = await countFormatters(() => {
    for (let i = 0; i < 5; i++) labels = activitySections(view.content, opts).map((s) => s.label);
  });
  assert.ok(made <= 1, `${made} formatters built`);
  assert.equal(labels[0], 'Yesterday');
  assert.equal(labels[1], new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric' }).format(new Date(now * 1000).setHours(-36)));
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
    window, document: window.document, HTMLElement: window.HTMLElement, customElements: window.customElements,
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
