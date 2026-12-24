// Telegram-style session store pagination, single-row upsert, batch updates, and local cache cap.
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
        "export { handleSessionsList, handleSessionUpdated, handleSessionsBatchUpdated, handleSessionsBatchDeleted } from '@/lib/net/ws/frames/session-list';",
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

test('Telegram-style pagination, incremental upsert, batch ops, and cache cap', async () => {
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
    handleSessionsBatchUpdated,
    handleSessionsBatchDeleted,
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
    { append: false, has_more: true, next_cursor: 100, archived_count: 12, include_archived: false },
  );
  let state = useSessionStore.getState();
  assert.equal(state.archivedCount, 12);
  assert.equal(state.archivedLoaded, false);
  assert.equal(state.hasMoreSessions, true);
  assert.equal(state.nextSessionsCursor, 100);
  const v1 = state.membershipVersion;

  // 2. Page 2 (append=true) merges without dropping page 1 and bumps membershipVersion
  handleSessionsList(
    [{ id: 's3', title: 'Older', updated_at: 50, archived: false }],
    { append: true, has_more: false, next_cursor: null, archived_count: 12 },
  );
  state = useSessionStore.getState();
  assert.deepEqual(Object.keys(state.conversations).sort(), ['s1', 's2', 's3']);
  assert.equal(state.hasMoreSessions, false);
  assert.ok(state.membershipVersion > v1);

  // 3. Re-receiving Page 1 (with has_more=true, next_cursor=100) preserves Page 2 (ts <= 100)
  handleSessionsList(
    [
      { id: 's1', title: 'First', updated_at: 200, archived: false },
      { id: 's2', title: 'Second', updated_at: 100, archived: false },
    ],
    { append: false, has_more: true, next_cursor: 100, archived_count: 12, include_archived: false },
  );
  assert.deepEqual(Object.keys(useSessionStore.getState().conversations).sort(), ['s1', 's2', 's3']);

  // 4. Single-row session_updated inserts unknown session AND bumps existing updated_at without changing membershipVersion
  const vBeforeUpdate = useSessionStore.getState().membershipVersion;
  handleSessionUpdated({ id: 's2', updated_at: 300, title: 'Second Renamed' });
  state = useSessionStore.getState();
  assert.equal(state.conversations.s2.updated_at, 300);
  assert.equal(state.conversations.s2.title, 'Second Renamed');
  assert.equal(state.membershipVersion, vBeforeUpdate, 'updating fields does not bump membershipVersion');

  handleSessionUpdated({ id: 's4', title: 'Brand New', created_at: 400, updated_at: 400, project: 'Home' });
  state = useSessionStore.getState();
  assert.equal(state.conversations.s4.title, 'Brand New');
  assert.ok(state.membershipVersion > vBeforeUpdate, 'inserting new session bumps membershipVersion');

  // 5. Batch update & batch delete adjust archivedCount and drop deleted entries
  handleSessionsBatchUpdated({ ids: ['s1', 's2'], patch: { archived: true, unread: true } });
  state = useSessionStore.getState();
  assert.equal(state.conversations.s1.archived, true);
  assert.equal(state.conversations.s2.archived, true);
  assert.equal(state.conversations.s1.unread, true);
  assert.equal(state.conversations.s2.unread, true);
  assert.equal(state.archivedCount, 14);

  handleSessionsBatchDeleted({ session_ids: ['s1'] });
  assert.equal(useSessionStore.getState().conversations.s1, undefined);
  assert.equal(useSessionStore.getState().archivedCount, 13);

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

test('the totals follow single changes while older pages are not loaded', async () => {
  const { useSessionStore, handleSessionsList, handleSessionUpdated, handleSessionsBatchUpdated, handleSessionsBatchDeleted } = await loadBundle();
  useSessionStore.getState().clearConversations();
  const totals = () => [useSessionStore.getState().totalActive, useSessionStore.getState().archivedCount];
  handleSessionsList(
    [{ id: 't1', title: 'One', created_at: 150, updated_at: 200 }, { id: 't2', title: 'Two', created_at: 120, updated_at: 180 }],
    { append: false, has_more: true, next_cursor: 100, archived_count: 5, total_active: 250, include_archived: false },
  );
  assert.deepEqual(totals(), [250, 5]);
  handleSessionUpdated({ id: 'new', title: 'New', created_at: 300, updated_at: 300 });
  assert.deepEqual(totals(), [251, 5], 'a new conversation counts');
  handleSessionUpdated({ id: 'new', title: 'Renamed', updated_at: 310 });
  handleSessionUpdated({ id: 'old', title: 'Old', created_at: 40, updated_at: 320 });
  assert.deepEqual(totals(), [251, 5], 'one of an older page is in the total already');
  handleSessionUpdated({ id: 't1', archived: true });
  handleSessionsBatchUpdated({ ids: ['t1', 't2'], patch: { archived: true } });
  assert.deepEqual(totals(), [249, 7]);
  handleSessionsBatchDeleted({ session_ids: ['t1', 'new', 'unknown'] });
  assert.deepEqual(totals(), [248, 6]);
});
