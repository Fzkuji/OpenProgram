// Startup in Project mode: while list_projects is still in flight, SessionsList
// must not flash an ungrouped flat list of all sessions before the project tree arrives.
import assert from 'node:assert/strict';
import test from 'node:test';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { parseHTML } from 'linkedom';

import '../../_support/linkedom-react19.mjs';
import { scratchDir } from '../../scratch-dir.mjs';

const web = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));
const dir = scratchDir(web, 'sessions-project-startup');

const stubs = {
  'next/navigation': 'export const usePathname=()=>"/s/c0"; export const useRouter=()=>({push(){},replace(){}});',
  '@/lib/nav/use-app-router': 'export const useAppRouter=()=>({push(){},replace(){}});',
  '@/lib/net/ws/ws-request': [
    'let resolveProjects = null;',
    'export function wsRequest(action) {',
    '  if (action === "list_projects") {',
    '    return new Promise((resolve) => { resolveProjects = resolve; });',
    '  }',
    '  return Promise.resolve(null);',
    '}',
    'export function settleProjects(payload) {',
    '  const fn = resolveProjects;',
    '  resolveProjects = null;',
    '  fn?.(payload);',
    '}',
    'export const wsFire = () => {};',
    'export const wsListen = () => () => {};',
  ].join('\n'),
};

test('project mode waits for list_projects instead of flashing all sessions flat on startup', async (t) => {
  const outfile = join(dir, 'test.mjs');
  await build({
    absWorkingDir: web,
    stdin: {
      contents: [
        "export { SessionsList } from './components/sidebar/sessions/sessions-list';",
        "export { useSessionStore } from '@/lib/session-store';",
        "export { handleSessionUpdated } from '@/lib/net/ws/frames/session-list';",
        "export { settleProjects } from '@/lib/net/ws/ws-request';",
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
  const memory = new Map([
    ['recents_view', JSON.stringify({ groupBy: 'project', status: 'active', source: 'all' })],
  ]);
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

  const { SessionsList, useSessionStore, settleProjects, handleSessionUpdated } = await import(pathToFileURL(outfile).href);
  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');

  const now = Math.floor(Date.now() / 1000);
  useSessionStore.getState().setConversations([
    { id: 'c0', title: 'Alpha Zero', project_id: 'p1', harness: 'claude-code', created_at: now - 10, updated_at: now - 10 },
    { id: 'c1', title: 'Alpha One', project_id: 'p1', channel: 'telegram', harness: 'unknown-agent', created_at: now - 20, updated_at: now - 20 },
  ]);

  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  t.after(async () => {
    await act(async () => root.unmount());
    host.remove();
  });

  await act(async () => {
    root.render(createElement(SessionsList, { onNewChat: () => 'draft' }));
    await new Promise((r) => setImmediate(r));
  });

  assert.equal(host.querySelectorAll('[data-project-id]').length, 0, 'no project groups before list_projects settles');
  assert.equal(host.querySelectorAll('[data-conv-row]').length, 0, 'must not flash flat ungrouped session rows while list_projects is pending');

  await act(async () => {
    settleProjects({
      projects: [
        {
          id: 'p1',
          name: 'Alpha',
          path: '/a',
          is_default: false,
          session_count: 2,
          unarchived_session_count: 2,
        },
      ],
    });
    await new Promise((r) => setImmediate(r));
  });

  const group = host.querySelector('[data-project-id="p1"]');
  assert.ok(group, 'project group renders once list_projects arrives');
  assert.equal(group.querySelectorAll('[data-conv-row]').length, 2, 'both sessions render inside their project group');

  // The frame of a chat made elsewhere (a copy, an agent's, the board's), with the list of projects read before it.
  await act(async () => handleSessionUpdated({ id: 'c2', title: 'Alpha Two', project_id: 'p1', created_at: now, updated_at: now }));
  assert.ok(group.querySelector('[data-conv-row="c2"]'), 'it stands in the project its row names from the first frame');

  // An idle row needs just its real button. A second, empty trigger at
  // the pointer position only belongs to a menu that is actually open.
  const plain = group.querySelector('[data-conv-row="c0"]');
  const channel = group.querySelector('[data-conv-row="c1"]');
  for (const row of [plain, channel]) {
    assert.equal(row.querySelectorAll('[aria-haspopup="menu"]').length, 1);
    const button = row.querySelector('button[aria-haspopup="menu"]');
    assert.equal(button.getAttribute('aria-expanded'), 'false');
    assert.ok(button.querySelector('svg'));
    assert.ok(row.querySelector('[data-flip-point] [data-flip-glyph]'));
  }
  assert.equal(plain.querySelector('.title-fade').parentElement, plain, 'the title fills the row without a channel slot');
  assert.equal(plain.querySelector('.title-fade').textContent, 'Alpha Zero');
  const mark = plain.querySelector('[data-agent-logo="claude-code"]');
  assert.ok(mark.hasAttribute('data-flip-end'), 'the logo itself follows the right edge');
  assert.equal(mark.getAttribute('width'), '14');
  assert.ok(channel.querySelector('[data-flip-end] svg'), 'the fallback glyph also follows the right edge');
  assert.ok(channel.querySelector('[data-channel-logo="telegram"]'));
  assert.equal(channel.querySelector('.title-fade').textContent, 'Alpha One');
  assert.match(channel.querySelector('button[aria-haspopup="menu"]').getAttribute('aria-label'), /Telegram: Alpha One/);
});
