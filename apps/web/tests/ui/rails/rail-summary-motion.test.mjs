// The closed rail's computers (components/sidebar/rail-summary.tsx) stay
// mounted, transparent, behind the open sidebar. A running one's logo moves
// only while the rail is closed: behind the open sidebar the page would make
// every frame of a motion nobody sees.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installDom, render } from "../../_support/dom.mjs";
import { installLoader } from "../../_support/load.mjs";

installDom({ pathname: "/chat" });
installLoader({});
const { createElement } = await import("react");
const { RailSummary } = await import("../../../components/sidebar/rail-summary.tsx");
const { useMachines } = await import("../../../lib/machines/store.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");

const local = (system) => ({ id: "local", name: "Here", system, enabled: true, connection: { kind: "local" }, status: { state: "connected" } });

function run(system) {
  useMachines.setState({ items: [local(system)], loaded: true });
  useSessionStore.getState().setConversations([{ id: "c0", title: "Chat", created_at: 1, updated_at: 1 }]);
  useSessionStore.setState({ runningTasks: { c0: { session_id: "c0" } } });
}

test("a running computer's logo moves on the closed rail and not behind the open sidebar", async () => {
  run("macos");
  const view = await render(createElement(RailSummary, { open: true, onOpen() {} }));
  try {
    const moving = () => view.container.querySelectorAll("[data-machine-running]").length;
    assert.equal(view.container.querySelectorAll("[data-machine-system]").length, 1);
    assert.equal(moving(), 0);
    assert.match(view.container.querySelector('[data-rail-item="local"]').getAttribute("aria-label"), /1 running/, "it still says so");
    await view.rerender(createElement(RailSummary, { open: false, onOpen() {} }));
    assert.equal(moving(), 1);
    await view.rerender(createElement(RailSummary, { open: true, onOpen() {} }));
    assert.equal(moving(), 0);
  } finally {
    await view.unmount();
  }
});

/** Lets elements animate, and answers what was started: [element, keyframes, options]. */
function animations() {
  const started = [];
  globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
  window.matchMedia = () => ({ matches: false, addEventListener() {} });
  const prototype = window.HTMLElement.prototype;
  const own = Object.getOwnPropertyDescriptor(prototype, "animate");
  Object.defineProperty(prototype, "animate", { configurable: true, value(keyframes, options) {
    started.push([this, keyframes, options]);
    return { cancel() {}, pause() {}, startTime: null, playState: "running" };
  } });
  return { started, restore() {
    if (own) Object.defineProperty(prototype, "animate", own); else delete prototype.animate;
    delete globalThis.IntersectionObserver;
  } };
}

for (const [system, steps] of [["macos", 45], ["windows", 45], ["linux", 33]]) {
  test(`the ${system} logo moves as one strip of drawings, stepped with every other mark`, async () => {
    run(system);
    const seen = animations();
    const view = await render(createElement(RailSummary, { open: false, onOpen() {} }));
    try {
      assert.equal(seen.started.length, 1);
      const [[strip, keyframes, options]] = seen.started;
      assert.equal(strip.tagName, "SPAN", "an svg child would be laid out at every step");
      assert.equal(options.easing, `steps(${steps})`);
      const drawings = strip.querySelectorAll("svg > g");
      assert.equal(drawings.length, 1 + Math.ceil(steps / 2));
      // 20 px and 4 px of room on each side, whole display pixels at every quarter of scaling:
      // whole drawings, the one at rest left out.
      const shown = keyframes.map((frame) => Number(/^translateX\((-?\d+)px\)$/.exec(frame.transform)[1]) / -28);
      assert.equal(shown.length, steps + 1);
      assert.deepEqual(new Set(shown), new Set(Array.from({ length: drawings.length - 1 }, (_, index) => index + 1)));
      for (let step = 1; step <= steps; step++) assert.ok(Math.abs(shown[step] - shown[step - 1]) <= 1, `no jump at step ${step}`);
      assert.equal(new Set([...drawings].map((drawing) => drawing.innerHTML.replace(/id="[^"]*"|#[^)"]*/g, ""))).size, drawings.length, "each position is its own drawing");
    } finally {
      await view.unmount();
      seen.restore();
    }
  });
}

test("a running computer whose system is not known fades", async () => {
  run(null);
  const seen = animations();
  const view = await render(createElement(RailSummary, { open: false, onOpen() {} }));
  try {
    assert.equal(seen.started.length, 1);
    const [[target, keyframes, options]] = seen.started;
    assert.equal(target.tagName, "SPAN");
    assert.deepEqual([options.easing, keyframes.length], ["steps(45)", 46]);
    assert.deepEqual([Math.max(...keyframes.map((f) => f.opacity)), Math.min(...keyframes.map((f) => f.opacity))], [0.999, 0.35]);
  } finally {
    await view.unmount();
    seen.restore();
  }
});
