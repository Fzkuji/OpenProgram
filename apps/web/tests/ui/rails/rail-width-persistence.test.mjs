// A rail with a storage key keeps its width in this browser and can go back to its default.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { parseHTML } from "linkedom";
import postcss from "postcss";

const { window } = parseHTML("<!doctype html><html><body></body></html>");
const saved = new Map();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
window.localStorage = { getItem: key => saved.get(key) ?? null, setItem: (key, value) => saved.set(key, value), removeItem: key => saved.delete(key) };
globalThis.requestAnimationFrame = callback => setTimeout(() => callback(0), 0);
window.requestAnimationFrame = globalThis.requestAnimationFrame;
window.cancelAnimationFrame = clearTimeout;
window.setTimeout = setTimeout;
window.clearTimeout = clearTimeout;

const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const {
  SNAP_ENTER_REACH,
  SNAP_EXIT_REACH,
  resolveSnapWidth,
  snapWidth,
  useResizableRail,
} = await import("../../../components/layout/use-resizable-rail.ts");

let rail;
function Host(props) { rail = useResizableRail({ open: true, minWidth: 240, maxWidth: 720, defaultWidth: 288, direction: -1, ...props }); return null; }
async function mount(props) {
  const host = document.createElement("div");
  const root = createRoot(host);
  await act(async () => root.render(createElement(Host, props)));
  return () => act(async () => root.unmount());
}
const key = name => ({ key: name, preventDefault() {} });
test.beforeEach(() => saved.clear());

test("a stored width comes back, clamped to the rail's limits", async () => {
  saved.set("rail", "500");
  let unmount = await mount({ storageKey: "rail" });
  assert.equal(rail.style.width, "500px");
  await unmount();
  saved.set("rail", "9000");
  unmount = await mount({ storageKey: "rail" });
  assert.equal(rail.style.width, "720px");
  await unmount();
});

test("a nonsense stored width is ignored", async () => {
  saved.set("rail", "wide");
  const unmount = await mount({ storageKey: "rail" });
  assert.equal(rail.style.width, "288px");
  await unmount();
});

test("the arrow keys move the handle by 24 and save it; the right rail grows leftward", async () => {
  const unmount = await mount({ storageKey: "rail" });
  assert.equal(rail.resizeHandleProps.role, "separator");
  await act(async () => rail.resizeHandleProps.onKeyDown(key("ArrowLeft")));
  assert.equal(rail.style.width, "312px");
  assert.equal(saved.get("rail"), "312");
  await act(async () => rail.resizeHandleProps.onKeyDown(key("ArrowRight")));
  assert.equal(rail.style.width, "288px");
  await unmount();
});

test("a drag saves when it ends, not while it moves", async () => {
  const unmount = await mount({ storageKey: "rail" });
  const target = { setPointerCapture() {} };
  await act(async () => rail.resizeHandleProps.onPointerDown({ button: 0, clientX: 500, pointerId: 1, preventDefault() {}, currentTarget: target }));
  await act(async () => rail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 400 }));
  assert.equal(rail.style.width, "388px");
  assert.equal(saved.has("rail"), false);
  await act(async () => rail.resizeHandleProps.onPointerUp());
  assert.equal(saved.get("rail"), "388");
  await unmount();
});

const handle = { setPointerCapture() {} };
// The way back to the default is walked over a few frames.
const arrived = async () => {
  for (let tries = 0; tries < 200 && (rail.style.width !== "288px" || rail.style.transition === "none"); tries += 1) await act(async () => { await new Promise(resolve => setTimeout(resolve, 5)); });
};
const drag = async (from, to) => {
  await act(async () => rail.resizeHandleProps.onPointerDown({ button: 0, clientX: from, pointerId: 1, preventDefault() {}, currentTarget: handle }));
  await act(async () => rail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: to }));
  await act(async () => rail.resizeHandleProps.onPointerUp());
};

test("a double-click puts the rail back at its default and forgets the stored width", async () => {
  saved.set("rail", "500");
  const unmount = await mount({ storageKey: "rail" });
  await act(async () => rail.resizeHandleProps.onDoubleClick());
  assert.equal(saved.has("rail"), false, "forgotten at once, not when the move ends");
  assert.notEqual(rail.style.width, "288px", "it travels there");
  assert.equal(rail.style.transition, "none");
  await arrived();
  assert.equal(rail.style.width, "288px");
  assert.notEqual(rail.style.transition, "none");
  assert.equal(saved.has("rail"), false);
  await unmount();
});

test("Enter on the handle does what a double-click does", async () => {
  saved.set("rail", "500");
  const unmount = await mount({ storageKey: "rail" });
  await act(async () => rail.resizeHandleProps.onKeyDown(key("Enter")));
  assert.equal(saved.has("rail"), false, "forgotten at once, not when the move ends");
  assert.notEqual(rail.style.width, "288px", "it travels there");
  assert.equal(rail.style.transition, "none");
  await arrived();
  assert.equal(rail.style.width, "288px");
  assert.notEqual(rail.style.transition, "none");
  assert.equal(saved.has("rail"), false);
  await unmount();
});

test("a drag ending near the default lands on it and stores nothing", async () => {
  saved.set("rail", "400");
  const unmount = await mount({ storageKey: "rail" });
  await drag(500, 607);
  assert.equal(rail.style.width, "288px");
  assert.equal(saved.has("rail"), false);
  // Pulling past the breakout threshold leaves the default detent cleanly.
  await drag(500, 470);
  assert.equal(rail.style.width, "318px");
  assert.equal(saved.get("rail"), "318");
  await unmount();
});

test("the handle says when a drag rests on the default width", async () => {
  saved.set("rail", "400");
  const unmount = await mount({ storageKey: "rail" });
  assert.equal(rail.resizeHandleProps["data-snapped"], undefined);
  await act(async () => rail.resizeHandleProps.onPointerDown({ button: 0, clientX: 500, pointerId: 1, preventDefault() {}, currentTarget: handle }));
  assert.equal(rail.resizeHandleProps["data-snapped"], undefined);
  await act(async () => rail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 607 }));
  assert.equal(rail.resizeHandleProps["data-snapped"], "");
  await act(async () => rail.resizeHandleProps.onPointerUp());
  assert.equal(rail.resizeHandleProps["data-snapped"], undefined);
  await unmount();
});

test("a drag rests on the nearest snap width within reach, and is free elsewhere", () => {
  const snaps = [288, 544, 800];
  assert.equal(SNAP_ENTER_REACH, 14);
  assert.equal(SNAP_EXIT_REACH, 24);
  assert.equal(snapWidth(292, snaps), 288);
  assert.equal(snapWidth(530, snaps), 544);
  assert.equal(snapWidth(814, snaps), 800);
  assert.equal(snapWidth(529, snaps), 529);
  assert.equal(snapWidth(420, snaps), 420);
  assert.equal(snapWidth(300, [296, 304]), 296, "the nearer of two");
});

test("magnetic snap hysteresis enters cleanly, holds across the detent band, and breaks out cleanly in both directions", () => {
  const snaps = [288];

  // Approaching from wider (400 -> 288 -> narrower): enters at 288 + 14 = 302,
  // holds all the way through 288 - 24 = 264, breaks out at 263 without jitter.
  assert.deepEqual(resolveSnapWidth(303, snaps, { held: null, previousWidth: 320 }), { width: 303, snapped: null });
  assert.deepEqual(resolveSnapWidth(302, snaps, { held: null, previousWidth: 303 }), { width: 288, snapped: 288 });
  assert.deepEqual(resolveSnapWidth(288, snaps, { held: 288, previousWidth: 302 }), { width: 288, snapped: 288 });
  assert.deepEqual(resolveSnapWidth(264, snaps, { held: 288, previousWidth: 288 }), { width: 288, snapped: 288 });
  assert.deepEqual(resolveSnapWidth(263, snaps, { held: 288, previousWidth: 264 }), { width: 263, snapped: null });
  // Slight reversal right after breakout must not flicker back into snap.
  assert.deepEqual(resolveSnapWidth(270, snaps, { held: null, previousWidth: 263 }), { width: 270, snapped: null });
  assert.deepEqual(resolveSnapWidth(274, snaps, { held: null, previousWidth: 270 }), { width: 288, snapped: 288 });

  // Approaching from narrower (220 -> 288 -> wider): enters at 288 - 14 = 274,
  // holds all the way through 288 + 24 = 312, breaks out at 313 without jitter.
  assert.deepEqual(resolveSnapWidth(273, snaps, { held: null, previousWidth: 240 }), { width: 273, snapped: null });
  assert.deepEqual(resolveSnapWidth(274, snaps, { held: null, previousWidth: 273 }), { width: 288, snapped: 288 });
  assert.deepEqual(resolveSnapWidth(312, snaps, { held: 288, previousWidth: 274 }), { width: 288, snapped: 288 });
  assert.deepEqual(resolveSnapWidth(313, snaps, { held: 288, previousWidth: 312 }), { width: 313, snapped: null });
  assert.deepEqual(resolveSnapWidth(305, snaps, { held: null, previousWidth: 313 }), { width: 305, snapped: null });

  // Fast drag crossing the snap point in a single frame catches it when within exitReach,
  // whereas a huge throw well beyond exitReach passes through unobstructed.
  assert.deepEqual(resolveSnapWidth(270, snaps, { held: null, previousWidth: 305 }), { width: 288, snapped: 288 });
  assert.deepEqual(resolveSnapWidth(306, snaps, { held: null, previousWidth: 270 }), { width: 288, snapped: 288 });
  assert.deepEqual(resolveSnapWidth(220, snaps, { held: null, previousWidth: 400 }), { width: 220, snapped: null });
});

test("mounted DOM drag clears data-snapped on breakout, pointerup, pointercancel, blur, lostpointercapture, buttons=0, and reset", async () => {
  let mountedRail;
  function MountedHost(props) {
    mountedRail = useResizableRail({
      open: true,
      minWidth: 200,
      maxWidth: 800,
      defaultWidth: 288,
      direction: 1,
      storageKey: "left-rail",
      ...props,
    });
    return createElement(
      "div",
      { id: "shell", style: mountedRail.style, ...mountedRail.shellProps },
      createElement("div", { id: "handle", ...mountedRail.resizeHandleProps }),
    );
  }

  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  const flushRaf = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
  const getShell = () => host.querySelector("#shell");
  const getHandle = () => host.querySelector("#handle");

  try {
    // 1. Drag from 400px into default 288px, hold through detent, release at 288px:
    //    data-snapped must appear while dragging on 288px and vanish on pointerup.
    saved.set("left-rail", "400");
    await act(async () => root.render(createElement(MountedHost)));
    const handleEl = getHandle();
    handleEl.setPointerCapture = () => {};

    assert.equal(handleEl.hasAttribute("data-snapped"), false, "never blue at rest");
    await act(async () => mountedRail.resizeHandleProps.onPointerDown({
      button: 0, clientX: 400, pointerId: 1, preventDefault() {}, currentTarget: handleEl,
    }));
    assert.equal(handleEl.getAttribute("data-resizing"), "true");
    assert.equal(handleEl.hasAttribute("data-snapped"), false);

    // Approach within SNAP_ENTER_REACH (400 - 98 = 302 -> snaps to 288).
    await act(async () => mountedRail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 302 }));
    await flushRaf();
    assert.equal(getShell().style.width, "288px");
    assert.equal(handleEl.hasAttribute("data-snapped"), true, "blue indicator lights up when snapped during drag");

    // Hold inside SNAP_EXIT_REACH (288 - 24 = 264 -> still latched at 288).
    await act(async () => mountedRail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 264 }));
    await flushRaf();
    assert.equal(getShell().style.width, "288px");
    assert.equal(handleEl.hasAttribute("data-snapped"), true, "stays locked and blue across sticky detent");

    // Pull past SNAP_EXIT_REACH (263 -> breaks out cleanly and clears blue).
    await act(async () => mountedRail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 263 }));
    await flushRaf();
    assert.equal(getShell().style.width, "263px");
    assert.equal(handleEl.hasAttribute("data-snapped"), false, "blue disappears immediately on breakout");

    // Return into snap from below (274 -> snaps back to 288), then release at default width.
    await act(async () => mountedRail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 274 }));
    await flushRaf();
    assert.equal(getShell().style.width, "288px");
    assert.equal(handleEl.hasAttribute("data-snapped"), true);
    await act(async () => mountedRail.resizeHandleProps.onPointerUp());
    assert.equal(getShell().style.width, "288px");
    assert.equal(handleEl.getAttribute("data-resizing"), "false");
    assert.equal(handleEl.hasAttribute("data-snapped"), false, "blue MUST disappear after pointerup at default width");

    // 2. Bare pointerdown + pointerup at default width must never flash or retain blue.
    await act(async () => mountedRail.resizeHandleProps.onPointerDown({
      button: 0, clientX: 288, pointerId: 2, preventDefault() {}, currentTarget: handleEl,
    }));
    assert.equal(handleEl.hasAttribute("data-snapped"), false, "no blue on bare pointerdown at default");
    await act(async () => mountedRail.resizeHandleProps.onPointerUp());
    assert.equal(handleEl.hasAttribute("data-snapped"), false);

    // 3. pointercancel, lostpointercapture, window blur, and buttons=0 while snapped all clear blue.
    for (const endDrag of [
      () => mountedRail.resizeHandleProps.onPointerCancel(),
      () => mountedRail.resizeHandleProps.onLostPointerCapture(),
      () => window.dispatchEvent(new window.Event("blur")),
      () => mountedRail.resizeHandleProps.onPointerMove({ buttons: 0, clientX: 290 }),
    ]) {
      await act(async () => mountedRail.resizeHandleProps.onPointerDown({
        button: 0, clientX: 288, pointerId: 3, preventDefault() {}, currentTarget: handleEl,
      }));
      await act(async () => mountedRail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 294 }));
      await flushRaf();
      assert.equal(handleEl.hasAttribute("data-snapped"), true, "snapped while nudged within detent");
      await act(async () => endDrag());
      assert.equal(handleEl.getAttribute("data-resizing"), "false");
      assert.equal(handleEl.hasAttribute("data-snapped"), false, "blue cleared on drag end");
    }

    // 4. Double-click reset to default width glides to 288px and never leaves data-snapped stuck.
    await act(async () => mountedRail.resizeHandleProps.onPointerDown({
      button: 0, clientX: 288, pointerId: 4, preventDefault() {}, currentTarget: handleEl,
    }));
    await act(async () => mountedRail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 420 }));
    await flushRaf();
    await act(async () => mountedRail.resizeHandleProps.onPointerUp());
    assert.equal(getShell().style.width, "420px");

    await act(async () => mountedRail.resizeHandleProps.onDoubleClick());
    for (let tries = 0; tries < 200 && (getShell().style.width !== "288px" || mountedRail.style.transition === "none"); tries += 1) {
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 5)); });
    }
    assert.equal(getShell().style.width, "288px");
    assert.equal(handleEl.hasAttribute("data-snapped"), false, "double-click reset must never leave blue stuck at default");
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});

test("unreachable snap widths beyond the current window cap do not falsely snap", async () => {
  saved.set("rail", "400");
  window.innerWidth = 1000;
  const unmount = await mount({
    storageKey: "rail",
    maxWidth: 800,
    snapWidths: [288, 544, 800],
    maxWindowShare: 0.536, // limit = 536 (< 544)
  });
  await act(async () => rail.resizeHandleProps.onPointerDown({
    button: 0, clientX: 600, pointerId: 1, preventDefault() {}, currentTarget: handle,
  }));
  // Move to 535 (within 14px of 544, but 544 exceeds limit 536).
  await act(async () => rail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 600 - 135 }));
  assert.equal(rail.style.width, "535px");
  assert.equal(rail.resizeHandleProps["data-snapped"], undefined);
  await act(async () => rail.resizeHandleProps.onPointerUp());
  await unmount();
});

test("layout.css scopes the snapped accent indicator strictly to active resizing", () => {
  const css = readFileSync(new URL("../../../app/styles/base/layout.css", import.meta.url), "utf8");
  const root = postcss.parse(css);
  let hasScoped = false;
  let hasUnscoped = false;
  root.walkRules((rule) => {
    for (const sel of rule.selectors ?? []) {
      if (sel === '.rail-resize-handle[data-resizing="true"][data-snapped]::after') {
        hasScoped = true;
      }
      if (sel === ".rail-resize-handle[data-snapped]::after") {
        hasUnscoped = true;
      }
    }
  });
  assert.equal(hasScoped, true, "snapped style must require data-resizing=\"true\"");
  assert.equal(hasUnscoped, false, "unscoped [data-snapped]::after must not exist");
});

test("a rail with several snap widths rests on each, and the handle says so", async () => {
  saved.set("rail", "288");
  const unmount = await mount({ storageKey: "rail", maxWidth: 800, snapWidths: [288, 544, 800] });
  await act(async () => rail.resizeHandleProps.onPointerDown({ button: 0, clientX: 1000, pointerId: 1, preventDefault() {}, currentTarget: handle }));
  await act(async () => rail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 1000 - 230 }));
  assert.equal(rail.style.width, "518px");
  assert.equal(rail.resizeHandleProps["data-snapped"], undefined);
  await act(async () => rail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 1000 - 260 }));
  assert.equal(rail.style.width, "544px", "two columns' width");
  assert.equal(rail.resizeHandleProps["data-snapped"], "");
  await act(async () => rail.resizeHandleProps.onPointerMove({ buttons: 1, clientX: 1000 - 515 }));
  assert.equal(rail.style.width, "800px", "three columns' width");
  await act(async () => rail.resizeHandleProps.onPointerUp());
  assert.equal(saved.get("rail"), "800");
  await unmount();
});

test("the window limits what is drawn, and the stored width comes back when it widens", async () => {
  saved.set("rail", "700");
  window.innerWidth = 1000;
  let listener;
  const added = window.addEventListener, removed = window.removeEventListener;
  window.addEventListener = (name, callback) => { if (name === "resize") listener = callback; else added.call(window, name, callback); };
  window.removeEventListener = () => {};
  const unmount = await mount({ storageKey: "rail", maxWindowShare: 0.45 });
  assert.equal(rail.style.width, "450px");
  assert.equal(saved.get("rail"), "700");
  window.innerWidth = 1600;
  await act(async () => listener());
  assert.equal(rail.style.width, "700px");
  window.innerWidth = 800;
  await act(async () => listener());
  assert.equal(rail.style.width, "700px", "a floating rail takes nothing from the centre column");
  await unmount();
  window.addEventListener = added;
  window.removeEventListener = removed;
});

test("without a storage key the rail stores nothing and the handle takes no keys", async () => {
  saved.set("rail", "500");
  const unmount = await mount({});
  assert.equal(rail.style.width, "288px");
  assert.equal(rail.resizeHandleProps.onKeyDown, undefined);
  assert.equal(rail.resizeHandleProps.onDoubleClick, undefined);
  assert.equal(rail.resizeHandleProps.role, undefined);
  await unmount();
});

test("useSearchField snapshot only flips when crossing the pinned threshold, not every 32px", async () => {
  const { useSearchField } = await import("../../../components/sidebar/use-wide-list.ts");
  const prevRO = globalThis.ResizeObserver;
  let roCallback = null;
  globalThis.ResizeObserver = class {
    constructor(cb) { roCallback = cb; }
    observe() {}
    disconnect() {}
  };
  const convSection = document.createElement("div");
  convSection.id = "convSection";
  document.body.appendChild(convSection);

  let renders = 0;
  let latest = false;
  function SearchFieldProbe({ pinnedCount }) {
    renders += 1;
    latest = useSearchField(pinnedCount);
    return null;
  }

  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SearchFieldProbe, { pinnedCount: 3 })));
    const initialRenders = renders;
    assert.equal(latest, false);

    // Below the threshold, in one column and, from 416, in two: must not re-render.
    await act(async () => roCallback([{ contentRect: { width: 360 } }]));
    await act(async () => roCallback([{ contentRect: { width: 420 } }]));
    assert.equal(latest, false);
    assert.equal(renders, initialRenders, "no re-render while staying below threshold");

    // Cross the threshold (440 - 16 = 424 -> cap = 3 >= 3): flips true once.
    await act(async () => roCallback([{ contentRect: { width: 440 } }]));
    assert.equal(latest, true);
    assert.equal(renders, initialRenders + 1, "re-renders once when crossing threshold");

    // Keep widening by 32px+ steps while cap rises 4, 5, 6: must not re-render again.
    await act(async () => roCallback([{ contentRect: { width: 472 } }]));
    await act(async () => roCallback([{ contentRect: { width: 504 } }]));
    await act(async () => roCallback([{ contentRect: { width: 536 } }]));
    assert.equal(latest, true);
    assert.equal(renders, initialRenders + 1, "no extra re-renders as fieldPinnedCap increments above threshold");
  } finally {
    await act(async () => root.unmount());
    convSection.remove();
    globalThis.ResizeObserver = prevRO;
  }
});
