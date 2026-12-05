// Sidebar declutter contracts: project preview truncation with exemptions,
// default-collapsed older date buckets with persistence, source filter, and on-demand quick filter.
import assert from 'node:assert/strict';
import test from 'node:test';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { parseHTML } from 'linkedom';

import '../../_support/linkedom-react19.mjs';
import { scratchDir } from '../../scratch-dir.mjs';

const web = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));
const dir = scratchDir(web, 'sessions-declutter');
const stubs = {
  'next/navigation': 'export const usePathname=()=>"/s/c0"; export const useRouter=()=>({push(){},replace(){}});',
  '@/lib/nav/use-app-router': 'export const useAppRouter=()=>({push(){},replace(){}});',
  '@/lib/net/ws/ws-request': 'export async function wsRequest(){ return {projects: [{id:"p1",name:"Alpha",path:"/a",is_default:false,session_count:12,unarchived_session_count:12,session_ids:["c0","c1","c2","c3","c4","c5","c6","c7","c8","c9","c10","c11"]}]}; } export const wsFire=()=>{}; export const wsListen=()=>()=>{};',
};

async function setup() {
  const outfile = join(dir, 'test.mjs');
  await build({
    absWorkingDir: web,
    stdin: {
      contents: [
        "export { SessionsList } from './components/sidebar/sessions/sessions-list';",
        "export { ConvMenu } from './components/sidebar/sessions/conv-menu';",
        "export { useSessionStore } from '@/lib/session-store';",
        "export { setRecentsView, getRecentsView } from '@/lib/prefs/recents-view';",
      ].join('\n'),
      resolveDir: web,
    },
    bundle: true,
    format: 'esm',
    platform: 'node',
    packages: 'external',
    jsx: 'automatic',
    outfile,
    tsconfig: join(web, 'tsconfig.json'),
    loader: { '.css': 'empty' },
    plugins: [{
      name: 'fixtures',
      setup(b) {
        b.onResolve({ filter: /.*/ }, (a) => (a.path in stubs ? { path: a.path, namespace: 'fixture' } : null));
        b.onLoad({ filter: /.*/, namespace: 'fixture' }, (a) => ({ contents: stubs[a.path], resolveDir: web }));
      },
    }],
  });
  const { window } = parseHTML('<html><body></body></html>');
  const memory = new Map();
  const storage = {
    getItem: (k) => memory.get(k) ?? null,
    setItem: (k, v) => memory.set(k, String(v)),
    removeItem: (k) => memory.delete(k),
  };
  window.location = { pathname: '/s/c0', search: '', hash: '', href: 'http://localhost/s/c0', origin: 'http://localhost' };
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  window.localStorage = storage;
  Object.assign(globalThis, {
    window,
    document: window.document,
    Event: window.Event,
    CustomEvent: window.CustomEvent,
    HTMLElement: window.HTMLElement,
    customElements: window.customElements,
    localStorage: storage,
    sessionStorage: storage,
    requestAnimationFrame: (fn) => setTimeout(fn, 0),
    IS_REACT_ACT_ENVIRONMENT: true,
  });
  return import(pathToFileURL(outfile).href);
}

test('project mode truncates to 8 rows while exempting active/pinned/unread, supports nudge, and expands on click', async () => {
  const { SessionsList, useSessionStore, setRecentsView } = await setup();
  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');

  const now = Math.floor(Date.now() / 1000);
  // c0..c11 in Alpha: c10 is unread, c11 is active (currentSessionId = c11) -> both exempt past index 8!
  const convs = Array.from({ length: 12 }, (_, i) => ({
    id: `c${i}`,
    title: `Task ${i}`,
    created_at: now - i * 10,
    updated_at: now - i * 10,
    unread: i === 10,
    pinned: false,
  }));
  useSessionStore.getState().setConversations(convs, { totalActive: 300, archivedCount: 5 });
  useSessionStore.setState({ currentSessionId: 'c11' });
  setRecentsView({ groupBy: 'project', status: 'active', source: 'all' });

  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionsList, { onNewChat: () => 'draft' })));
    await act(async () => { await new Promise((r) => setImmediate(r)); });

    const renderedIds = () => [...host.querySelectorAll('[data-conv-row]')].map((el) => el.getAttribute('data-conv-row'));
    const ids = renderedIds();
    // 8 preview rows (c0..c7) + 2 exempted rows (c10 unread, c11 currentId) = 10 rows
    assert.equal(ids.length, 10);
    assert.ok(ids.includes('c10'), 'unread session exempt from truncation');
    assert.ok(ids.includes('c11'), 'current session exempt from truncation');

    // Bottom "View all history" button removed
    assert.ok(!host.textContent.includes('View all history'), 'View all history footer removed');

    // High-count cleanup nudge appears and dismisses cleanly
    const nudge = host.querySelector('[data-archive-nudge="true"]');
    assert.ok(nudge, 'cleanup nudge rendered when totalActive >= 250');
    const dismissBtn = nudge.querySelector('button[aria-label="Dismiss"]');
    assert.ok(dismissBtn);
    await act(async () => { dismissBtn.click(); });
    assert.equal(host.querySelector('[data-archive-nudge="true"]'), null, 'cleanup nudge hides when dismissed');

    const moreBtn = host.querySelector('[data-project-more="p1"] button');
    assert.ok(moreBtn, 'Show more button rendered');
    assert.match(moreBtn.textContent, /2/);

    await act(async () => { moreBtn.click(); });
    assert.equal(renderedIds().length, 12, 'all 12 rows rendered after Show more');

    // Quick filter bypasses truncation
    const filterBtn = host.querySelector('button[aria-label="Filter chats"]');
    assert.ok(filterBtn);
    const filterSvg = filterBtn.querySelector('svg');
    assert.equal(filterSvg?.getAttribute('width'), '20');
    assert.equal(filterSvg?.getAttribute('height'), '20');
    await act(async () => { filterBtn.click(); });
    const input = host.querySelector('input[aria-label="Filter chats"]');
    assert.ok(input);
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});

test('date mode defaults older (>7d) buckets to collapsed and persists explicit opens', async () => {
  const { SessionsList, useSessionStore, setRecentsView, getRecentsView } = await setup();
  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');

  const now = Math.floor(Date.now() / 1000);
  const oldTs = now - 90 * 86400; // >7 days ago -> m- or y- bucket
  useSessionStore.getState().setConversations([
    { id: 'new1', title: 'Today chat', created_at: now - 60, updated_at: now - 60 },
    { id: 'old1', title: 'Old chat', created_at: oldTs, updated_at: oldTs },
  ]);
  useSessionStore.setState({ currentSessionId: 'new1' });
  setRecentsView({ groupBy: 'none', status: 'active', source: 'all', openedOldBuckets: [], collapsedGroups: [] });

  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionsList, { onNewChat: () => 'draft' })));
    await act(async () => { await new Promise((r) => setImmediate(r)); });

    const renderedIds = () => [...host.querySelectorAll('[data-conv-row]')].map((el) => el.getAttribute('data-conv-row'));
    assert.deepEqual(renderedIds(), ['new1'], 'old bucket starts collapsed');

    const oldSection = host.querySelector('[data-section-key^="b-"], [data-section-key^="c-"]');
    assert.ok(oldSection, 'older section header rendered');
    const oldKey = oldSection.getAttribute('data-section-key');
    const toggle = oldSection.querySelector('[role="button"]');
    await act(async () => { toggle.click(); });

    assert.deepEqual(renderedIds(), ['new1', 'old1'], 'old bucket expands on click');
    assert.ok(getRecentsView().openedOldBuckets.includes(oldKey), 'opened old bucket persisted');
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});

test('date mode auto-opens active session old bucket during render without writing localStorage', async () => {
  const { SessionsList, useSessionStore, setRecentsView } = await setup();
  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');

  const now = Math.floor(Date.now() / 1000);
  const oldTs = now - 90 * 86400;
  useSessionStore.getState().setConversations([
    { id: 'new1', title: 'Today chat', created_at: now - 60, updated_at: now - 60 },
    { id: 'old1', title: 'Old active chat', created_at: oldTs, updated_at: oldTs },
  ]);
  useSessionStore.setState({ currentSessionId: 'old1' });
  setRecentsView({ groupBy: 'none', status: 'active', source: 'all', openedOldBuckets: [], collapsedGroups: [] });

  let storageWrites = 0;
  const origSetItem = window.localStorage.setItem;
  window.localStorage.setItem = (k, v) => {
    storageWrites += 1;
    return origSetItem(k, v);
  };

  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionsList, { onNewChat: () => 'draft' })));
    await act(async () => { await new Promise((r) => setImmediate(r)); });

    const renderedIds = () => [...host.querySelectorAll('[data-conv-row]')].map((el) => el.getAttribute('data-conv-row'));
    assert.deepEqual(renderedIds(), ['new1', 'old1'], 'active chat in older bucket opens immediately on render');
    assert.equal(storageWrites, 0, 'opening active older bucket on mount must not write recents_view to localStorage');
  } finally {
    window.localStorage.setItem = origSetItem;
    await act(async () => root.unmount());
    host.remove();
  }
});

test('date mode keeps newest older bucket open with no recent chats across pinned or settings views', async () => {
  const { SessionsList, useSessionStore, setRecentsView } = await setup();
  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');

  const now = Math.floor(Date.now() / 1000);
  const oldTs = now - 30 * 86400;
  useSessionStore.getState().setConversations([
    { id: 'pin1', title: 'Pinned chat', created_at: oldTs, updated_at: oldTs, pinned: true },
    { id: 'old1', title: 'Old chat 1', created_at: oldTs, updated_at: oldTs },
    { id: 'old2', title: 'Old chat 2', created_at: oldTs - 60, updated_at: oldTs - 60 },
  ]);
  useSessionStore.setState({ currentSessionId: 'old1', lastSessionId: 'old1' });
  setRecentsView({ groupBy: 'none', status: 'active', source: 'all', openedOldBuckets: [], collapsedGroups: [] });

  let storageWrites = 0;
  const origSetItem = window.localStorage.setItem;
  window.localStorage.setItem = (k, v) => {
    storageWrites += 1;
    return origSetItem(k, v);
  };

  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionsList, { onNewChat: () => 'draft' })));
    await act(async () => { await new Promise((r) => setImmediate(r)); });

    const renderedIds = () => [...host.querySelectorAll('[data-conv-row]')].map((el) => el.getAttribute('data-conv-row'));
    assert.deepEqual(renderedIds(), ['pin1', 'old1', 'old2']);
    assert.equal(storageWrites, 0);

    // Switching to pinned chat or leaving chat route (/settings -> currentSessionId = null) keeps newest older bucket open
    await act(async () => { useSessionStore.setState({ currentSessionId: 'pin1' }); });
    assert.deepEqual(renderedIds(), ['pin1', 'old1', 'old2'], 'stays open when switching to pinned chat');

    await act(async () => { useSessionStore.setState({ currentSessionId: null }); });
    assert.deepEqual(renderedIds(), ['pin1', 'old1', 'old2'], 'stays open when leaving chat route');
  } finally {
    window.localStorage.setItem = origSetItem;
    await act(async () => root.unmount());
    host.remove();
  }
});
