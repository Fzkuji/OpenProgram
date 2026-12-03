// Past about a hundred rows the sidebar's conversation list renders only the
// rows near its scroller's view; every other row is a holder of the same
// height in the same place, so the list looks and scrolls as before. The open
// chat always renders, and a scroll moves the window.
import assert from 'node:assert/strict';
import test from 'node:test';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { parseHTML } from 'linkedom';

import '../../_support/linkedom-react19.mjs';
import { scratchDir } from '../../scratch-dir.mjs';

const web = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));
const dir = scratchDir(web, 'sessions-window');
const stubs = {
  'next/navigation': 'export const usePathname=()=>"/s/a"; export const useRouter=()=>({push(){},replace(){}});',
  '@/lib/nav/use-app-router': 'export const useAppRouter=()=>({push(){},replace(){}});',
  '@/lib/net/ws/ws-request': 'export async function wsRequest(){ return {projects: []}; } export const wsFire=()=>{}; export const wsListen=()=>()=>{};',
};

const ROW = 31; // a 30px row and the 1px between rows
const VIEW = 600;

test('600 conversations render a bounded window of rows, the rest as holders', async () => {
  await build({
    absWorkingDir: web,
    stdin: {
      contents: "export {SessionsList} from './components/sidebar/sessions/sessions-list'; export {useSessionStore} from '@/lib/session-store'; export {INITIAL_ROWS, OVERSCAN_PX} from './components/sidebar/sessions/use-row-window';",
      resolveDir: web,
    },
    bundle: true, format: 'esm', platform: 'node', packages: 'external', jsx: 'automatic',
    outfile: join(dir, 'test.mjs'), tsconfig: join(web, 'tsconfig.json'), loader: { '.css': 'empty' },
    plugins: [{ name: 'fixtures', setup(b) {
      b.onResolve({ filter: /.*/ }, (a) => (a.path in stubs ? { path: a.path, namespace: 'fixture' } : null));
      b.onLoad({ filter: /.*/, namespace: 'fixture' }, (a) => ({ contents: stubs[a.path], resolveDir: web }));
    } }],
  });
  const { window } = parseHTML('<html><body></body></html>');
  const memory = new Map();
  const storage = { getItem: (k) => memory.get(k) ?? null, setItem: (k, v) => memory.set(k, String(v)), removeItem: (k) => memory.delete(k) };
  window.location = { pathname: '/s/c0', search: '', hash: '', href: 'http://localhost/s/c0', origin: 'http://localhost' };
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  window.localStorage = storage;
  Object.assign(globalThis, {
    window, document: window.document, HTMLElement: window.HTMLElement, customElements: window.customElements,
    localStorage: storage, sessionStorage: storage, requestAnimationFrame: (fn) => setTimeout(fn, 0), IS_REACT_ACT_ENVIRONMENT: true,
  });
  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');
  const { SessionsList, useSessionStore, INITIAL_ROWS, OVERSCAN_PX } = await import(pathToFileURL(join(dir, 'test.mjs')));

  // One flat run, newest first: sorted by title so no date headers interleave.
  memory.set('recents_view', JSON.stringify({ sort: 'title', sortDirection: 'asc', groupBy: 'none' }));
  // Six hours before today's midnight: the 600 seconds the chats span stay on one day at any hour the test
  // runs, where the clock's own time put the run just after midnight across two days in two groups.
  const midnight = new Date();
  midnight.setHours(0, 0, 0, 0);
  const now = Math.floor(midnight.getTime() / 1000) - 6 * 3600;
  const pad = (i) => String(i).padStart(3, '0');
  const many = Array.from({ length: 600 }, (_, i) => ({ id: `c${pad(i)}`, title: `Chat ${pad(i)}`, created_at: now - i, updated_at: now - i }));
  useSessionStore.getState().setConversations(many);
  useSessionStore.setState({ currentSessionId: 'c550' });

  const scroller = document.createElement('div');
  scroller.className = 'overflow-y-auto';
  document.body.append(scroller);
  const root = createRoot(scroller);
  const rows = () => [...scroller.querySelectorAll('[data-conv-row]')];
  const drawn = () => rows().filter((row) => !row.hasAttribute('data-conv-holder')).map((row) => row.getAttribute('data-conv-row'));

  try {
    await act(async () => root.render(createElement(SessionsList, { onNewChat: () => 'draft' })));
    assert.equal(rows().length, 600, 'every conversation keeps its place');
    // Unmeasured (a scroller with no size): the first rows and the open chat.
    assert.equal(drawn().length, INITIAL_ROWS + 1);
    assert.ok(drawn().includes('c550'), 'the open chat renders wherever it is');
    const holder = scroller.querySelector('[data-conv-holder]');
    assert.equal(holder.getAttribute('aria-hidden'), 'true');
    assert.match(holder.getAttribute('style'), /height:\s*var\(--ui-list-h\)/);

    // Lay the rows out: row i at i * ROW in a VIEW-px scroller.
    let scrollTop = 0;
    const order = new Map();
    const rect = (top, height) => ({ top, bottom: top + height, height, left: 0, right: 200, width: 200, x: 0, y: top });
    window.HTMLElement.prototype.getBoundingClientRect = function () {
      if (this === scroller) return rect(0, VIEW);
      const id = this.getAttribute('data-conv-row');
      if (id) return rect(order.get(id) * ROW - scrollTop, 30);
      return rect(0, 0);
    };
    rows().forEach((row, i) => order.set(row.getAttribute('data-conv-row'), i));

    // Scrolled deep into the list: the rows around the view render.
    scrollTop = 300 * ROW;
    await act(async () => { scroller.dispatchEvent(new window.Event('scroll')); });
    const deep = drawn();
    const span = Math.ceil((VIEW + 2 * OVERSCAN_PX) / ROW) + 2;
    assert.ok(deep.length <= span + 1, `${deep.length} rows render, at most ${span} and the open chat`);
    for (let i = 300; i < 300 + VIEW / ROW; i++) assert.ok(deep.includes(`c${pad(i)}`), `row ${i} in view renders`);
    assert.ok(!deep.includes('c000'), 'a row far above the view is a holder');
    assert.ok(deep.includes('c550'), 'the open chat still renders');
    assert.equal(rows().length, 600);

    // A short scroll within the window changes nothing.
    scrollTop += 5 * ROW;
    await act(async () => { scroller.dispatchEvent(new window.Event('scroll')); });
    assert.deepEqual(drawn(), deep);
  } finally {
    await act(async () => root.unmount());
    scroller.remove();
  }
});
