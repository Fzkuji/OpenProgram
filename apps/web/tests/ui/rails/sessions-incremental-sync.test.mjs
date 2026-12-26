// Telegram-style session store pagination, single-row upsert, and local cache cap.
import assert from 'node:assert/strict';
import test from 'node:test';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { parseHTML } from 'linkedom';

import { scratchDir } from '../../scratch-dir.mjs';

const web = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));
const dir = scratchDir(web, 'sessions-incremental');

async function loadBundle() {
  const outfile = join(dir, 'bundle.mjs');
  await build({
    absWorkingDir: web,
    stdin: {
      contents: [
        "export { useSessionStore } from '@/lib/session-store';",
        "export { useCenterTabs } from '@/lib/tabs/center-tabs-store';",
        "export { handleSessionsList, handleSessionUpdated, sessionListFrames } from '@/lib/net/ws/frames/session-list';",
        "export { recentConversations } from '@/lib/session-store/conversation-views';",
        "export { cacheSessionList, cachedSessionList, MAX_CACHED_SESSIONS } from '@/lib/mobile/session-list-cache';",
      ].join('\n'),
      resolveDir: web,
    },
    bundle: true,
    format: 'esm',
    platform: 'node',
    packages: 'external',
    outfile,
    tsconfig: join(web, 'tsconfig.json'),
  });
  return import(pathToFileURL(outfile).href);
}

test('Telegram-style pagination, incremental upsert, and cache cap', async () => {
  const { window } = parseHTML('<html><body></body></html>');
  const memory = new Map();
  const storage = {
    getItem: (k) => memory.get(k) ?? null,
    setItem: (k, v) => memory.set(k, String(v)),
    removeItem: (k) => memory.delete(k),
  };
  window.location = { origin: 'http://localhost:18200', pathname: '/chat', search: '', hash: '', href: 'http://localhost:18200/chat' };
  window.localStorage = storage;
  Object.assign(globalThis, {
    window,
    document: window.document,
    HTMLElement: window.HTMLElement,
    customElements: window.customElements,
    localStorage: storage,
    sessionStorage: storage,
  });

  const {
    useSessionStore,
    handleSessionsList,
    handleSessionUpdated,
    cacheSessionList,
    recentConversations,
    cachedSessionList,
    MAX_CACHED_SESSIONS,
  } = await loadBundle();

  // 1. Page 1 (unarchived, has_more=true)
  handleSessionsList(
    [
      { id: 's1', title: 'First', updated_at: 200, archived: false },
      { id: 's2', title: 'Second', updated_at: 100, archived: false },
    ],
    { append: false, has_more: true, next_cursor: 100, include_archived: false },
  );
  let state = useSessionStore.getState();
  assert.equal(state.archivedLoaded, false);
  assert.equal(state.hasMoreSessions, true);
  assert.equal(state.nextSessionsCursor, 100);

  // 2. Page 2 (append=true) merges without dropping page 1
  handleSessionsList(
    [{ id: 's3', title: 'Older', updated_at: 50, archived: false }],
    { append: true, has_more: false, next_cursor: null },
  );
  state = useSessionStore.getState();
  assert.deepEqual(Object.keys(state.conversations).sort(), ['s1', 's2', 's3']);
  assert.equal(state.hasMoreSessions, false);

  // 3. Page 1 again, with what changed since the last one, preserves Page 2
  handleSessionsList(
    [
      { id: 's1', title: 'First', updated_at: 200, archived: false },
      { id: 's2', title: 'Second', updated_at: 100, archived: false },
    ],
    { append: false, has_more: true, next_cursor: 100, include_archived: false, changed: [], removed: [] },
  );
  assert.deepEqual(Object.keys(useSessionStore.getState().conversations).sort(), ['s1', 's2', 's3']);

  // 4. Single-row session_updated inserts an unknown session and replaces the row of a held one
  handleSessionUpdated({ id: 's2', updated_at: 300, title: 'Second Renamed' });
  state = useSessionStore.getState();
  assert.equal(state.conversations.s2.updated_at, 300);
  assert.equal(state.conversations.s2.title, 'Second Renamed');

  handleSessionUpdated({ id: 's4', title: 'Brand New', created_at: 400, updated_at: 400, project: 'Home' });
  state = useSessionStore.getState();
  assert.equal(state.conversations.s4.title, 'Brand New');

  // 5. An archived conversation is held, a deleted one is not
  for (const id of ['s1', 's2']) handleSessionUpdated({ id, title: id, archived: true, unread: true });
  state = useSessionStore.getState();
  assert.equal(state.conversations.s1.archived, true);
  assert.equal(state.conversations.s2.archived, true);
  assert.equal(state.conversations.s1.unread, true);
  assert.equal(state.conversations.s2.unread, true);

  useSessionStore.getState().removeConversation('s1');
  assert.equal(useSessionStore.getState().conversations.s1, undefined);

  // 6. Desktop/Web cache takes the newest active conversations (recentConversations), strips volatile/heavy
  // fields, and caps at MAX_CACHED_SESSIONS
  const big = Array.from({ length: MAX_CACHED_SESSIONS + 50 }, (_, i) => ({
    id: `c-${i}`,
    title: `Title ${i}`,
    updated_at: i,
    archived: i === MAX_CACHED_SESSIONS + 49,
    status: 'running',
    messages: [{ text: 'huge' }],
    graph: { x: 1 },
  }));
  const table = Object.fromEntries(big.map((row) => [row.id, row]));
  cacheSessionList(() => recentConversations(table));
  await new Promise((r) => setTimeout(r, 1600));
  const cached = cachedSessionList();
  assert.ok(Array.isArray(cached));
  assert.equal(cached.length, MAX_CACHED_SESSIONS);
  assert.ok(cached.every((r) => !r.archived));
  assert.equal(cached[0].id, `c-${MAX_CACHED_SESSIONS + 48}`);
  assert.equal(cached[0].status, undefined);
  assert.equal('messages' in cached[0], false);
  assert.equal('graph' in cached[0], false);
});

test('the counts are the ones the server sent, whatever rows are held', async () => {
  const { useSessionStore, handleSessionsList, handleSessionUpdated, sessionListFrames } = await loadBundle();
  useSessionStore.getState().setConversations([]);
  useSessionStore.setState({ counts: null });
  const counts = () => useSessionStore.getState().counts;
  assert.equal(counts(), null, 'nothing is counted before the server has said it');
  const page = { append: false, has_more: true, next_cursor: 100, include_archived: false };
  handleSessionsList([{ id: 't1', title: 'One', created_at: 150, updated_at: 200 }],
    { ...page, counts: { active: 250, archived: 5, projects: { p1: 3 } } });
  const first = counts();
  // A new one, one of an older page, an archived one that was not held, a deletion: none is counted here.
  handleSessionUpdated({ id: 'new', title: 'New', created_at: 300, updated_at: 300 });
  handleSessionUpdated({ id: 'old', title: 'Old', created_at: 40, updated_at: 320, archived: true });
  handleSessionUpdated({ id: 't1', title: 'One', created_at: 150, updated_at: 200, archived: true });
  useSessionStore.getState().removeConversation('new');
  assert.equal(counts(), first);
  handleSessionsList([], { ...page, append: true, counts: { active: 250, archived: 5, projects: { p1: 3 } } });
  assert.equal(counts(), first, 'the same counts again are no change');
  sessionListFrames.session_counts({ data: { active: 249, archived: 6, projects: { p1: 2 } } });
  assert.deepEqual(counts(), { active: 249, archived: 6, projects: { p1: 2 } });
});

test('a row takes the place of the one held, but for what only the page knows', async () => {
  const { useSessionStore, handleSessionUpdated } = await loadBundle();
  const held = () => useSessionStore.getState().conversations.c;
  handleSessionUpdated({ id: 'c', title: 'First', preview: 'hello', channel: 'telegram', project_id: 'p1', updated_at: 1 });
  useSessionStore.getState().upsertConversation({ ...held(), workspace_alignment: { status: 'mismatch' } });
  handleSessionUpdated({ id: 'c', title: 'Second', updated_at: 2 });
  assert.deepEqual([held().title, held().preview, held().channel, held().project_id], ['Second', null, undefined, undefined]);
  assert.deepEqual(held().workspace_alignment, { status: 'mismatch' });
});

test('after an absence the list holds what the server has, and a private chat keeps its tab', async () => {
  const { useSessionStore, useCenterTabs, handleSessionsList, sessionListFrames } = await loadBundle();
  const sent = [];
  const connection = { socket: {}, current: () => true, send: (request) => sent.push(request) };
  const receive = (frame) => sessionListFrames.sessions_list({ type: 'sessions_list', include_archived: false, has_more: true, next_cursor: 300, ...frame }, connection);
  const ask = () => { receive({ broadcast: true, data: [{ id: 'ignored', title: 'Ignored' }] }); return sent.at(-1); };
  const held = () => Object.keys(useSessionStore.getState().conversations).sort();
  const row = (id, updated_at, more) => ({ id, title: id, created_at: updated_at, updated_at, ...more });
  const secret = row('secret', 5, { private: true });

  // The rows of the last start stand until the first answer, which has no list before it to go by.
  handleSessionsList([row('new', 300), row('gone', 20)], { from_cache: true });
  useSessionStore.getState().upsertConversation(secret);
  useCenterTabs.getState().openSessionTab('secret', 'Private');
  useCenterTabs.getState().openSessionTab('deleted', 'Deleted', { newTab: true });
  assert.equal(ask().since, '');
  assert.deepEqual(held(), ['gone', 'new', 'secret'], 'a broadcast is a reason to ask, not a list');
  receive({ data: [row('new', 300)], stamp: '7:1' });
  assert.deepEqual(held(), ['new', 'secret']);

  sessionListFrames.sessions_list({ append: true, include_archived: false, data: [
    row('old', 25), row('put-away', 24), row('deleted', 23), row('@far/chat', 22, { machine_id: 'far' })] }, connection);
  assert.equal(ask().since, '7:1');
  receive({ data: [row('new', 300)], stamp: '7:2', changed: [row('put-away', 24, { archived: true })], removed: ['deleted'] });
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(held(), ['new', 'old', 'put-away', 'secret'], 'the rows of a linked computer are read again');
  assert.equal(useSessionStore.getState().conversations['put-away'].archived, true);
  assert.deepEqual(useCenterTabs.getState().tabs.map((tab) => tab.sessionId), ['secret']);
  assert.equal(ask().since, '7:2');
});
