// Past about a hundred rows the sidebar's conversation list draws only the
// rows near its scroller's view; one empty box stands for each stretch of the
// others, exactly as high, so the list looks and scrolls as if all were there.
// The open chat is always drawn, a scroll moves the window, and a change of
// one conversation draws that row again and no other.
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

test('600 conversations render a bounded window of rows and boxes for the rest', async () => {
  await build({
    absWorkingDir: web,
    stdin: {
      contents: "export {SessionsList} from './components/sidebar/sessions/sessions-list'; export {useSessionStore} from '@/lib/session-store'; export {INITIAL_ROWS, OVERSCAN_PX} from './components/sidebar/sessions/list-window';",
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
    window, document: window.document, Element: window.Element, HTMLElement: window.HTMLElement, customElements: window.customElements,
    localStorage: storage, sessionStorage: storage, requestAnimationFrame: (fn) => setTimeout(fn, 0), IS_REACT_ACT_ENVIRONMENT: true,
  });
  const resizes = new Map();
  globalThis.ResizeObserver = class {
    constructor(onResize) { this.onResize = onResize; }
    observe(element) { resizes.set(element, this.onResize); }
    unobserve(element) { resizes.delete(element); }
    disconnect() { for (const [element, cb] of resizes) if (cb === this.onResize) resizes.delete(element); }
  };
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
  scroller.id = 'convList';
  document.body.append(scroller);
  const root = createRoot(scroller);
  const drawn = () => [...scroller.querySelectorAll('[data-conv-row]')].map((row) => row.getAttribute('data-conv-row'));
  const boxes = () => [...scroller.querySelectorAll('[data-undrawn]')];
  /** The rows the list has room for: those drawn and those a box stands for. */
  const places = () => drawn().length + boxes().reduce((total, box) => total + Number(box.getAttribute('data-count')), 0);

  try {
    await act(async () => root.render(createElement(SessionsList, { onNewChat: () => 'draft' })));
    assert.equal(places(), 600, 'every conversation keeps its place');
    // Unmeasured (a scroller with no size): the first rows and the open chat.
    assert.equal(drawn().length, INITIAL_ROWS + 1);
    assert.ok(drawn().includes('c550'), 'the open chat is drawn wherever it is');
    assert.deepEqual(boxes().map((box) => box.getAttribute('data-count')), [String(550 - INITIAL_ROWS), '49']);
    assert.equal(boxes()[0].getAttribute('aria-hidden'), 'true');
    assert.match(boxes()[1].getAttribute('style'), /height:\s*1518px/, '49 rows of 30px, 1px apart');

    // Lay the rows out: row i at i * ROW in a VIEW-px scroller.
    let scrollTop = 0;
    let height = 2 * VIEW;
    const rect = (top, height) => ({ top, bottom: top + height, height, left: 0, right: 200, width: 200, x: 0, y: top });
    window.HTMLElement.prototype.getBoundingClientRect = function () {
      if (this === scroller) return rect(0, height);
      const id = this.getAttribute('data-conv-row');
      if (id) return rect(Number(id.slice(1)) * ROW - scrollTop, ROW - 1);
      if (this.hasAttribute('data-row-run')) return rect(-scrollTop, 600 * ROW - 1);
      return rect(0, 0);
    };

    // A smaller viewport, or content above a project growing, can leave
    // all visible rows covered. Its old, larger window must still shrink.
    const resize = () => act(async () => { resizes.get(scroller)([{ target: scroller }]); });
    await resize();
    assert.equal(drawn().length, Math.ceil((height + OVERSCAN_PX) / ROW) + 1);
    height = VIEW;
    await resize();
    assert.equal(drawn().length, Math.ceil((height + OVERSCAN_PX) / ROW) + 1,
      'an already covered viewport releases rows beyond overscan while retaining the open chat');
    assert.ok(drawn().includes('c550'));
    assert.equal(places(), 600);

    // Scrolled deep into the list: the rows around the view are drawn.
    scrollTop = 300 * ROW;
    await act(async () => { scroller.dispatchEvent(new window.Event('scroll')); });
    const deep = drawn();
    const span = Math.ceil((VIEW + 2 * OVERSCAN_PX) / ROW) + 2;
    assert.ok(deep.length <= span + 1, `${deep.length} rows drawn, at most ${span} and the open chat`);
    for (let i = 300; i < 300 + VIEW / ROW; i++) assert.ok(deep.includes(`c${pad(i)}`), `row ${i} in view is drawn`);
    assert.ok(!deep.includes('c000'), 'a row far above the view is not');
    assert.ok(deep.includes('c550'), 'the open chat still is');
    assert.deepEqual(deep, [...deep].sort(), 'in the list\'s order');
    assert.equal(places(), 600);
    const [above] = boxes();
    assert.match(above.getAttribute('style'), new RegExp(`height:\\s*${above.getAttribute('data-count') * ROW - 1}px`), 'a box is as high as the rows it stands for');

    // A short scroll within the window changes nothing.
    scrollTop += 5 * ROW;
    await act(async () => { scroller.dispatchEvent(new window.Event('scroll')); });
    assert.deepEqual(drawn(), deep);

    // Opening another chat reads no row's position and moves no window, so it
    // costs the same however long the list is: only the chat left behind goes.
    // The sliding highlight alone is measured, where it leaves and where it lands.
    const measure = window.HTMLElement.prototype.getBoundingClientRect;
    const reads = [];
    window.HTMLElement.prototype.getBoundingClientRect = function () { reads.push(this); return measure.call(this); };
    await act(async () => useSessionStore.setState({ currentSessionId: 'c310' }));
    window.HTMLElement.prototype.getBoundingClientRect = measure;
    assert.ok(reads.every((element) => element.hasAttribute('data-active-pill')), 'no row or box position read');
    assert.ok(reads.length <= 2, `${reads.length} reads of the highlight, at most 2`);
    assert.deepEqual(drawn(), deep.filter((id) => id !== 'c550'));
    const current = scroller.querySelector('[data-conv-row="c310"]');
    const pill = current.querySelector('[data-active-pill]');
    assert.equal(scroller.querySelectorAll('[data-active-pill]').length, 1);
    assert.equal(current.getAttribute('aria-current'), 'true');
    assert.equal(current.getAttribute('role'), 'button');
    assert.equal(current.getAttribute('tabindex'), '0');
    assert.equal(pill.getAttribute('aria-hidden'), 'true');
    assert.ok(pill.classList.contains('bg-bg-selected'));
    await act(async () => useSessionStore.getState().setRunningTaskFor('c310', { session_id: 'c310', msg_id: 'running' }));
    assert.ok(pill.classList.contains('bg-transparent'));
    assert.ok(pill.querySelector('.convRunningGlow .convRunningFlow'));
    await act(async () => useSessionStore.setState({ currentSessionId: 'c550' }));
    assert.equal(current.hasAttribute('aria-current'), false);
    assert.equal(current.querySelector('[data-active-pill]'), null);
    assert.deepEqual(drawn(), deep);

    // A row in focus stays while the view leaves it, so the keyboard keeps its place.
    Object.defineProperty(document, 'activeElement', { value: scroller.querySelector('[data-conv-row="c305"]'), configurable: true });
    scrollTop = 0;
    await act(async () => { scroller.dispatchEvent(new window.Event('scroll')); });
    assert.ok(drawn().includes('c305') && drawn().includes('c000'));
    assert.ok(!drawn().includes('c304'));

    // One conversation's new title draws its row; the others are the same elements.
    const before = new Map([...scroller.querySelectorAll('[data-conv-row]')].map((row) => [row.getAttribute('data-conv-row'), row.innerHTML]));
    await act(async () => useSessionStore.getState().upsertConversation({ ...many[3], title: 'Chat 003 renamed' }));
    const after = [...scroller.querySelectorAll('[data-conv-row]')];
    assert.deepEqual(after.filter((row) => before.get(row.getAttribute('data-conv-row')) !== row.innerHTML)
      .map((row) => row.getAttribute('data-conv-row')), ['c003']);

    // Under the pointer the rows hold still; they sort again when it leaves.
    const first = () => drawn().slice(0, 2);
    const top = first();
    scroller.dispatchEvent(new window.Event('pointerenter'));
    await act(async () => useSessionStore.getState().upsertConversation({ ...many[40], title: 'A chat renamed to the top' }));
    assert.deepEqual(first(), top);
    await act(async () => { scroller.dispatchEvent(new window.Event('pointerleave')); });
    assert.deepEqual(first(), ['c040', top[0]]);

    // Once the list fits, its rows use the ordinary shared layout again.
    await act(async () => {
      useSessionStore.getState().setConversations(many.slice(0, 10));
      useSessionStore.setState({ currentSessionId: 'c001' });
    });
    assert.equal(boxes().length, 0);
    let sharedMeasurements = 0;
    window.HTMLElement.prototype.getBoundingClientRect = function () {
      if (this.hasAttribute('data-active-pill')) sharedMeasurements += 1;
      return measure.call(this);
    };
    try {
      await act(async () => useSessionStore.setState({ currentSessionId: 'c002' }));
      assert.ok(sharedMeasurements > 0, 'the small list animates its shared selection');
    } finally {
      window.HTMLElement.prototype.getBoundingClientRect = measure;
    }
  } finally {
    await act(async () => root.unmount());
    scroller.remove();
  }
});
