// The sidebar's first frame has the form its width asks for. Drawn narrow first, a wide one
// slid its toolbar over the list for half a second at every start, over the frame's top line.
import assert from "node:assert/strict";
import test from "node:test";
import { parseHTML } from "linkedom";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const { window } = parseHTML("<!doctype html><html><body></body></html>");
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const { act, createElement, useState } = await import("react");
const { createRoot } = await import("react-dom/client");

test("a wide sidebar is wide in the first thing it draws, and nothing slides there", async () => {
  const { startListAt, useListColumns } = await import("../../../components/sidebar/use-wide-list.ts");
  const { MovesOn } = await import("../../../components/sidebar/moves.tsx");
  const { Moves } = await import("../../../lib/motion/moves.ts");
  const before = { ResizeObserver: globalThis.ResizeObserver, requestAnimationFrame: globalThis.requestAnimationFrame, capture: Moves.prototype.capture, play: Moves.prototype.play };
  // The browser tells an observer only after the frame's layout.
  let told = null;
  globalThis.ResizeObserver = class { constructor(callback) { told = callback; } observe() {} disconnect() {} };
  const frames = [];
  globalThis.requestAnimationFrame = (frame) => frames.push(frame);
  const moved = [];
  Moves.prototype.capture = () => {};
  Moves.prototype.play = () => { moved.push(true); };
  const host = document.createElement("div");
  document.body.appendChild(host);
  const drawn = [];
  function List({ form = "" }) {
    useState(() => startListAt(871));
    const columns = useListColumns();
    drawn.push(columns);
    return createElement("div", { id: "convSection" }, createElement(MovesOn, { form: columns + form }));
  }
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(List)));
    assert.deepEqual([...new Set(drawn)], [3], "never drawn narrow");
    await act(async () => told([{ contentRect: { width: 855 } }]));
    assert.deepEqual([...new Set(drawn)], [3], "what the page measures is what it was told");
    assert.deepEqual(moved, [], "nothing was seen anywhere else before");
    frames.splice(0).forEach((frame) => frame());
    await act(async () => root.render(createElement(List, { form: "folded" })));
    assert.equal(moved.length, 1, "from then on a change moves things");
  } finally {
    await act(async () => root.unmount());
    host.remove();
    Object.assign(Moves.prototype, { capture: before.capture, play: before.play });
    globalThis.ResizeObserver = before.ResizeObserver;
    globalThis.requestAnimationFrame = before.requestAnimationFrame;
  }
});
