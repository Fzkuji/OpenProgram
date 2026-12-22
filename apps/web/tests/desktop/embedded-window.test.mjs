// A tab holding another application's window: where the worker puts the
// window, where a point in the tab lands in it, and how input is batched.
import assert from "node:assert/strict";
import test from "node:test";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";

import { scratchDir } from "../scratch-dir.mjs";

const webPath = dirname(fileURLToPath(new URL("../../package.json", import.meta.url)));
const dir = scratchDir(webPath, "embedded-window-test");
const bundle = join(dir, "embedded-window.mjs");
await build({
  absWorkingDir: webPath,
  stdin: {
    contents: `export * from "./lib/desktop/embedded-window/embedded-window";
export { LiveWindowView } from "./components/center-tabs/window/live-window-view";
export { dispatchChanged } from "./lib/net/ws/changes";
export { setSocket } from "./lib/runtime-bridge/state";`,
    resolveDir: webPath,
  },
  bundle: true, format: "esm", jsx: "automatic", outfile: bundle,
  packages: "external", platform: "node", tsconfig: join(webPath, "tsconfig.json"),
  loader: { ".css": "empty" },
});
const embedded = await import(pathToFileURL(bundle).href);

const mac = { platform: "darwin", pid: 1, handle: "0", zoom: 1.25, scale: 2, content: { x: 100, y: 40, width: 1200, height: 800 } };
const win = { ...mac, platform: "win32", handle: "4660", scale: 1.5 };

test("macOS places the window behind the tab in screen points", () => {
  assert.deepEqual(embedded.hostRect(mac, { left: 200, top: 50, width: 400, height: 300 }), [350, 103, 500, 375]);
});

test("Windows and Linux place the child in device pixels of the client area", () => {
  assert.deepEqual(embedded.hostRect(win, { left: 200, top: 50, width: 400, height: 300 }), [375, 94, 750, 563]);
});

test("a point in the tab is that point of the window, scaled by the page zoom, and null outside its frame", () => {
  assert.deepEqual(embedded.windowPoint(mac, 40, 10), { x: 50, y: 12.5 });
  assert.deepEqual(embedded.windowPoint(mac, 40, 10, [100, 40, 300, 200]), { x: 50, y: 12.5 });
  assert.equal(embedded.windowPoint(mac, 260, 10, [100, 40, 300, 200]), null, "260 * 1.25 = 325 > 300 gutter click is ignored");
  assert.equal(embedded.windowPoint(mac, -1, 10, [100, 40, 300, 200]), null);
});

test("LiveWindowView uses globally unique holder IDs, tracks place:true self-resize, ignores gutter clicks, releases held keys on blur, and toggles shortcut capture", async () => {
  const { readFileSync } = await import("node:fs");
  const viewSource = readFileSync(join(webPath, "components/center-tabs/window/live-window-view.tsx"), "utf8");
  assert.doesNotMatch(viewSource, /\buseId\b/, "LiveWindowView must not derive holder IDs from React useId()");
  assert.match(viewSource, /randomUUID/, "LiveWindowView initializes holder IDs with crypto.randomUUID");

  const { parseHTML } = await import("linkedom");
  const { window: domWin } = parseHTML("<html><body></body></html>");
  domWin.document.oninput = null;
  const prevWin = globalThis.window;
  const prevDoc = globalThis.document;
  const prevNav = globalThis.navigator;
  const prevRO = globalThis.ResizeObserver;
  const prevIO = globalThis.IntersectionObserver;
  const prevWS = globalThis.WebSocket;
  const prevRaf = globalThis.requestAnimationFrame;
  const prevCaf = globalThis.cancelAnimationFrame;
  const prevLS = globalThis.localStorage;

  globalThis.window = domWin;
  globalThis.document = domWin.document;
  const { act, createElement } = await import("react");
  const { createRoot } = await import("react-dom/client");
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
  Object.defineProperty(domWin.document, "visibilityState", { value: "visible", configurable: true });
  Object.defineProperty(globalThis, "navigator", {
    value: { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getVideoTracks: () => [] }) } },
    configurable: true,
  });
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  globalThis.ResizeObserver = class { observe() {} disconnect() {} };
  globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
  globalThis.WebSocket = { OPEN: 1 };
  const rafQueue = [];
  globalThis.requestAnimationFrame = (fn) => { rafQueue.push(fn); return rafQueue.length; };
  globalThis.cancelAnimationFrame = () => {};

  const shortcutCalls = [];
  const wsSent = [];
  let currentFrame = [100, 40, 400, 300];
  let changedTopicHandler = null;
  domWin.addEventListener("op:ws-message", () => {});
  // Route changes topic notifications via op:ws-message ("changed")
  domWin.openprogramDesktop = {
    isDesktop: true,
    platform: "darwin",
    windowId: "main",
    embeddedWindow: {
      host: async () => mac,
      captureSource: async () => "window:77:0",
      setCount: () => {},
      setShortcutCapture: (active) => shortcutCalls.push(active),
      onRelease: () => () => {},
      released: () => {},
      onHostChanged: () => () => {},
    },
  };

  const fakeSocket = new EventTarget();
  fakeSocket.readyState = 1;
  fakeSocket.send = (raw) => {
    const msg = JSON.parse(raw);
    wsSent.push(msg);
    if (msg.request_id) {
      const reply = msg.action === "embedded_window_detach"
        ? { request_id: msg.request_id, action: msg.action, status: "ok" }
        : {
            request_id: msg.request_id,
            action: msg.action,
            status: "ok",
            window: { id: msg.window_id, pid: 42, open: true, mode: "stream", app: "Calculator", title: "Calculator", frame: currentFrame, input: true, follows: true },
          };
      queueMicrotask(() => {
        fakeSocket.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "embedded_window", data: reply }) }));
      });
    }
    if (msg.action === "watch_changes") changedTopicHandler = true;
  };
  embedded.setSocket(fakeSocket);

  const hostA = domWin.document.createElement("div");
  const hostB = domWin.document.createElement("div");
  domWin.document.body.append(hostA, hostB);
  const rootA = createRoot(hostA);
  const rootB = createRoot(hostB);
  try {
    await act(async () => {
      rootA.render(createElement(embedded.LiveWindowView, { windowId: 77, app: "Calculator", place: true, onProblem: () => {} }));
      rootB.render(createElement(embedded.LiveWindowView, { windowId: 78, app: "Calculator", place: true, onProblem: () => {} }));
      await new Promise((r) => setTimeout(r, 20));
    });
    const attaches = wsSent.filter((m) => m.action === "embedded_window_attach");
    assert.equal(attaches.length, 2);
    assert.notEqual(attaches[0].holder, attaches[1].holder, "two mounted LiveWindowViews never collide on holder ID");
    assert.match(attaches[0].holder, /^tab:[0-9a-f-]{36}$/i);

    const box = hostA.querySelector("[data-live-window='tab']");
    box.getBoundingClientRect = () => ({ left: 0, top: 0, width: 600, height: 400, right: 600, bottom: 400 });

    // Self-resize of embedded app (e.g. Calculator Basic 200x150 inside 600x400 tab) while place:true:
    currentFrame = [100, 40, 200, 150];
    await act(async () => {
      embedded.dispatchChanged("embedded_windows", ["77"]);
      while (rafQueue.length) rafQueue.shift()();
      await new Promise((r) => setTimeout(r, 20));
    });
    const video = hostA.querySelector("video");
    assert.equal(video.style.width, `${200 / 1.25}px`, "place:true updates video width when embedded window self-resizes");

    // Out-of-bounds gutter click (clientX = 250 -> 250 * 1.25 = 312.5 > 200) must be ignored:
    wsSent.length = 0;
    await act(async () => {
      const gutterDown = new domWin.Event("pointerdown", { bubbles: true, cancelable: true });
      Object.assign(gutterDown, { clientX: 250, clientY: 20, button: 0, detail: 1, pointerId: 1 });
      box.dispatchEvent(gutterDown);
      while (rafQueue.length) rafQueue.shift()();
    });
    assert.deepEqual(
      wsSent.filter((m) => m.action === "embedded_window_input" && m.window_id === 77),
      [],
      "clicking empty tab gutter outside constrained window frame sends no pointer events",
    );

    const textarea = hostA.querySelector("textarea");
    assert.ok(textarea, "typing textarea is rendered");

    // Focus -> keydown KeyA -> blur synthesizes keyup and resets shortcut capture:
    await act(async () => {
      textarea.dispatchEvent(new domWin.Event("focusin", { bubbles: true }));
    });
    assert.deepEqual(shortcutCalls, [true]);

    await act(async () => {
      const kd = new domWin.Event("keydown", { bubbles: true, cancelable: true });
      Object.assign(kd, { code: "KeyA", key: "a", keyCode: 65, shiftKey: false, ctrlKey: false, altKey: false, metaKey: false });
      textarea.dispatchEvent(kd);
      textarea.dispatchEvent(new domWin.Event("focusout", { bubbles: true }));
      while (rafQueue.length) rafQueue.shift()();
    });
    assert.deepEqual(shortcutCalls, [true, false], "blur resets shortcut capture");
    const inputs = wsSent.filter((m) => m.action === "embedded_window_input" && m.window_id === 77).flatMap((m) => m.events);
    assert.ok(inputs.some((e) => e.type === "key" && e.code === "KeyA" && e.down === true));
    assert.ok(inputs.some((e) => e.type === "key" && e.code === "KeyA" && e.down === false), "blur synthesizes keyup for held keys");
    const problems = [];
    await act(async () => {
      rootB.render(createElement(embedded.LiveWindowView, {
        windowId: 78, app: "Calculator", pid: 41, place: false,
        onProblem: problem => problems.push(problem.kind),
      }));
    });
    assert.deepEqual(problems, ["replaced"], "the same app restarted with another PID");
    void changedTopicHandler;
  } finally {
    await act(async () => {
      rootA.unmount();
      rootB.unmount();
    });
    hostA.remove();
    hostB.remove();
    globalThis.window = prevWin;
    globalThis.document = prevDoc;
    if (prevNav === undefined) delete globalThis.navigator;
    else Object.defineProperty(globalThis, "navigator", { value: prevNav, configurable: true });
    globalThis.ResizeObserver = prevRO;
    globalThis.IntersectionObserver = prevIO;
    globalThis.WebSocket = prevWS;
    globalThis.requestAnimationFrame = prevRaf;
    globalThis.cancelAnimationFrame = prevCaf;
    if (prevLS === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevLS;
  }
});

test("modifiers and wheel units", () => {
  assert.deepEqual(embedded.heldModifiers({ shiftKey: true, ctrlKey: false, altKey: true, metaKey: true }), ["shift", "alt", "meta"]);
  assert.deepEqual(embedded.wheelPixels({ deltaX: 0, deltaY: 3, deltaMode: 1 }), { dx: 0, dy: 48 });
  assert.deepEqual(embedded.wheelPixels({ deltaX: 2, deltaY: 1, deltaMode: 2 }, 500), { dx: 1000, dy: 500 });
});

test("input goes out once a frame, moves and wheel turns folded, in order", () => {
  const sent = [];
  const frames = [];
  globalThis.WebSocket = { OPEN: 1 };
  globalThis.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
  globalThis.cancelAnimationFrame = () => {};
  embedded.setSocket({ readyState: 1, send: (data) => sent.push(JSON.parse(data)) });
  const queue = embedded.inputQueue(42);
  queue.push({ type: "move", x: 1, y: 1, buttons: 0 });
  queue.push({ type: "move", x: 2, y: 2, buttons: 0 });
  queue.push({ type: "down", x: 2, y: 2, button: 0 });
  queue.push({ type: "move", x: 3, y: 3, buttons: 1 });
  queue.push({ type: "wheel", x: 3, y: 3, dx: 0, dy: 5 });
  queue.push({ type: "wheel", x: 3, y: 3, dx: 1, dy: 7 });
  assert.equal(frames.length, 1, "one frame scheduled for the burst");
  frames[0]();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].action, "embedded_window_input");
  assert.equal(sent[0].window_id, 42);
  assert.deepEqual(sent[0].events.map((event) => event.type), ["move", "down", "move", "wheel"]);
  assert.equal(sent[0].events[0].x, 2, "the later move replaces the earlier one");
  assert.deepEqual([sent[0].events[3].dx, sent[0].events[3].dy], [1, 12], "wheel turns add up");
  queue.push({ type: "key", code: "KeyA", down: true });
  queue.dispose();
  assert.equal(sent.length, 2, "what is left goes out when the tab closes");
});

test("changes asked for within a frame run once, in that frame", () => {
  const frames = new Map();
  let next = 0;
  let runs = 0;
  const soon = embedded.frameCoalesced(() => { runs += 1; }, {
    request: (fn) => { frames.set(++next, fn); return next; },
    cancel: (id) => frames.delete(id),
  });
  soon.schedule();
  soon.schedule();
  soon.schedule();
  assert.equal(frames.size, 1);
  frames.get(1)();
  frames.delete(1);
  assert.equal(runs, 1);
  soon.schedule();
  soon.cancel();
  assert.equal(frames.size, 0, "a closed view runs nothing later");
  assert.equal(runs, 1);
});

function followFakes() {
  const handlers = new Map();
  const timers = new Map();
  let id = 0;
  return {
    handlers, timers,
    deps: {
      onChanged: (topic, handler) => { handlers.set(topic, handler); return () => handlers.delete(topic); },
      setInterval: (fn, ms) => { timers.set(++id, { fn, ms }); return id; },
      clearInterval: (timer) => timers.delete(timer),
    },
  };
}

test("a followed window is read again on the Worker's word for it, with no timer", () => {
  const fakes = followFakes();
  let reads = 0;
  const stop = embedded.followWindow(7, true, () => { reads += 1; }, fakes.deps);
  assert.equal(fakes.timers.size, 0);
  const changed = fakes.handlers.get(embedded.WINDOW_CHANGED_TOPIC);
  changed(["8"]);
  assert.equal(reads, 0, "another window's change is not this one's");
  changed(["8", "7"]);
  changed(null);
  assert.equal(reads, 2, "its own change, and a reconnect that may have lost one");
  stop();
  assert.equal(fakes.handlers.size, 0);
});

test("a window nothing announces is looked at on a timer only while the view is open", () => {
  const fakes = followFakes();
  let reads = 0;
  const stop = embedded.followWindow(7, false, () => { reads += 1; }, fakes.deps);
  assert.equal(fakes.handlers.size, 0);
  const [timer] = fakes.timers.values();
  assert.equal(timer.ms, embedded.UNFOLLOWED_LOOK_MS);
  timer.fn();
  assert.equal(reads, 1);
  stop();
  assert.equal(fakes.timers.size, 0);
});
