import assert from "node:assert/strict";
import test from "node:test";
import { parseHTML } from "linkedom";
import { installLoader } from "../_support/load.mjs";
installLoader({});
const { window } = parseHTML('<html><body></body></html>');
globalThis.window = window;
globalThis.document = window.document;
globalThis.Event = window.Event;
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
window.requestAnimationFrame = () => 1;
window.cancelAnimationFrame = () => {};
const { createElement: h, act } = await import('react');
const { createRoot } = await import('react-dom/client');
const { useProjectDrag } = await import('../../components/sidebar/sessions/use-project-drag.ts');
const { useChatDrag } = await import('../../components/sidebar/sessions/use-chat-drag.ts');

// Two columns, 100px wide: a over b on the left, c on the right beside both.
const CARDS = {
  a: { left: 0, top: 0, rows: ['a1', 'a2'] },
  b: { left: 0, top: 100, rows: ['b1'] },
  c: { left: 110, top: 0, rows: ['c1', 'c2'] },
};
const box = (left, top, height) => () => ({ left, right: left + 100, top, bottom: top + height, height });

async function mount(useDrag, headerOf, rowOf) {
  const out = {};
  function Harness() {
    out.last = useDrag();
    return h('div', { id: 'sidebar', className: 'overflow-y-auto' }, Object.entries(CARDS).map(([id, { rows }]) =>
      h('div', { key: id, 'data-project-id': id },
        h('div', { 'data-project-header': '', ...headerOf?.(out.last, id) }, id),
        rows.map((row) => h('div', { key: row, 'data-chat-row': row, ...rowOf?.(out.last, row, id) }, row)))));
  }
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(h(Harness)));
  const scroller = host.firstElementChild;
  scroller.scrollTop = 0;
  scroller.getBoundingClientRect = () => ({ top: -50, bottom: 400, left: 0, right: 210 });
  for (const [id, { left, top, rows }] of Object.entries(CARDS)) {
    const card = host.querySelector(`[data-project-id="${id}"]`);
    card.getBoundingClientRect = box(left, top, 20 + rows.length * 20);
    [...card.children].forEach((element, index) => {
      element.getBoundingClientRect = box(left, top + index * 20, 20);
      element.setPointerCapture = () => {}; element.hasPointerCapture = () => false;
    });
  }
  out.fire = (element, type, x, y) => act(async () => {
    const event = new window.Event(type, { bubbles: true, cancelable: true });
    Object.assign(event, { button: 0, isPrimary: true, pointerId: 1, clientX: x, clientY: y, detail: 1 });
    element.dispatchEvent(event);
  });
  out.header = (id) => host.querySelector(`[data-project-id="${id}"]`).firstElementChild;
  out.row = (id) => host.querySelector(`[data-chat-row="${id}"]`);
  out.done = () => act(async () => root.unmount());
  return out;
}

test('a project carried between columns lands by the column under the pointer, and only it moves', async () => {
  const moves = [];
  const drag = await mount(() => useProjectDrag(true, (...move) => moves.push(move)), (last, id) => last.headerProps(id));
  await drag.fire(drag.header('b'), 'pointerdown', 10, 105);
  await drag.fire(drag.header('b'), 'pointermove', 150, 5);
  assert.equal(drag.last.projectOffsetX('b'), 140);
  assert.equal(drag.last.projectOffset('b'), -100);
  assert.equal(drag.last.projectOffset('a'), 0);
  assert.equal(drag.last.projectOffset('c'), 0);
  assert.equal(drag.last.projectDropSide('c'), 'before');
  assert.equal(drag.last.projectDropSide('a'), undefined);
  await drag.fire(drag.header('b'), 'pointerup', 150, 5);
  assert.deepEqual(moves, [['b', 'c', 'before']]);
  await drag.done();
});

test('a chat carried between columns lands in the card under the pointer, whose rows alone make room', async () => {
  const drops = [];
  const drag = await mount(() => useChatDrag(true, true, (...drop) => drops.push(drop)), null, (last, row, id) => last.rowProps(row, id));
  await drag.fire(drag.row('a1'), 'pointerdown', 10, 30);
  await drag.fire(drag.row('a1'), 'pointermove', 150, 45);
  assert.deepEqual(drag.last.draggingChat, { id: 'a1', dx: 140, dy: 15 });
  assert.equal(drag.last.dropProject, 'c');
  assert.deepEqual(drag.last.offsets, { 'r:c2': 20 });
  await drag.fire(drag.row('a1'), 'pointerup', 150, 45);
  assert.deepEqual(drops, [['a1', 'c', 'c1', 'c2']]);
  // Between the cards there is no place to land.
  await drag.fire(drag.row('a1'), 'pointerdown', 10, 30);
  await drag.fire(drag.row('a1'), 'pointermove', 105, 45);
  assert.equal(drag.last.dropProject, null);
  await drag.fire(drag.row('a1'), 'pointerup', 105, 45);
  assert.equal(drops.length, 1);
  // Within its own card the row is reordered.
  await drag.fire(drag.row('a1'), 'pointerdown', 10, 30);
  await drag.fire(drag.row('a1'), 'pointermove', 12, 58);
  await drag.fire(drag.row('a1'), 'pointerup', 12, 58);
  assert.deepEqual(drops[1], ['a1', 'a', 'a2', null]);
  await drag.done();
});
