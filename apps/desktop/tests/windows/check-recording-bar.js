// The recording bar's window: which window stays, what is recorded while it is
// open, and what the asking window hears when it closes.
"use strict";
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const path = require("node:path");
const { createRecordingBar } = require("../../main/windows/recording-bar");

const ID = "abcdef12";

function setup({ withPages = true } = {}) {
  const handlers = new Map();
  const listeners = new Map();
  const said = [];
  const bars = [];
  const owner = { calls: [], minimized: false, isDestroyed: () => false, isMinimized: () => owner.minimized,
    minimize() { owner.minimized = true; }, restore() { owner.minimized = false; owner.calls.push("restore"); },
    show() {}, focus() { owner.calls.push("focus"); }, getBounds: () => ({ x: 100, y: 50, width: 1200, height: 800 }) };
  const sender = { isDestroyed: () => false, getZoomFactor: () => 1, send: (channel, result) => said.push([channel, result]) };
  const other = { calls: [], isDestroyed: () => false, isMinimized: () => false, show() {}, focus() { other.calls.push("focus"); },
    webContents: { isDestroyed: () => false, send: (channel, result) => said.push(["other window", channel, result]) } };
  class BrowserWindow extends EventEmitter {
    constructor(options) { super(); Object.assign(this, { options, webContents: { bar: true, sent: [], send(channel) { this.sent.push(channel); } }, closed: false }); bars.push(this); }
    static fromWebContents() { return owner; }
    static getAllWindows() { return [...bars, other]; }
    isDestroyed() { return this.closed; }
    setAlwaysOnTop() {}
    showInactive() {}
    loadURL(url) { this.url = url; return Promise.resolve(); }
    close() { this.closed = true; this.emit("closed"); }
  }
  const pages = { calls: [], start: (id) => pages.calls.push(["start", id]), stop: () => pages.calls.push(["stop"]), flush: async () => { pages.calls.push(["flush"]); } };
  createRecordingBar({
    BrowserWindow, path, uiOrigin: () => "http://127.0.0.1:1", pages: withPages ? pages : null,
    ipcMain: { handle: (channel, run) => handlers.set(channel, run), on: (channel, run) => listeners.set(channel, run) },
    screen: { getDisplayMatching: () => ({ workArea: { x: 0, y: 0, width: 1920, height: 1040 } }), getPrimaryDisplay: () => null },
  });
  return { open: (options) => handlers.get("recording:open-bar")({ sender }, { id: ID, ...options }), handlers, listeners, sender, said, bars, owner, pages };
}

(async () => {
  const web = setup();
  assert.equal(await web.open({ browser: true }), true);
  const [bar] = web.bars;
  bar.emit("ready-to-show");
  assert.equal(web.owner.minimized, false, "the App's browser is in the window that asked");
  assert.deepEqual(web.pages.calls, [["start", ID]]);
  assert.match(bar.url, /recording-bar\?.*browser=1/);
  assert.ok(bar.options.y > 700 && bar.options.y + bar.options.height <= 1040, "at the lower edge, clear of the toolbar");
  assert.equal(await web.open({ browser: true }), false, "one bar at a time");
  assert.equal(await web.handlers.get("recording:bar-open")({ sender: web.sender }), true);
  await web.handlers.get("recording:flush")({ sender: web.sender });
  assert.equal(web.pages.calls.length, 1, "only the bar's own page ends it");
  await web.handlers.get("recording:flush")({ sender: bar.webContents });
  web.listeners.get("recording:finish")({ sender: bar.webContents }, { id: ID, summary: { steps: 2 } });
  assert.deepEqual(web.pages.calls, [["start", ID], ["flush"], ["stop"]]);
  assert.deepEqual(web.said, [["recording:finished", { id: ID, summary: { steps: 2 } }]], "heard once");
  assert.equal(await web.handlers.get("recording:bar-open")({ sender: web.sender }), false);

  const crashed = setup();
  await crashed.open({ browser: true });
  crashed.bars[0].close();
  assert.deepEqual(crashed.pages.calls.at(-1), ["stop"], "nothing is recorded without the bar");
  assert.equal(crashed.said[0][1].error, "The recording bar closed.");

  const closed = setup();
  assert.equal(await closed.handlers.get("recording:ask-stop")({ sender: closed.sender }), false, "there is no bar to ask");
  await closed.open({ browser: true });
  assert.equal(await closed.handlers.get("recording:ask-stop")({ sender: closed.sender }), true);
  assert.deepEqual(closed.bars[0].webContents.sent, ["recording:stop-asked"], "the App can stop it without the bar");
  closed.sender.isDestroyed = () => true;
  closed.listeners.get("recording:finish")({ sender: closed.bars[0].webContents }, { id: ID, summary: { steps: 1 } });
  assert.deepEqual(closed.said, [["other window", "recording:finished", { id: ID, summary: { steps: 1 } }]],
    "a window that was closed meanwhile loses no recording");

  const screen = setup();
  await screen.open({});
  screen.bars[0].emit("ready-to-show");
  assert.equal(screen.owner.minimized, true, "work in other programs has the screen");
  assert.ok(!screen.pages.calls.some(([call]) => call === "start"));
  assert.ok(screen.bars[0].options.y < 50);

  assert.equal(await setup({ withPages: false }).open({ browser: true }), false);
  console.log("recording bar: window, recorder and result OK");
})().catch((error) => { console.error(error); process.exit(1); });
