import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";
import { parseHTML } from "linkedom";

import { scratchDir } from "../../../scratch-dir.mjs";

const web = dirname(fileURLToPath(new URL("../../../../package.json", import.meta.url)));
const dir = scratchDir(web, "send-scroll-stage");
const output = join(dir, "hook.mjs");
await build({
  absWorkingDir: web,
  stdin: {
    contents: `export { useChatAreaStick } from "./components/chat/messages/list/use-chat-area-stick.ts";
export { noteTakeLatest } from "./lib/chat/history/chat-scroll.ts";`,
    resolveDir: web,
    loader: "ts",
  },
  outfile: output,
  bundle: true,
  packages: "external",
  platform: "node",
  format: "esm",
  jsx: "automatic",
  plugins: [
    {
      name: "services",
      setup(b) {
        b.onResolve({ filter: /^@\// }, (a) => (a.path.endsWith("/chat-scroll") ? null : { path: a.path, namespace: "service" }));
        b.onLoad({ filter: /.*/, namespace: "service" }, (a) => ({
          contents: a.path.includes("session-store")
            ? "export const useSessionStore = f => f(globalThis.chatState);"
            : a.path.includes("session-history-loader")
              ? "export const loadSessionHistoryWindow = (...args) => globalThis.loadLatest(...args);"
              : a.path.includes("session-history")
                ? "export const useSessionHistory = Object.assign(f => f(globalThis.historyState), { getState: () => globalThis.historyState });"
                : a.path.includes("history-viewport")
                  ? "export const setFollowLock = () => {};"
                  : "export const typesetMath = () => {};",
        }));
      },
    },
  ],
});

const parsed = parseHTML(
  '<html><body><div id="root"></div><div id="area"><div id="messages"><div class="message user" id="u1"></div><div data-turn-stage="" style="height:0px"></div></div></div></body></html>',
);
globalThis.HTMLElement = parsed.window.HTMLElement;
globalThis.window = parsed.window;
globalThis.document = parsed.document;
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.matchMedia = () => ({ matches: true }); // reduced motion places synchronously in unit tests
let padBottom = 160;
globalThis.getComputedStyle = () => ({ paddingBottom: `${padBottom}px`, getPropertyValue: () => `${padBottom}px` });
let resize;
globalThis.ResizeObserver = class {
  constructor(cb) { resize = cb; }
  observe() {}
  disconnect() {}
};
globalThis.chatState = { currentSessionId: "s1", welcomeVisible: false };
globalThis.historyState = { pages: {} };

const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { useChatAreaStick, noteTakeLatest } = await import(pathToFileURL(output));

const area = document.querySelector("#area");
const column = document.querySelector("#messages");
const userRow = document.querySelector("#u1");
const stage = document.querySelector("[data-turn-stage]");

let baseContentHeight = 1400; // everything above [data-turn-stage]
let userTopInArea = 1200; // where the just-sent user bubble sits in scroll coords
let top = 0;
let client = 700;

const stageH = () => parseFloat(stage.style.height) || 0;
const held = () => parseFloat(column.style.getPropertyValue("--composer-hold")) || 0;
const effectivePad = () => Math.max(padBottom, held());
Object.defineProperties(area, {
  scrollHeight: { get: () => baseContentHeight + stageH() + effectivePad() },
  clientHeight: { get: () => client },
  scrollTop: {
    get: () => top,
    set: (v) => {
      top = Math.max(0, Math.min(v, baseContentHeight + stageH() + effectivePad() - client));
    },
  },
});
area.getBoundingClientRect = () => ({ top: 0, bottom: client, left: 0, right: 800, width: 800, height: client });
userRow.getBoundingClientRect = () => ({ top: userTopInArea - top, bottom: userTopInArea - top + 44, left: 0, right: 800, width: 800, height: 44 });
stage.getBoundingClientRect = () => ({ top: baseContentHeight - top, bottom: baseContentHeight - top + stageH(), left: 0, right: 800, width: 800, height: stageH() });

const options = { sessionId: "s1", areaRef: { current: area }, columnRef: { current: column } };
let stick;
function View({ id, seed = "seed" }) {
  options.sessionId = id;
  stick = useChatAreaStick(id, seed, true, options);
  return null;
}

const wheel = (deltaY) => Object.assign(new window.Event("wheel"), { deltaY });

test("sending within 600ms after scrolling up resets reader lockout, stages the new user bubble near the top, and shrinks stage as reply streams", async () => {
  const root = createRoot(document.querySelector("#root"));
  baseContentHeight = 1400;
  userTopInArea = 1350; // 50px user message at end
  padBottom = 160;
  client = 700;
  top = 0;
  await act(async () => root.render(createElement(View, { id: "s1" })));
  assert.equal(stageH(), 0, "initial open leaves stage collapsed");

  // User scrolls up into history right before sending (within 600ms READER_INPUT_MS)
  await act(async () => {
    area.dispatchEvent(wheel(-200));
    top = 200;
    area.dispatchEvent(new window.Event("scroll"));
  });
  assert.equal(stick.detached, true);

  // User sends a new message: must NOT be blocked by the 600ms wheel timer!
  await act(async () => {
    noteTakeLatest({ sessionId: "s1", scrollerKey: "s1", turnSeed: "pending_1", reason: "send" });
  });
  // Usable viewport = 700 - 160 - 16 = 524; turnHeight = 1400 - 1350 = 50 -> stage = 474px
  assert.equal(stageH(), 474, "turn stage reserves room below the newly sent user bubble");
  // scrollHeight = 1400 + 474 + 160 = 2034 -> latestScrollTop = 1334 = userTop (1350) - 16px top margin!
  assert.equal(top, 1334, "newly sent user bubble lands 16px from top of viewport");
  assert.equal(stick.detached, false);
  assert.equal(stick.showJump, false);

  // Clearing a multi-line draft shrinks composer right after send: must NOT set --composer-hold!
  await act(async () => {
    document.body.dispatchEvent(new window.Event("composer-reserve-shrink", { bubbles: true }));
  });
  assert.equal(column.style.getPropertyValue("--composer-hold"), "", "send stage is never trapped by composer-reserve-shrink");

  // Assistant streams 200px of reply: stage shrinks by 200px so user bubble stays steady at top
  baseContentHeight = 1600;
  await act(async () => resize([{ target: column, contentRect: { width: 600, height: 1600 } }]));
  assert.equal(stageH(), 274, "stage shrinks 1:1 as reply grows");
  assert.equal(top, 1334, "user bubble stays anchored at 16px top margin without jumping");

  // Assistant reply grows past one viewport: stage hits 0 and hands off to normal bottom-follow
  baseContentHeight = 2000;
  await act(async () => resize([{ target: column, contentRect: { width: 600, height: 2000 } }]));
  assert.equal(stageH(), 0, "stage reaches 0 once reply fills the viewport");
  assert.equal(top, 2000 + 160 - 700, "seamlessly follows the bottom once reply exceeds viewport");

  // Switching to another session resets any stage height cleanly
  await act(async () => root.render(createElement(View, { id: "s2" })));
  assert.equal(stageH(), 0);
  await act(async () => root.unmount());
});

test("background older-page prefetch on the latest window never blocks send scroll or Jump", async () => {
  const root = createRoot(document.querySelector("#root"));
  baseContentHeight = 1400;
  userTopInArea = 1350;
  padBottom = 160;
  client = 700;
  top = 0;
  globalThis.historyState = {
    pages: { s_older: { loading: true, loadingDirection: "older", after: null } },
  };
  await act(async () => root.render(createElement(View, { id: "s_older" })));
  await act(async () => {
    area.dispatchEvent(wheel(-250));
    top = 180;
    area.dispatchEvent(new window.Event("scroll"));
  });
  assert.equal(stick.detached, true);

  await act(async () => {
    noteTakeLatest({ sessionId: "s_older", scrollerKey: "s_older", turnSeed: "pending_older", reason: "send" });
  });
  assert.equal(stageH(), 474, "older-page prefetch does not block staging the newly sent bubble");
  assert.equal(top, 1334, "sends glide immediately even while an older history page is loading");
  assert.equal(stick.detached, false);
  globalThis.historyState = { pages: {} };
  await act(async () => root.unmount());
});

test("reserve-only resizes preserve reading position except while a send or jump owns it", async t => {
  const root = createRoot(document.querySelector("#root"));
  t.after(() => act(async () => root.unmount()));
  const id = "reserve";
  baseContentHeight = 1400;
  userTopInArea = 1350;
  padBottom = 160;
  client = 700;
  top = 0;
  await act(async () => root.render(createElement(View, { id })));
  const reserve = async padding => {
    padBottom = padding;
    area.scrollTop = top; // Browser clamp after the padding shrinks.
    const height = baseContentHeight + stageH();
    await act(async () => resize([{ target: column, contentRect: { width: 600, height } }]));
  };
  const send = async turnSeed => act(async () => {
    noteTakeLatest({ sessionId: id, scrollerKey: id, turnSeed, reason: "send" });
  });

  await reserve(160);
  baseContentHeight = 1500;
  await reserve(160);
  assert.equal(top, 960, "changed content follows the bottom");
  await act(async () => resize([{ target: area }]));
  baseContentHeight = 1400;
  await act(async () => resize([{ target: area }]));
  assert.equal(top, 860, "a viewport report alone cannot establish a padding-only change");
  await reserve(160);
  await reserve(90);
  assert.equal(top, 860, "normal reading keeps the same rows after composer collapse");
  assert.equal(held(), 160);
  // A long first reply needs no stage, but its first resize still follows.
  userTopInArea = 500;
  await send("first");
  assert.equal(stageH(), 0);
  assert.equal(held(), 0);
  await reserve(160);
  assert.equal(top, 860, "pending send follows even when only padding changes");

  userTopInArea = 1350;
  await send("second");
  await reserve(160); // Deliver the initial resize before a reserve-only change.
  assert.equal(stageH(), 474);
  await reserve(90);
  assert.equal(stageH(), 544, "an active turn absorbs the shorter composer in its stage");
  assert.equal(top, 1334);
  assert.equal(held(), 0);

  await act(async () => {
    area.dispatchEvent(wheel(-100));
    top = area.scrollHeight - client - 30;
    area.dispatchEvent(new window.Event("scroll"));
  });
  const motion = globalThis.matchMedia;
  const request = globalThis.requestAnimationFrame;
  const cancel = globalThis.cancelAnimationFrame;
  let pending;
  globalThis.matchMedia = () => ({ matches: false });
  globalThis.requestAnimationFrame = callback => { pending = callback; return 1; };
  globalThis.cancelAnimationFrame = () => { pending = null; };
  try {
    await reserve(90);
    await act(async () => stick.jumpToLatest());
    assert.equal(typeof pending, "function");
    await reserve(20);
    assert.equal(top, area.scrollHeight - client, "a jump follows the browser clamp until its next animation frame");
    assert.equal(held(), 0, "a jump cannot acquire a hold before its next animation frame");
    await act(async () => area.dispatchEvent(wheel(-100)));
    assert.equal(pending, null);
    client = 0;
    top = 0;
    await reserve(90);
    assert.equal(held(), 0, "a hidden viewport never locks the composer reserve");
  } finally {
    globalThis.matchMedia = motion;
    globalThis.requestAnimationFrame = request;
    globalThis.cancelAnimationFrame = cancel;
  }
});

test("all send entry points mark noteTakeLatest with reason: send and render [data-turn-stage]", () => {
  const sendMsg = readFileSync(join(web, "components/chat/composer/submit/send-chat-message.ts"), "utf8");
  assert.match(sendMsg, /noteTakeLatest\(\{[\s\S]*?reason:\s*"send"/);
  const submit = readFileSync(join(web, "components/chat/composer/submit/use-chat-submit.ts"), "utf8");
  const matches = [...submit.matchAll(/noteTakeLatest\(\{[\s\S]*?reason:\s*"send"/g)];
  assert.ok(matches.length >= 4, `expected >= 4 send noteTakeLatest sites in use-chat-submit.ts, got ${matches.length}`);
  assert.match(readFileSync(join(web, "components/chat/messages/list/message-list.tsx"), "utf8"), /data-turn-stage=""/);
  assert.match(readFileSync(join(web, "components/chat/pane/peer-session-pane.tsx"), "utf8"), /data-turn-stage=""/);
});
