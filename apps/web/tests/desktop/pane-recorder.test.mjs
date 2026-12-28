import assert from "node:assert/strict";
import test from "node:test";

const timers = [];
globalThis.window = {
  innerWidth: 1512, innerHeight: 848, devicePixelRatio: 2,
  setTimeout: (fn, ms) => { timers.push([fn, ms]); return timers.length; },
  clearTimeout() {}, setInterval() { return 0; }, clearInterval() {},
};

const { choosePane, handleRecordCommand, visiblePanes } = await import("../../lib/desktop/recording/pane-recorder.ts");

const element = (dataset, width = 800, height = 600) => ({ dataset, offsetWidth: width, offsetHeight: height });
const tabs = [
  { id: "t-chat", kind: "session", title: "Plan", sessionId: "s1" },
  { id: "t-file", kind: "file", title: "notes.md" },
  { id: "t-web", kind: "web", title: "example.com" },
  { id: "t-hidden", kind: "builtin", title: "Settings" },
];
const root = {
  querySelectorAll: () => [
    element({ centerTabId: "t-chat" }),
    element({ filePaneId: "t-file" }, 400, 600),
    element({ centerTabId: "t-web" }),
    element({ centerTabId: "t-hidden" }, 0, 0),
    element({ centerTabId: "t-unknown" }),
    element({ centerTabId: "t-chat" }),
  ],
};
const size = { width: 1512, height: 848 };

test("the panes on screen are the tabs shown, once each", () => {
  const panes = visiblePanes(tabs, root);
  assert.deepEqual(panes.map(({ id, kind, title, width, height }) => ({ id, kind, title, width, height })), [
    { id: "t-chat", kind: "conversation", title: "Plan", width: 800, height: 600 },
    { id: "t-file", kind: "file", title: "notes.md", width: 400, height: 600 },
    { id: "t-web", kind: "web", title: "example.com", width: 800, height: 600 },
  ]);
});

test("a pane is named by id, as this conversation's own, as a web tab, or as the whole window", () => {
  const panes = visiblePanes(tabs, root);
  assert.equal(choosePane("t-file", "s1", panes, size).pane.id, "t-file");
  assert.equal(choosePane("conversation", "s1", panes, size).pane.id, "t-chat");
  assert.deepEqual(choosePane("window", "s9", panes, size).pane, { id: "window", kind: "window", title: "", width: 1512, height: 848, element: null });
  assert.equal(choosePane("conversation", "s9", panes, size).reason_code, "conversation_not_shown");
  assert.equal(choosePane("nope", "s1", panes, size).reason_code, "unknown_pane");
  assert.equal(choosePane(undefined, "s1", panes, size).reason_code, "unknown_pane");
  assert.equal(choosePane("t-web", "s1", panes, size).pane.id, "t-web");
  assert.equal(choosePane("t-web", "s1", panes, size).pane.kind, "web");
});

test("sidebars, right-sidebar panels, and secondary rails are listed as recordable panes", () => {
  const sidebarRoot = {
    querySelectorAll: () => [
      { id: "sidebar", classList: { contains: () => false }, dataset: {}, offsetWidth: 240, offsetHeight: 848, getAttribute: () => "Navigation" },
      { id: "", classList: { contains: (c) => c === "right-sidebar" }, dataset: {}, offsetWidth: 320, offsetHeight: 848, getAttribute: () => null },
      { id: "", classList: { contains: (c) => c === "right-view" }, dataset: { view: "files" }, offsetWidth: 320, offsetHeight: 700, getAttribute: () => null },
      { id: "", classList: { contains: (c) => c === "right-view" }, dataset: { view: "running" }, offsetWidth: 0, offsetHeight: 0, getAttribute: () => null },
      { id: "", classList: { contains: () => false }, className: "secondary-rail_rail__abc", dataset: {}, offsetWidth: 220, offsetHeight: 848, getAttribute: () => "Settings" },
    ],
  };
  const panes = visiblePanes([], sidebarRoot);
  assert.deepEqual(panes.map(({ id, kind, title, width, height }) => ({ id, kind, title, width, height })), [
    { id: "sidebar-left", kind: "sidebar", title: "Navigation", width: 240, height: 848 },
    { id: "sidebar-right", kind: "sidebar", title: "Right sidebar", width: 320, height: 848 },
    { id: "sidebar-right:files", kind: "panel", title: "Files", width: 320, height: 700 },
    { id: "secondary-rail", kind: "sidebar", title: "Settings", width: 220, height: 848 },
  ]);
  assert.equal(choosePane("sidebar-left", "s1", panes, size).pane.id, "sidebar-left");
  assert.equal(choosePane("sidebar-right:files", "s1", panes, size).pane.id, "sidebar-right:files");
  assert.equal(choosePane("secondary-rail", "s1", panes, size).pane.id, "secondary-rail");
});

test("a web tab whose native frame is unavailable fails cleanly with web_tab_unavailable", async () => {
  globalThis.document = root;
  const origMediaRecorder = globalThis.MediaRecorder;
  globalThis.MediaRecorder = { isTypeSupported: () => true };
  try {
    const replies = [];
    const bridge = {
      windowId: "main",
      paneRecording: {
        arm: async (tabId) => {
          assert.equal(tabId, "t-web");
          return false;
        },
        open: async () => false,
        write: async () => false,
        close: async () => null,
      },
    };
    timers.length = 0;
    handleRecordCommand(
      bridge,
      { op: "record_start", session_id: "s1", pane: "t-web", path: "/x.mp4", max_duration: 5 },
      tabs,
      r => replies.push(r),
    );
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(replies[0].ok, false);
    assert.equal(replies[0].reason_code, "web_tab_unavailable");
  } finally {
    globalThis.MediaRecorder = origMediaRecorder;
  }
});

test("the window that shows the conversation answers at once, the main window after it, others never", async () => {
  globalThis.document = root;
  const replies = [];
  timers.length = 0;
  handleRecordCommand({ windowId: "w2" }, { op: "record_panes", session_id: "s9" }, tabs, r => replies.push(r));
  assert.equal(timers.length, 0, "a window that neither shows it nor is main stays silent");

  handleRecordCommand({ windowId: "w2" }, { op: "record_panes", session_id: "s1" }, tabs, r => replies.push(r));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(replies.length, 1);
  assert.equal(replies[0].ok, true);
  assert.equal(replies[0].panes.length, 3);

  handleRecordCommand({ windowId: "main" }, { op: "record_stop", session_id: "s9" }, tabs, r => replies.push(r));
  assert.equal(timers.length, 1);
  assert.equal(timers[0][1], 400);
  timers[0][0]();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(replies[1].reason_code, "not_recording");
});

test("a shell without the recording bridge refuses to start", async () => {
  globalThis.document = root;
  const replies = [];
  handleRecordCommand({ windowId: "main" }, { op: "record_start", session_id: "s1", pane: "conversation", path: "/x.mp4", max_duration: 5 }, tabs, r => replies.push(r));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(replies[0].reason_code, "recording_unavailable");
});
