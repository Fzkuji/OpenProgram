import test from "node:test";
import assert from "node:assert/strict";
import {
  resourceSessionId,
  sessionResourceRows,
  backendResourceRows,
  groupSessionResources,
  resourceDisplayTitle,
  resourceIsUnavailable,
  ingestBrowserResource,
  applyResourceSnapshot,
  beginResourceSnapshotClock,
  followPreviewBinding,
  listedBrowserResources,
  resetBrowserResources,
  getPreviewPreference,
  selectResourcePreview,
  previewResource,
  followCurrentBranch,
  followNativeWindow,
  hideResourcePreview,
  showResourcePreview,
  togglePreviewExpanded,
  latestFollowTarget,
  requestResourceControl,
  recoverSessionResources,
  sessionResourceView,
  resourcePages,
  setBrowserConnection,
  optimisticallyCloseBrowserResource,
  requestCloseBrowserResource,
  useBrowserResourceStore,
} from "../../../lib/chat/resources/session-resources.ts";

const tabs = [
  { id: "s:a", kind: "session", title: "A", sessionId: "a" },
  { id: "s:b", kind: "session", title: "B", sessionId: "b" },
  { id: "s:d", kind: "session", title: "Draft", sessionId: "draft", draft: true },
  { id: "w:a", kind: "web", title: "A page", agentSessionId: "a", url: "https://a.test" },
  { id: "w:b", kind: "web", title: "B page", agentSessionId: "b", url: "https://b.test" },
  { id: "f:b", kind: "file", title: "Code", diffSessionId: "b", path: "app.py" },
  { id: "b:terminal", kind: "builtin", page: "terminal", title: "" },
  { id: "w:manual", kind: "web", title: "Manual", url: "https://manual.test" },
];

test("active session or owned resource determines scope without stale global session fallback", () => {
  assert.deepEqual(tabs.map(resourceSessionId), ["a", "b", null, "a", "b", "b", null, null]);
  assert.equal(resourceSessionId(undefined), null);
});

test("switching sessions isolates web, file and heterogeneous backend resources", () => {
  const backend = backendResourceRows(["desktop", "machine", "device"].flatMap(kind => ["a", "b"].map(session_id => ({
    id: `${kind}:${session_id}`, source: "usage", session_id, kind, title: kind, target: "target", status: "in_use",
  }))), "a");
  const a = sessionResourceRows(tabs, backend, "a");
  const b = sessionResourceRows(tabs, backend, "b");
  assert.deepEqual(a.map(r => r.kind), ["web", "desktop", "machine", "device"]);
  assert.deepEqual(b.map(r => r.kind), ["web", "desktop", "machine", "device"]);
  assert.ok(a.every(r => r.sessionId === "a"));
  assert.ok(b.every(r => r.sessionId === "b"));
  assert.deepEqual(sessionResourceRows(tabs, backend, null), []);
  assert.deepEqual(sessionResourceRows(tabs, backend, "empty-session"), []);
});

test("authorized descendant scope does not relabel or include another session's resource", () => {
  const item = { id: "r1", session_id: "child", source: "usage", kind: "machine", title: "Builder", target: "image", status: "in_use" };
  const rows = backendResourceRows([item], "parent");
  assert.equal(rows[0].sessionId, "child");
  assert.equal(rows[0].scopeSessionId, "parent");
  assert.deepEqual(sessionResourceRows([], rows, "parent"), []);
  assert.equal(sessionResourceRows([], [...rows, ...rows], "child").length, 1);
});

test("code views and process records never become software resources", () => {
  const legacy = backendResourceRows([{ id: "p", session_id: "b", source: "process", kind: "machine", title: "Code", target: "image", status: "running" }], "b");
  const rows = sessionResourceRows(tabs, legacy, "b");
  assert.deepEqual(rows.map(r => r.kind), ["web"]);
});

function browserItem(overrides = {}) {
  return {
    id: "assoc-a",
    resource_id: "page-a",
    session_id: "a",
    conversation_session_id: "a",
    execution_id: "exec-a",
    branch_id: "br-a",
    branch_name: "Research",
    agent_name: "Research Agent",
    tab_id: "w:a",
    window_id: "main",
    kind: "web",
    title: "Plans overview",
    target: "https://a.test",
    status: "open",
    source: "browser",
    control_state: "active",
    generation: 1,
    sequence: 1,
    ...overrides,
  };
}

test("browser associations keep exact page identity and group by branch not session", () => {
  const backend = backendResourceRows([
    browserItem(),
    browserItem({
      id: "assoc-b", resource_id: "page-a", branch_id: "br-b", branch_name: "Build",
      agent_name: "Build Agent", tab_id: "w:a", sequence: 2,
    }),
    browserItem({
      id: "assoc-c", resource_id: "page-c", branch_id: null, branch_name: null,
      title: "Legacy page", tab_id: "w:legacy", target: "https://legacy.test",
    }),
    { id: "lab-a", session_id: "a", source: "usage", kind: "machine", title: "Lab VM", target: "http://vm.test", status: "in_use" },
  ], "a");
  assert.equal(backend.find(row => row.id === "assoc-a").resourceId, "page-a");
  assert.equal(backend.find(row => row.id === "assoc-b").resourceId, "page-a");
  assert.equal(backend.filter(row => row.resourceId === "page-a").length, 2);
  const rows = sessionResourceRows(tabs, backend, "a");
  assert.equal(rows.filter(row => row.sourceId === "w:a" && row.source === "web").length, 0);
  const groups = groupSessionResources(rows);
  assert.deepEqual(groups.map(group => group.key), ["web", "machine"]);
  assert.ok(groups[0].rows.some(row => row.id === "assoc-c"));
  assert.ok(groups[1].rows.some(row => row.kind === "machine"));
});

test("optimistic close suppresses a late old event but authoritative snapshot restores on failure", () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem({ generation: 4, sequence: 8 }), "a");
  optimisticallyCloseBrowserResource("page-a", 4);
  assert.equal(listedBrowserResources().length, 0);
  ingestBrowserResource(browserItem({ generation: 4, sequence: 9 }), "a");
  assert.equal(listedBrowserResources().length, 0);
  ingestBrowserResource(browserItem({ generation: 4, sequence: 10 }), "a", { origin: "snapshot" });
  assert.equal(listedBrowserResources().length, 1);
});

test("optimistic close timeout accepts live authority when no close receipt arrives", () => {
  resetBrowserResources();
  const now = Date.now;
  let clock = 1000;
  Date.now = () => clock;
  try {
    ingestBrowserResource(browserItem({ generation: 2 }), "a");
    optimisticallyCloseBrowserResource("page-a", 2);
    ingestBrowserResource(browserItem({ id: "stale-close", generation: 2, sequence: 0,
      status: "closed", control_state: "closed" }), "a");
    assert.equal(listedBrowserResources().length, 0);
    clock += 15001;
    ingestBrowserResource(browserItem({ generation: 2, sequence: 2 }), "a");
    assert.equal(listedBrowserResources().length, 1);
  } finally {
    Date.now = now;
  }
});

test("closing by resource id hides the row until the server's closed rows arrive", async () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem({ generation: 2 }), "a");
  optimisticallyCloseBrowserResource("page-a", 2);
  let request;
  const ok = await requestCloseBrowserResource({ conversationSessionId: "a", resourceId: "page-a" }, async (url, init) => {
    request = { url, init };
    return { items: [browserItem({ generation: 2, sequence: 2, status: "closed", control_state: "closed" })] };
  });
  assert.equal(ok, true);
  assert.equal(request.url, "/api/session/a/resources/page-a/close");
  assert.equal(request.init.method, "POST");
  assert.ok(listedBrowserResources().every(row => row.status === "closed"));
  assert.deepEqual(Object.keys(useBrowserResourceStore.getState().optimisticClosed), []);
});

test("a failed close brings the row back at once; an unknown Page stays hidden", async () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem({ generation: 2 }), "a");
  optimisticallyCloseBrowserResource("page-a", 2);
  const failed = await requestCloseBrowserResource({ conversationSessionId: "a", resourceId: "page-a" }, async () => {
    throw Object.assign(new Error("offline"), { status: 503 });
  });
  assert.equal(failed, false);
  assert.equal(listedBrowserResources().filter(row => row.status === "open").length, 1);

  optimisticallyCloseBrowserResource("page-a", 2);
  const gone = await requestCloseBrowserResource({ conversationSessionId: "a", resourceId: "page-a" }, async () => {
    throw Object.assign(new Error("not_found"), { status: 404 });
  });
  assert.equal(gone, true);
  assert.equal(listedBrowserResources().length, 0);
  assert.deepEqual(Object.keys(useBrowserResourceStore.getState().optimisticClosed), []);
});

test("one targeted closed event updates every association for the Page", () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem({ id: "assoc-a", branch_id: "br-a" }), "a");
  ingestBrowserResource(browserItem({ id: "assoc-b", branch_id: "br-b", sequence: 2 }), "a");
  ingestBrowserResource(browserItem({ id: "stale-close", status: "closed", control_state: "closed", sequence: 1 }), "a");
  assert.ok(listedBrowserResources().every(row => row.status === "open"));
  ingestBrowserResource(browserItem({ id: "close", status: "closed", control_state: "closed", sequence: 3 }), "a");
  assert.equal(listedBrowserResources().length, 2);
  assert.ok(listedBrowserResources().every(row => row.status === "closed" && row.controlState === "closed"));
  ingestBrowserResource(browserItem({ id: "successor", generation: 5, sequence: 1 }), "a");
  assert.equal(listedBrowserResources().find(row => row.id === "successor")?.status, "open");
});

test("confirmed close restores hidden associations before marking them closed", () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem({ id: "assoc-a", branch_id: "br-a", sequence: 4 }), "a");
  ingestBrowserResource(browserItem({ id: "assoc-b", branch_id: "br-b", sequence: 5 }), "a");
  optimisticallyCloseBrowserResource("page-a", 4);
  ingestBrowserResource(browserItem({ id: "close", generation: 4, sequence: 6,
    status: "closed", control_state: "closed" }), "a");
  assert.equal(listedBrowserResources().length, 2);
  assert.ok(listedBrowserResources().every(row => row.status === "closed"));
});

test("parent Resources keep authorized child-owned browser Pages", () => {
  resetBrowserResources();
  ingestBrowserResource({
    id: "assoc-child",
    resource_id: "page-child",
    session_id: "child",
    conversation_session_id: "parent",
    execution_id: "exec-child",
    branch_id: "br-parent",
    branch_name: "Research",
    agent_name: "Child Agent",
    tab_id: "w:child",
    kind: "web",
    title: "Child page",
    target: "https://child.test",
    status: "open",
    source: "browser",
    control_state: "active",
    generation: 1,
    sequence: 1,
  }, "parent");
  const listed = sessionResourceRows([], listedBrowserResources(), "parent");
  assert.equal(listed.length, 1);
  assert.equal(listed[0].sessionId, "child");
  assert.equal(listed[0].conversationSessionId, "parent");
  assert.equal(groupSessionResources(listed)[0].key, "web");
});

test("a Page used on several branches is listed once, as the viewed branch's row", () => {
  const page = (branchId, sequence) => ({
    id: `browser:page-a:${branchId || "unassigned"}`, resourceId: "page-a", source: "browser", kind: "web",
    title: "Doc", target: "", status: "restore_failed", branchId, sequence,
  });
  const rows = [page("b1", 9), page("b2", 3), page(null, 1), {
    id: "browser:page-b:b1", resourceId: "page-b", source: "browser", kind: "web",
    title: "Other", target: "", status: "open", branchId: "b1", sequence: 1,
  }];
  const viewed = groupSessionResources(rows, "b2")[0].rows;
  assert.deepEqual(viewed.map(row => row.id), ["browser:page-a:b2", "browser:page-b:b1"]);
  const unviewed = groupSessionResources(rows, "elsewhere")[0].rows;
  assert.deepEqual(unviewed.map(row => row.id), ["browser:page-a:b1", "browser:page-b:b1"]);
});

test("a web row shows a real page title when the captured one is blank or a URL", () => {
  const row = { id: "r", source: "browser", kind: "web", title: "", target: "", status: "open" };
  assert.equal(resourceDisplayTitle(row, { title: "AML @ CityU", url: "https://doc.example/s" }), "AML @ CityU");
  assert.equal(resourceDisplayTitle({ ...row, title: "immi.example.gov.au/visas/600#HowTo" }, { title: "Visitor visa" }), "Visitor visa");
  assert.equal(resourceDisplayTitle({ ...row, title: "\u200e" }, { title: "周报表单" }), "周报表单");
  assert.equal(resourceDisplayTitle({ ...row, title: "\u200b ", target: "https://form.example/s" }), "https://form.example/s");
  assert.equal(resourceDisplayTitle({ ...row, title: "Example Domain" }, { title: "https://example.org" }), "Example Domain");
  assert.equal(resourceDisplayTitle({ ...row, title: "Example Domain" }, { title: "Renamed tab" }), "Example Domain");
  assert.equal(resourceDisplayTitle({ ...row, title: "腾讯文档" }, { title: "AML @ CityU", urlNativeAt: 1 }), "AML @ CityU");
  assert.equal(resourceDisplayTitle({ ...row, title: "a.example/x" }, { title: "https://a.example/x" }), "a.example/x");
  assert.equal(resourceDisplayTitle({ ...row, target: "https://a.example/x" }, null), "https://a.example/x");
  assert.equal(resourceDisplayTitle(row, { url: "https://b.example/" }), "https://b.example/");
});

test("resource type order ignores branch names and keeps unknown kinds in other", () => {
  // A kind no reporter writes any more (vm, docker, remote) is just another unknown one.
  const rows = ["mystery", "vm", "machine", "application", "terminal", "desktop", "web"].map((kind, i) => ({
    id: String(i), source: "usage", kind, title: "Open Baidu", branchId: "branch", branchName: "Research", status: "open",
  }));
  const groups = groupSessionResources(rows);
  assert.deepEqual(groups.map(group => group.key), ["web", "desktop", "machine", "terminal", "application", "other"]);
  assert.deepEqual(groups.at(-1).rows.map(row => row.kind), ["mystery", "vm"]);
  assert.deepEqual(groupSessionResources(rows.map(row => ({ ...row, title: "Renamed", branchName: "Renamed branch" }))).map(group => group.key), groups.map(group => group.key));
});

test("closed Pages leave active type groups", () => {
  const rows = backendResourceRows([
    browserItem({ id: "assoc-live", status: "open", control_state: "active" }),
    browserItem({
      id: "assoc-dead", resource_id: "page-dead", title: "Closed",
      status: "closed", control_state: "closed", sequence: 2,
    }),
  ], "a");
  const groups = groupSessionResources(rows);
  assert.deepEqual(groups.map(group => group.key), ["web"]);
  assert.equal(groups[0].rows.length, 1);
  assert.equal(groups[0].rows[0].id, "assoc-live");
  assert.equal(groups.length, 1);
});

test("retained live Pages stay in the type group across closed control and restore statuses", () => {
  const retained = [
    browserItem({ status: "open", control_state: "closed" }),
    browserItem({ id: "assoc-unknown", resource_id: "page-u", status: "unknown", control_state: "closed", sequence: 2 }),
    browserItem({ id: "assoc-restoring", resource_id: "page-r", status: "restoring", control_state: "unknown", sequence: 3 }),
    browserItem({ id: "assoc-failed", resource_id: "page-f", status: "restore_failed", control_state: "unknown", sequence: 4 }),
  ].map(item => backendResourceRows([item], "a")[0]);
  for (const row of retained) {
    assert.equal(resourceIsUnavailable(row), false, row.status);
  }
  const groups = groupSessionResources(retained);
  assert.deepEqual(groups.map(group => group.key), ["web"]);
  assert.equal(groups[0].rows.length, 4);
  assert.equal(resourceIsUnavailable(backendResourceRows([
    browserItem({ status: "closed", control_state: "unknown" }),
  ], "a")[0]), true);
});

test("listed rows do not add a synthetic tab duplicate for an existing Page", () => {
  const backend = backendResourceRows([browserItem({ tab_id: "w:a" })], "a");
  const listed = sessionResourceRows(tabs, backend, "a");
  assert.equal(listed.filter(row => row.kind === "web").length, 1);
  assert.equal(listed[0].id, "assoc-a");
  assert.ok(!listed.some(row => row.id === "tab:w:a"));
});

test("ingest ignores stale generation or sequence and resets on session change", () => {
  resetBrowserResources();
  const first = ingestBrowserResource(browserItem({ sequence: 4, title: "Live" }), "a");
  assert.equal(first.title, "Live");
  assert.equal(ingestBrowserResource(browserItem({ sequence: 3, title: "Old seq" }), "a")?.title, "Live");
  assert.equal(ingestBrowserResource(browserItem({ generation: 0, sequence: 9, title: "Old gen" }), "a")?.title, "Live");
  assert.equal(ingestBrowserResource(browserItem({ session_id: "other", conversation_session_id: "other" }), "a"), null);
  resetBrowserResources("a");
  assert.equal(ingestBrowserResource(browserItem({ sequence: 1, title: "Still live" }), "a")?.title, "Live");
  resetBrowserResources();
  assert.equal(ingestBrowserResource(browserItem({ sequence: 1, title: "Reopened" }), "a")?.title, "Reopened");
});

test("snapshot recovery does not overwrite newer events or another session", () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem({ conversation_session_id: "a", sequence: 1, title: "A1" }), "a");
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", session_id: "b", conversation_session_id: "b",
    tab_id: "w:b", branch_id: "br-b", title: "B1", sequence: 1,
  }), "b");
  const begun = beginResourceSnapshotClock();
  ingestBrowserResource(browserItem({ sequence: 4, title: "A-live" }), "a", { origin: "event" });
  const merged = applyResourceSnapshot([browserItem({ sequence: 1, title: "A-stale" })], "a", { begunClock: begun });
  assert.equal(merged.find(row => row.id === "assoc-a").title, "A-live");
  assert.ok(listedBrowserResources().some(row => row.id === "assoc-b"));
});

test("authentic dispatch binds follow preview; snapshot operations do not", () => {
  resetBrowserResources();
  const sessionTabs = [
    { id: "s:a", kind: "session", sessionId: "a" },
    { id: "w:a", kind: "web" },
    { id: "w:b", kind: "web" },
  ];
  ingestBrowserResource(browserItem(), "a", { origin: "snapshot" });
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", tab_id: "w:b", title: "Pricing",
    sequence: 2, last_operation: { id: "op-old", action: "click", phase: "dispatched" },
  }), "a", { origin: "snapshot" });
  followCurrentBranch("a", "br-a");
  assert.equal(followPreviewBinding("a", "br-a", sessionTabs), null);
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", tab_id: "w:b", title: "Pricing",
    sequence: 3, last_operation: { id: "op-new", action: "click", phase: "dispatched" },
  }), "a", { origin: "event" });
  assert.deepEqual(followPreviewBinding("a", "br-a", sessionTabs), { tabId: "w:b", ownerTabId: "s:a" });
  hideResourcePreview("a", "br-a");
  assert.equal(followPreviewBinding("a", "br-a", sessionTabs), null);
});

test("follow tracks admitted operations only and hide does not reopen from later events", () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem(), "a");
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", tab_id: "w:b", title: "Pricing",
    target: "https://b.test", sequence: 2,
  }), "a");
  selectResourcePreview("a", "br-a", "assoc-a");
  let pref = getPreviewPreference("a", "br-a");
  assert.equal(pref.mode, "manual");
  assert.equal(pref.targetId, "assoc-a");
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", tab_id: "w:b", title: "Pricing",
    target: "https://b.test", sequence: 3,
    last_operation: { id: "op-1", action: "click", phase: "dispatched" },
  }), "a");
  pref = getPreviewPreference("a", "br-a");
  assert.equal(pref.mode, "manual");
  assert.equal(pref.targetId, "assoc-a");
  assert.equal(latestFollowTarget("a", "br-a"), "assoc-b");
  followCurrentBranch("a", "br-a");
  pref = getPreviewPreference("a", "br-a");
  assert.equal(pref.mode, "follow");
  assert.equal(pref.targetId, "assoc-b");
  hideResourcePreview("a", "br-a");
  ingestBrowserResource(browserItem({
    sequence: 5,
    last_operation: { id: "op-2", action: "click", phase: "acknowledged" },
  }), "a");
  pref = getPreviewPreference("a", "br-a");
  assert.equal(pref.hidden, true);
  assert.equal(pref.mode, "follow");
  assert.equal(pref.targetId, "assoc-a");
  assert.equal(latestFollowTarget("a", "br-a"), "assoc-a");
  showResourcePreview("a", "br-a");
  pref = getPreviewPreference("a", "br-a");
  assert.equal(pref.hidden, false);
  assert.equal(pref.targetId, "assoc-a");
});

test("expand preserves follow or fixed mode; pin and unpin keep expanded", () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem(), "a");
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", tab_id: "w:b", title: "Pricing",
    target: "https://b.test", sequence: 2,
  }), "a");
  followCurrentBranch("a", "br-a");
  let pref = togglePreviewExpanded("a", "br-a");
  assert.equal(pref.mode, "follow");
  assert.equal(pref.expanded, true);
  pref = togglePreviewExpanded("a", "br-a");
  assert.equal(pref.mode, "follow");
  assert.equal(pref.expanded, false);
  togglePreviewExpanded("a", "br-a");
  pref = selectResourcePreview("a", "br-a", "assoc-a");
  assert.equal(pref.mode, "manual");
  assert.equal(pref.targetId, "assoc-a");
  assert.equal(pref.expanded, true);
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", tab_id: "w:b", title: "Pricing",
    target: "https://b.test", sequence: 3,
    last_operation: { id: "op-pin", action: "click", phase: "dispatched" },
  }), "a");
  pref = getPreviewPreference("a", "br-a");
  assert.equal(pref.mode, "manual");
  assert.equal(pref.targetId, "assoc-a");
  assert.equal(latestFollowTarget("a", "br-a"), "assoc-b");
  pref = followCurrentBranch("a", "br-a");
  assert.equal(pref.mode, "follow");
  assert.equal(pref.targetId, "assoc-b");
  assert.equal(pref.expanded, true);
  ingestBrowserResource(browserItem({
    sequence: 4,
    last_operation: { id: "op-follow", action: "click", phase: "dispatched" },
  }), "a");
  pref = getPreviewPreference("a", "br-a");
  assert.equal(pref.mode, "follow");
  assert.equal(pref.targetId, "assoc-a");
  assert.equal(pref.expanded, true);
});

test("clicking a Page previews it until the Agent operates another one", () => {
  resetBrowserResources();
  const sessionTabs = [
    { id: "s:a", kind: "session", sessionId: "a" },
    { id: "w:a", kind: "web" },
    { id: "w:b", kind: "web" },
  ];
  ingestBrowserResource(browserItem(), "a");
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", tab_id: "w:b", title: "Pricing",
    target: "https://b.test", sequence: 2,
  }), "a");
  followCurrentBranch("a", "br-a");
  previewResource("a", "br-a", "assoc-a");
  assert.equal(getPreviewPreference("a", "br-a").mode, "follow");
  assert.deepEqual(followPreviewBinding("a", "br-a", sessionTabs), { tabId: "w:a", ownerTabId: "s:a" });
  ingestBrowserResource(browserItem({
    id: "assoc-b", resource_id: "page-b", tab_id: "w:b", title: "Pricing",
    target: "https://b.test", sequence: 3,
    last_operation: { id: "op-observe", action: "observe", phase: "acknowledged" },
  }), "a");
  assert.deepEqual(followPreviewBinding("a", "br-a", sessionTabs), { tabId: "w:b", ownerTabId: "s:a" });
});

test("a Page listed only from its tab can still be previewed", () => {
  resetBrowserResources();
  const sessionTabs = [
    { id: "s:a", kind: "session", sessionId: "a" },
    { id: "w:popup", kind: "web" },
  ];
  previewResource("a", "br-a", "tab:w:popup");
  assert.deepEqual(followPreviewBinding("a", "br-a", sessionTabs), { tabId: "w:popup", ownerTabId: "s:a" });
  previewResource("a", "br-a", "tab:w:gone");
  assert.equal(followPreviewBinding("a", "br-a", sessionTabs), null);
});

test("a pin is not stored: a reload follows the Agent again", () => {
  const saved = new Map();
  const previous = globalThis.localStorage;
  globalThis.localStorage = { getItem: (key) => saved.get(key) ?? null, setItem: (key, value) => saved.set(key, value), removeItem: (key) => saved.delete(key) };
  try {
    resetBrowserResources();
    selectResourcePreview("pinned", "br", "tab:w:page");
    assert.equal(getPreviewPreference("pinned", "br").mode, "manual", "the pin holds for this page load");
    followNativeWindow("app", 7);
    const stored = [...saved.values()].map((value) => Object.values(JSON.parse(value))).at(-1);
    assert.ok(stored.length >= 2);
    assert.ok(stored.every((pref) => pref.mode === "follow"), "no stored pin");
    assert.ok(stored.some((pref) => pref.targetId === "tab:w:page"), "a Page target is kept");
    assert.ok(!stored.some((pref) => String(pref.targetId).startsWith("native:")), "app window targets are not stored");
  } finally {
    globalThis.localStorage = previous;
    resetBrowserResources();
  }
});

test("admitted operations follow per session and branch; pinned targets stay", () => {
  resetBrowserResources();
  const sessionTabs = [
    { id: "s:a", kind: "session", sessionId: "a" },
    { id: "s:b", kind: "session", sessionId: "b" },
    { id: "w:a1", kind: "web" },
    { id: "w:a2", kind: "web" },
    { id: "w:b1", kind: "web" },
    { id: "w:b2", kind: "web" },
    { id: "w:x", kind: "web" },
  ];
  ingestBrowserResource(browserItem({
    id: "a-br-a-1", resource_id: "page-a1", tab_id: "w:a1", title: "A1",
  }), "a");
  ingestBrowserResource(browserItem({
    id: "a-br-a-2", resource_id: "page-a2", tab_id: "w:a2", title: "A2", sequence: 2,
  }), "a");
  ingestBrowserResource(browserItem({
    id: "a-br-b-1", resource_id: "page-ab1", tab_id: "w:b1", branch_id: "br-b",
    branch_name: "Build", title: "AB1",
  }), "a");
  ingestBrowserResource(browserItem({
    id: "b-br-a-1", resource_id: "page-b1", session_id: "b", conversation_session_id: "b",
    tab_id: "w:x", title: "B1",
  }), "b");
  followCurrentBranch("a", "br-a");
  selectResourcePreview("a", "br-b", "a-br-b-1");
  followCurrentBranch("b", "br-a");
  ingestBrowserResource(browserItem({
    id: "a-br-a-2", resource_id: "page-a2", tab_id: "w:a2", title: "A2", sequence: 3,
    last_operation: { id: "op-a2", action: "click", phase: "dispatched" },
  }), "a");
  ingestBrowserResource(browserItem({
    id: "a-br-b-2", resource_id: "page-ab2", tab_id: "w:b2", branch_id: "br-b",
    branch_name: "Build", title: "AB2", sequence: 2,
    last_operation: { id: "op-ab2", action: "click", phase: "dispatched" },
  }), "a");
  ingestBrowserResource(browserItem({
    id: "b-br-a-1", resource_id: "page-b1", session_id: "b", conversation_session_id: "b",
    tab_id: "w:x", title: "B1", sequence: 2,
    last_operation: { id: "op-b1", action: "click", phase: "dispatched" },
  }), "b");
  let pref = getPreviewPreference("a", "br-a");
  assert.equal(pref.mode, "follow");
  assert.equal(pref.targetId, "a-br-a-2");
  assert.deepEqual(followPreviewBinding("a", "br-a", sessionTabs), { tabId: "w:a2", ownerTabId: "s:a" });
  pref = getPreviewPreference("a", "br-b");
  assert.equal(pref.mode, "manual");
  assert.equal(pref.targetId, "a-br-b-1");
  assert.equal(latestFollowTarget("a", "br-b"), "a-br-b-2");
  assert.deepEqual(followPreviewBinding("a", "br-b", sessionTabs), { tabId: "w:b1", ownerTabId: "s:a" });
  pref = getPreviewPreference("b", "br-a");
  assert.equal(pref.mode, "follow");
  assert.equal(pref.targetId, "b-br-a-1");
  assert.equal(getPreviewPreference("a", "br-a").targetId, "a-br-a-2");
  assert.equal(latestFollowTarget("a", "br-a"), "a-br-a-2");
  assert.equal(latestFollowTarget("b", "br-a"), "b-br-a-1");
});

test("resource control posts pause or resume and failed rows are not paused", async () => {
  const calls = [];
  const row = await requestResourceControl({
    conversationSessionId: "a",
    resourceId: "page-a",
    action: "pause",
    commandId: "cmd-1",
    generation: 1,
  }, async (url, init) => {
    calls.push({ url, init });
    return { id: "assoc-a", resource_id: "page-a", control_state: "unknown", generation: 1, sequence: 8 };
  });
  assert.equal(calls[0].url, "/api/session/a/resources/page-a/control");
  assert.equal(JSON.parse(calls[0].init.body).action, "pause");
  assert.equal(JSON.parse(calls[0].init.body).command_id, "cmd-1");
  assert.equal(row.control_state, "unknown");
  assert.notEqual(row.control_state, "paused");
});

test("HTTP control envelope is ingested into the shared row", async () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem({ control_state: "active", sequence: 1 }), "a");
  await requestResourceControl({
    conversationSessionId: "a",
    resourceId: "page-a",
    action: "pause",
    commandId: "cmd-2",
    generation: 1,
  }, async () => ({
    item: browserItem({ control_state: "paused", sequence: 9 }),
    now: 1,
  }));
  assert.equal(listedBrowserResources().find(row => row.id === "assoc-a").controlState, "paused");
});

test("first resource snapshot is pending until this conversation's GET completes", () => {
  resetBrowserResources();
  const pending = sessionResourceView("a");
  assert.equal(pending.loaded, false);
  assert.equal(pending.unavailable, false);
  assert.deepEqual(pending.rows, []);
  ingestBrowserResource(browserItem({ title: "From event" }), "a", { origin: "event" });
  const afterEvent = sessionResourceView("a");
  assert.equal(afterEvent.loaded, false);
  assert.equal(afterEvent.rows.length, 1);
  applyResourceSnapshot([browserItem({
    id: "assoc-b", resource_id: "page-b", session_id: "b", conversation_session_id: "b",
    tab_id: "w:b", title: "Other", sequence: 1,
  })], "b");
  assert.equal(sessionResourceView("a").loaded, false);
  assert.equal(sessionResourceView("b").loaded, true);
});

test("a successful empty snapshot shows empty and a nonempty snapshot lists Pages", () => {
  resetBrowserResources();
  applyResourceSnapshot([], "a");
  const empty = sessionResourceView("a");
  assert.equal(empty.loaded, true);
  assert.equal(empty.unavailable, false);
  assert.deepEqual(empty.rows, []);
  applyResourceSnapshot([browserItem({ title: "Plans" })], "a");
  const filled = sessionResourceView("a");
  assert.equal(filled.loaded, true);
  assert.equal(filled.rows[0].title, "Plans");
  applyResourceSnapshot([browserItem({ title: "Plans", sequence: 2 })], "a");
  assert.equal(sessionResourceView("a").loaded, true);
  assert.equal(sessionResourceView("a").rows[0].title, "Plans");
});

test("a failed snapshot keeps retained rows and uses unavailable without unloading", async () => {
  resetBrowserResources();
  ingestBrowserResource(browserItem({ title: "Kept" }), "a", { origin: "event" });
  await assert.rejects(() => recoverSessionResources("a", async () => {
    throw new Error("snapshot failed");
  }));
  const failed = sessionResourceView("a");
  assert.equal(failed.loaded, true);
  assert.equal(failed.unavailable, true);
  assert.equal(failed.rows[0].title, "Kept");
  await recoverSessionResources("a", async () => ({ items: [browserItem({ title: "Recovered", sequence: 2 })] }));
  const recovered = sessionResourceView("a");
  assert.equal(recovered.loaded, true);
  assert.equal(recovered.unavailable, false);
  assert.equal(recovered.rows[0].title, "Recovered");
});

test("conversation switch isolates first-load completion", async () => {
  resetBrowserResources();
  await recoverSessionResources("a", async () => ({ items: [browserItem()] }));
  assert.equal(sessionResourceView("a").loaded, true);
  assert.equal(sessionResourceView("b").loaded, false);
  await recoverSessionResources("b", async () => ({ items: [] }));
  assert.equal(sessionResourceView("a").loaded, true);
  assert.equal(sessionResourceView("a").rows.length, 1);
  assert.equal(sessionResourceView("b").loaded, true);
  assert.deepEqual(sessionResourceView("b").rows, []);
  setBrowserConnection(false);
  assert.equal(sessionResourceView("a").unavailable, true);
  setBrowserConnection(true);
  assert.equal(sessionResourceView("a").unavailable, false);
});

test("readers asking for one conversation at once share a single request", async () => {
  resetBrowserResources();
  let reads = 0;
  let answer;
  const get = () => { reads += 1; return new Promise(resolve => { answer = resolve; }); };
  const first = recoverSessionResources("a", get);
  const second = recoverSessionResources("a", get);
  assert.equal(reads, 1);
  answer({ items: [browserItem()] });
  await Promise.all([first, second]);
  await recoverSessionResources("a", async () => { reads += 1; return { items: [] }; });
  assert.equal(reads, 2, "a later read asks again");
});

test("persistent terminals use the same scoped resource list and closed grouping", async () => {
  const { terminalResourceRows } = await import("../../../lib/chat/resources/session-resources.ts");
  const records = [{ terminal_id: "t", generation: "g", preset: "shell", status: "running",
    start_cwd: "/project", session_ids: ["a"], shared: true, in_use: true }];
  const terminalRows = terminalResourceRows(records, "a");
  const rows = sessionResourceRows(tabs, terminalRows, "a");
  assert.deepEqual(rows.map(row => row.kind), ["web", "terminal"]);
  assert.equal(terminalRows[0].sourceId, "t");
  assert.deepEqual(terminalResourceRows(records, "b"), []);
  assert.deepEqual(terminalResourceRows(records, null), []);
  const exited = terminalResourceRows([{ ...records[0], status: "exited" }], "a");
  assert.deepEqual(groupSessionResources(exited), []);
});

test("the preview follows a desktop app the Agent operates, then the next Page", async () => {
  resetBrowserResources();
  const { ingestNativeWindow, nativeWindowFrameUrl, useNativeWindows } = await import("../../../lib/browser/control/native-window-store.ts");
  const { nativeWindowPreview } = await import("../../../lib/chat/resources/session-resources.ts");
  useNativeWindows.setState({ windows: {} });
  useBrowserResourceStore.setState({ viewedBranch: { a: "br-a" } });
  const sessionTabs = [{ id: "s:a", kind: "session", sessionId: "a" }, { id: "w:a", kind: "web" }];
  ingestBrowserResource(browserItem({
    sequence: 2, last_operation: { id: "op-web-1", action: "click", phase: "dispatched" },
  }), "a");
  assert.deepEqual(followPreviewBinding("a", "br-a", sessionTabs), { tabId: "w:a", ownerTabId: "s:a" });

  const shown = ingestNativeWindow({
    session_id: "a", execution_id: "exec", window_id: 34327, pid: 9, app_name: "WeChat",
    sequence: 1, has_frame: true, frame_id: "shot-1",
  });
  assert.equal(nativeWindowPreview("a", "br-a"), 34327);
  assert.equal(followPreviewBinding("a", "br-a", sessionTabs), null, "the Page preview steps aside");
  assert.equal(nativeWindowFrameUrl(shown), "/api/session/a/native-window/frame?window_id=34327&v=shot-1");
  assert.equal(ingestNativeWindow({ ...shown, session_id: "a", window_id: 1, app_name: "Old", sequence: 1 }).windowId,
    34327, "a repeated or older event changes nothing");

  ingestBrowserResource(browserItem({
    sequence: 3, last_operation: { id: "op-web-2", action: "click", phase: "dispatched" },
  }), "a");
  assert.equal(nativeWindowPreview("a", "br-a"), null);
  assert.deepEqual(followPreviewBinding("a", "br-a", sessionTabs), { tabId: "w:a", ownerTabId: "s:a" });

  hideResourcePreview("a", "br-a");
  ingestNativeWindow({ session_id: "a", window_id: 34327, pid: 9, app_name: "WeChat", sequence: 2, has_frame: false });
  assert.equal(nativeWindowPreview("a", "br-a"), null, "a closed preview stays closed");
});

test("a pinned Page is not displaced by desktop app steps", async () => {
  resetBrowserResources();
  const { ingestNativeWindow, useNativeWindows } = await import("../../../lib/browser/control/native-window-store.ts");
  const { nativeWindowPreview } = await import("../../../lib/chat/resources/session-resources.ts");
  useNativeWindows.setState({ windows: {} });
  useBrowserResourceStore.setState({ viewedBranch: { a: "br-a" } });
  ingestBrowserResource(browserItem(), "a");
  selectResourcePreview("a", "br-a", "assoc-a");
  ingestNativeWindow({ session_id: "a", window_id: 5, pid: 9, app_name: "Notes", sequence: 1, has_frame: true });
  assert.equal(nativeWindowPreview("a", "br-a"), null);
  assert.equal(getPreviewPreference("a", "br-a").targetId, "assoc-a");
});

test("turning Show actions off ends active desktop control overlays and session hydration recovers native windows", async () => {
  const { readFileSync } = await import("node:fs");
  const { fileURLToPath } = await import("node:url");
  const appCoreSource = readFileSync(fileURLToPath(new URL("../../../components/app-core.tsx", import.meta.url)), "utf8");
  assert.match(appCoreSource, /native-window-store/, "app-core boots native-window-store eagerly across all routes");

  resetBrowserResources();
  const { resetBrowserControl, toggleShowActions } = await import("../../../lib/browser/control/browser-control.ts");
  const nwStore = await import("../../../lib/browser/control/native-window-store.ts");
  resetBrowserControl();
  nwStore.useNativeWindows.setState({ windows: {} });

  const targets = new EventTarget();
  const prevWindow = globalThis.window;
  const controlCalls = [];
  globalThis.window = {
    addEventListener: targets.addEventListener.bind(targets),
    removeEventListener: targets.removeEventListener.bind(targets),
    dispatchEvent: targets.dispatchEvent.bind(targets),
    openprogramDesktop: {
      nativeControl: (payload) => controlCalls.push(payload),
      nativeActionCue: () => {},
    },
  };
  try {
    nwStore.installNativeWindowBridge();
    window.dispatchEvent(new CustomEvent("op:ws-message", {
      detail: {
        type: "native.control",
        data: { session_id: "s-ctrl", window_id: 99, active: true, app_name: "Calculator", frame: [0, 0, 100, 100], buttons: null, occluders: [] },
      },
    }));
    assert.equal(controlCalls.length, 1);
    assert.equal(controlCalls[0].active, true);

    // Turning Show actions OFF immediately sends active: false for active desktop control sessions.
    assert.equal(toggleShowActions(), false);
    assert.equal(controlCalls.length, 2);
    assert.equal(controlCalls[1].session_id, "s-ctrl");
    assert.equal(controlCalls[1].active, false);

    // Hydrating a session without a cached window fetches /api/session/{id}/native-window once.
    const fetched = [];
    const hydrated = await nwStore.hydrateNativeWindow("s-hydrate", async (url) => {
      fetched.push(url);
      return {
        window: {
          session_id: "s-hydrate", execution_id: "e1", window_id: 515, pid: 12,
          app_name: "Preview", sequence: 3, has_frame: true,
        },
      };
    });
    assert.deepEqual(fetched, ["/api/session/s-hydrate/native-window"]);
    assert.equal(hydrated?.windowId, 515);
    // Once cached, switching again does not re-fetch.
    await nwStore.hydrateNativeWindow("s-hydrate", async (url) => {
      fetched.push(url);
      return { window: null };
    });
    assert.equal(fetched.length, 1);
  } finally {
    resetBrowserControl();
    globalThis.window = prevWindow;
  }
});

test("WS reconnect re-hydrates pre-cached native windows across connection epochs, preserves newer live frames, and clears stale null windows", async () => {
  resetBrowserResources();
  const nwStore = await import("../../../lib/browser/control/native-window-store.ts");
  nwStore.resetNativeWindowStore?.();
  nwStore.useNativeWindows.setState({ windows: {} });

  const targets = new EventTarget();
  const prevWindow = globalThis.window;
  globalThis.window = {
    addEventListener: targets.addEventListener.bind(targets),
    removeEventListener: targets.removeEventListener.bind(targets),
    dispatchEvent: targets.dispatchEvent.bind(targets),
    openprogramDesktop: { nativeControl: () => {}, nativeActionCue: () => {} },
  };
  try {
    nwStore.installNativeWindowBridge();
    // Pre-disconnect cached windows on two sessions in epoch 0:
    nwStore.ingestNativeWindow({
      session_id: "s-reconn", execution_id: "e1", window_id: 10, pid: 1,
      app_name: "Calculator", sequence: 1, has_frame: true,
    });
    nwStore.ingestNativeWindow({
      session_id: "s-second", execution_id: "e1", window_id: 30, pid: 2,
      app_name: "Notes", sequence: 1, has_frame: true,
    });
    nwStore.ingestNativeWindow({
      session_id: "s-cleared", execution_id: "e1", window_id: 40, pid: 3,
      app_name: "Preview", sequence: 1, has_frame: true,
    });

    const fetched = [];
    const serverWindows = {
      "s-reconn": {
        session_id: "s-reconn", execution_id: "e2", window_id: 20, pid: 1,
        app_name: "Calculator", sequence: 2, has_frame: true,
      },
      "s-second": {
        session_id: "s-second", execution_id: "e2", window_id: 35, pid: 2,
        app_name: "Notes", sequence: 4, has_frame: true,
      },
      "s-cleared": null,
    };
    const fetcher = async (url) => {
      fetched.push(url);
      const match = /\/api\/session\/([^/]+)\/native-window/.exec(url);
      const sid = match ? decodeURIComponent(match[1]) : "";
      return { window: serverWindows[sid] ?? null };
    };

    // Watching s-reconn in the same epoch does not fetch since sequence 1 was ingested live in this epoch.
    nwStore.watchNativeWindowSession("s-reconn", fetcher);
    await new Promise((r) => setTimeout(r, 10));
    assert.deepEqual(fetched, []);

    // Simulate WS disconnect + reconnect while worker advanced s-reconn to window_id 20, sequence 2:
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: false } }));
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));
    await new Promise((r) => setTimeout(r, 10));

    assert.deepEqual(fetched, ["/api/session/s-reconn/native-window"]);
    assert.equal(nwStore.useNativeWindows.getState().windows["s-reconn"]?.windowId, 20);
    assert.equal(nwStore.useNativeWindows.getState().windows["s-reconn"]?.sequence, 2);
    assert.equal(latestFollowTarget("s-reconn", null), "native:20");

    // Switching to s-second after reconnect also re-hydrates it once in the new epoch:
    nwStore.watchNativeWindowSession("s-second", fetcher);
    await new Promise((r) => setTimeout(r, 10));
    assert.deepEqual(fetched, [
      "/api/session/s-reconn/native-window",
      "/api/session/s-second/native-window",
    ]);
    assert.equal(nwStore.useNativeWindows.getState().windows["s-second"]?.windowId, 35);
    assert.equal(nwStore.useNativeWindows.getState().windows["s-second"]?.sequence, 4);

    // Switching back to s-second again within the same epoch performs no extra fetch:
    nwStore.watchNativeWindowSession("s-reconn", fetcher);
    nwStore.watchNativeWindowSession("s-second", fetcher);
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(fetched.length, 2);

    // Switching to s-cleared (where worker restarted and returns window: null) clears the stale cached window:
    nwStore.watchNativeWindowSession("s-cleared", fetcher);
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(nwStore.useNativeWindows.getState().windows["s-cleared"], undefined);

    // In-flight fetch must never overwrite a newer live WS update (higher sequence) that arrived mid-fetch:
    let releaseSlow;
    const slowGate = new Promise((r) => { releaseSlow = r; });
    const slowPromise = nwStore.hydrateNativeWindow("s-race", async () => {
      await slowGate;
      return {
        window: {
          session_id: "s-race", execution_id: "e1", window_id: 100, pid: 5,
          app_name: "Safari", sequence: 2, has_frame: true,
        },
      };
    }, { force: true });
    nwStore.ingestNativeWindow({
      session_id: "s-race", execution_id: "e1", window_id: 101, pid: 5,
      app_name: "Safari", sequence: 5, has_frame: true,
    });
    releaseSlow();
    await slowPromise;
    assert.equal(nwStore.useNativeWindows.getState().windows["s-race"]?.windowId, 101);
    assert.equal(nwStore.useNativeWindows.getState().windows["s-race"]?.sequence, 5);
  } finally {
    globalThis.window = prevWindow;
  }
});

test("Worker restart sequence reset, stale-epoch in-flight hydration guard, and same-epoch watch deduplication", async () => {
  resetBrowserResources();
  const nwStore = await import("../../../lib/browser/control/native-window-store.ts");
  nwStore.resetNativeWindowStore?.();
  nwStore.useNativeWindows.setState({ windows: {} });

  const targets = new EventTarget();
  const prevWindow = globalThis.window;
  globalThis.window = {
    addEventListener: targets.addEventListener.bind(targets),
    removeEventListener: targets.removeEventListener.bind(targets),
    dispatchEvent: targets.dispatchEvent.bind(targets),
    openprogramDesktop: { nativeControl: () => {}, nativeActionCue: () => {} },
  };
  try {
    nwStore.installNativeWindowBridge();

    // 1. Worker restart resets in-memory sequence from 5 back to 1 across connection epochs:
    nwStore.ingestNativeWindow({
      session_id: "s-restart", execution_id: "e1", window_id: 10, pid: 1,
      app_name: "Calculator", sequence: 5, has_frame: true,
    });
    assert.equal(nwStore.useNativeWindows.getState().windows["s-restart"]?.sequence, 5);

    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: false } }));
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));

    const postRestart = nwStore.ingestNativeWindow({
      session_id: "s-restart", execution_id: "e2", window_id: 22, pid: 2,
      app_name: "Calculator", sequence: 1, has_frame: true,
    });
    assert.equal(postRestart?.windowId, 22, "post-restart sequence:1 in a new epoch must replace pre-restart sequence:5");
    assert.equal(nwStore.useNativeWindows.getState().windows["s-restart"]?.sequence, 1);

    // Within the SAME post-restart epoch, duplicate/stale sequence <= 1 is still rejected:
    nwStore.ingestNativeWindow({
      session_id: "s-restart", execution_id: "e2", window_id: 99, pid: 2,
      app_name: "Old", sequence: 1, has_frame: true,
    });
    assert.equal(nwStore.useNativeWindows.getState().windows["s-restart"]?.windowId, 22);

    // 2. Stale-epoch in-flight HTTP fetch resolving after a reconnect must NOT poison the new epoch:
    let releaseStale;
    const staleGate = new Promise((r) => { releaseStale = r; });
    const stalePromise = nwStore.hydrateNativeWindow("s-stale-epoch", async () => {
      await staleGate;
      return {
        window: {
          session_id: "s-stale-epoch", execution_id: "old", window_id: 888, pid: 8,
          app_name: "StaleApp", sequence: 9, has_frame: true,
        },
      };
    }, { force: true });

    // Reconnect advances connectionEpoch while stalePromise is still in flight:
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: false } }));
    releaseStale();
    await stalePromise;
    assert.equal(
      nwStore.useNativeWindows.getState().windows["s-stale-epoch"],
      undefined,
      "stale-epoch HTTP response must not be ingested after connectionEpoch moved on",
    );

    // 3. Synchronous duplicate watchNativeWindowSession calls in the same epoch share one GET:
    let dedupFetches = 0;
    let releaseDedup;
    const dedupGate = new Promise((r) => { releaseDedup = r; });
    const dedupFetcher = async () => {
      dedupFetches += 1;
      await dedupGate;
      return {
        window: {
          session_id: "s-dedup", execution_id: "e3", window_id: 333, pid: 3,
          app_name: "Notes", sequence: 1, has_frame: true,
        },
      };
    };
    nwStore.ingestNativeWindow({
      session_id: "s-dedup", execution_id: "e0", window_id: 111, pid: 3,
      app_name: "Notes", sequence: 4, has_frame: true,
    });
    // Advance epoch so staleEpoch === true on both synchronous watchNativeWindowSession calls:
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: false } }));
    nwStore.watchNativeWindowSession("s-dedup", dedupFetcher);
    nwStore.watchNativeWindowSession("s-dedup", dedupFetcher);
    releaseDedup();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(dedupFetches, 1, "two synchronous watchNativeWindowSession calls in the same epoch must share one HTTP GET");
    assert.equal(nwStore.useNativeWindows.getState().windows["s-dedup"]?.windowId, 333);
    assert.equal(nwStore.useNativeWindows.getState().windows["s-dedup"]?.sequence, 1);

    // 4. The preview mounts after the page was told that there is no window: that answer is not asked for again.
    let emptyFetches = 0;
    const emptyFetcher = async () => { emptyFetches += 1; return { window: null }; };
    nwStore.watchNativeWindowSession("s-none", emptyFetcher);
    await new Promise((r) => setTimeout(r, 15));
    nwStore.watchNativeWindowSession("s-none", emptyFetcher);
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(emptyFetches, 1);
    // Another conversation was watched meanwhile: the socket tells of every conversation's
    // window, so the answer still stands. A new connection may have missed one.
    nwStore.watchNativeWindowSession("s-dedup", dedupFetcher);
    nwStore.watchNativeWindowSession("s-none", emptyFetcher);
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(emptyFetches, 1);
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(emptyFetches, 2);
  } finally {
    globalThis.window = prevWindow;
  }
});

test("split-canvas active center session tab switches resolve and trigger watchNativeWindowSession", async () => {
  const { readFileSync } = await import("node:fs");
  const { fileURLToPath } = await import("node:url");
  const appCoreSource = readFileSync(fileURLToPath(new URL("../../../components/app-core.tsx", import.meta.url)), "utf8");
  assert.match(
    appCoreSource,
    /resolveWatchedNativeWindowSession\(tabs,\s*activeId,\s*currentSessionId\)/,
    "the app derives watched native window session from active center session tab before falling back to currentSessionId",
  );

  const nwStore = await import("../../../lib/browser/control/native-window-store.ts");
  nwStore.resetNativeWindowStore?.();
  nwStore.useNativeWindows.setState({ windows: {} });

  const splitTabs = [
    { id: "tab-s1", kind: "session", sessionId: "sess-left" },
    { id: "tab-s2", kind: "session", sessionId: "sess-right" },
    { id: "tab-draft", kind: "session", sessionId: "draft-1", draft: true },
    { id: "tab-file", kind: "file", path: "README.md" },
  ];

  // Focusing the right split session pane resolves sess-right even while currentSessionId is still sess-left:
  assert.equal(nwStore.resolveWatchedNativeWindowSession(splitTabs, "tab-s2", "sess-left"), "sess-right");
  // Draft session tab resolves null rather than querying /api/session/draft-1/native-window:
  assert.equal(nwStore.resolveWatchedNativeWindowSession(splitTabs, "tab-draft", "sess-left"), null);
  // Non-session tab falls back to currentSessionId:
  assert.equal(nwStore.resolveWatchedNativeWindowSession(splitTabs, "tab-file", "sess-left"), "sess-left");

  const fetched = [];
  const fetcher = async (url) => {
    fetched.push(url);
    return {
      window: {
        session_id: "sess-right", execution_id: "e9", window_id: 777, pid: 9,
        app_name: "Terminal", sequence: 1, has_frame: false,
      },
    };
  };
  const resolved = nwStore.resolveWatchedNativeWindowSession(splitTabs, "tab-s2", "sess-left");
  nwStore.watchNativeWindowSession(resolved, fetcher);
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(fetched, ["/api/session/sess-right/native-window"]);
  assert.equal(nwStore.useNativeWindows.getState().windows["sess-right"]?.windowId, 777);
});

test("default resource groups are listed even when they hold nothing", () => {
  const groups = groupSessionResources([], null, ["web", "application", "terminal"]);
  assert.deepEqual(groups.map(group => [group.key, group.rows.length]), [["web", 0], ["terminal", 0], ["application", 0]]);
  assert.deepEqual(groupSessionResources([]), []);
});

test("an @ names the pages this conversation's Resources list, all of them and no other conversation's", () => {
  resetBrowserResources();
  const pages = Array.from({ length: 7 }, (_, i) => browserItem({
    id: `assoc-${i}`, resource_id: `page-${i}`, tab_id: `w:${i}`, title: `Page ${i}`,
    target: `https://${i}.test/`, sequence: i + 1,
  }));
  applyResourceSnapshot([
    ...pages,
    browserItem({ id: "assoc-closed", resource_id: "page-closed", tab_id: "w:closed", status: "closed", control_state: "closed", sequence: 20 }),
  ], "a");
  applyResourceSnapshot([browserItem({
    id: "assoc-b", resource_id: "page-b", session_id: "b", conversation_session_id: "b", tab_id: "w:b", title: "Other",
  })], "b");
  const tabs = [{ id: "w:3", kind: "web", title: "Live title", url: "https://3.test/live", faviconUrl: "data:,x", urlNativeAt: 1 }];
  const listed = resourcePages("a", tabs);
  assert.equal(listed.length, 7);
  assert.ok(!listed.some(page => page.id === "w:closed" || page.id === "w:b"));
  const live = listed.find(page => page.id === "w:3");
  assert.deepEqual(live, { id: "w:3", title: "Live title", url: "https://3.test/live", faviconUrl: "data:,x" });
  assert.deepEqual(resourcePages("b", []).map(page => page.title), ["Other"]);
});

test("a dismissal before branch recovery applies once and can be cancelled by an explicit reopen", async () => {
  const { nativeWindowPreview, setViewedBranch } = await import("../../../lib/chat/resources/session-resources.ts");
  for (const reopen of [false, true]) {
    resetBrowserResources();
    followNativeWindow("a", 7);
    const recovery = recoverSessionResources("a", async () => ({ items: [], current_branch_id: "br-a" }));
    hideResourcePreview("a", null);
    if (reopen) showResourcePreview("a", null);
    await recovery;
    followNativeWindow("a", 7);
    assert.equal(nativeWindowPreview("a", "br-a"), reopen ? 7 : null);
    setViewedBranch("a", "br-b");
    followNativeWindow("a", 8);
    assert.equal(nativeWindowPreview("a", "br-b"), 8);
    setViewedBranch("a", "br-a");
    assert.equal(nativeWindowPreview("a", "br-a"), reopen ? 7 : null);
  }
});

test("a late resource snapshot cannot move the active branch back", async () => {
  const { setViewedBranch, viewedBranchFor } = await import("../../../lib/chat/resources/session-resources.ts");
  resetBrowserResources();
  setViewedBranch("a", "br-a");
  const recovery = recoverSessionResources("a", async () => ({ items: [], current_branch_id: "br-a" }));
  setViewedBranch("a", "br-b");
  await recovery;
  assert.equal(viewedBranchFor("a"), "br-b");
});

const nativeFrame = (sequence, session_id = "a") => ({
  session_id, window_id: 7, pid: 1, app_name: "Notes", sequence, has_frame: true,
});

test("what was operated before a conversation's branch is known is previewed on the branch the first read names", async () => {
  const { appPreviewTarget, followAppTarget, setViewedBranch } = await import("../../../lib/chat/resources/session-resources.ts");
  resetBrowserResources();
  // A page read before the branch: the operation arrives for a conversation nobody has opened yet.
  followNativeWindow("a", 7);
  setViewedBranch("a", "br-a");
  assert.equal(appPreviewTarget("a", "br-a"), "native:7");
  // It belongs to that branch from now on, not to the next one too.
  setViewedBranch("a", "br-b");
  assert.equal(appPreviewTarget("a", "br-b"), null);
  setViewedBranch("a", null);
  setViewedBranch("a", "br-c");
  assert.equal(appPreviewTarget("a", "br-c"), null);

  // The branch's own pin, its own later operation and its dismissal keep their precedence.
  followAppTarget("pinned", "terminal:1");
  selectResourcePreview("pinned", "br", "page");
  setViewedBranch("pinned", "br");
  assert.equal(appPreviewTarget("pinned", "br"), null);
  assert.equal(getPreviewPreference("pinned", "br").targetId, "page");
  followAppTarget("hidden", "application:1");
  hideResourcePreview("hidden", "br");
  setViewedBranch("hidden", "br");
  assert.equal(appPreviewTarget("hidden", "br"), null);
  assert.equal(showResourcePreview("hidden", "br").targetId, "application:1");
});

test("of what was operated before the branch is known, the latest is previewed", async () => {
  const { appPreviewTarget, followAppTarget, setViewedBranch } = await import("../../../lib/chat/resources/session-resources.ts");
  const page = (id, sequence) => ingestBrowserResource({
    ...browserItem(), id, sequence, last_operation: { id: `op-${id}`, action: "click", phase: "dispatched" },
  }, "a");
  resetBrowserResources();
  // The page names its branch, the window does not.
  page("assoc-a", 1);
  followNativeWindow("a", 7);
  setViewedBranch("a", "br-a");
  assert.equal(appPreviewTarget("a", "br-a"), "native:7");

  resetBrowserResources();
  followAppTarget("a", "terminal:1");
  page("assoc-b", 2);
  setViewedBranch("a", "br-a");
  assert.equal(latestFollowTarget("a", "br-a"), "assoc-b");
  assert.equal(appPreviewTarget("a", "br-a"), null);
});

test("a window read begun before the branch is known is previewed on the first one named, whichever answer is first", async () => {
  const { hydrateNativeWindow, resetNativeWindowStore } = await import("../../../lib/browser/control/native-window-store.ts");
  const { appPreviewTarget, setViewedBranch } = await import("../../../lib/chat/resources/session-resources.ts");
  for (const named of [[], ["br-a"], ["br-a", "br-b"]]) {
    resetBrowserResources();
    resetNativeWindowStore();
    const read = hydrateNativeWindow("a", async () => ({ window: nativeFrame(1) }));
    for (const branch of named) setViewedBranch("a", branch);
    await read;
    if (!named.length) setViewedBranch("a", "br-a");
    // Switched on before the answer: the window is not this branch's.
    const viewed = named.at(-1) ?? "br-a";
    assert.equal(appPreviewTarget("a", viewed), viewed === "br-a" ? "native:7" : null, named.join());
  }
  // The read reports the past: it does not take over from a page operated meanwhile.
  resetBrowserResources();
  resetNativeWindowStore();
  const read = hydrateNativeWindow("a", async () => ({ window: nativeFrame(1) }));
  ingestBrowserResource(browserItem({ last_operation: { id: "op-page", action: "click", phase: "dispatched" } }), "a");
  await read;
  setViewedBranch("a", "br-a");
  assert.equal(latestFollowTarget("a", "br-a"), "assoc-a");
  resetNativeWindowStore();
});

test("restored native frames do not displace a newly chosen page or follow into another branch", async () => {
  const { hydrateNativeWindow, resetNativeWindowStore, useNativeWindows } = await import("../../../lib/browser/control/native-window-store.ts");
  const { setViewedBranch } = await import("../../../lib/chat/resources/session-resources.ts");
  for (const branch of ["br-a", "br-b"]) {
    resetBrowserResources();
    resetNativeWindowStore();
    setViewedBranch("a", "br-a");
    const hydration = hydrateNativeWindow("a", async () => ({ window: nativeFrame(1) }));
    if (branch === "br-a") previewResource("a", "br-a", "assoc-a");
    else setViewedBranch("a", branch);
    await hydration;
    assert.equal(useNativeWindows.getState().windows.a.windowId, 7);
    assert.equal(latestFollowTarget("a", branch), branch === "br-a" ? "assoc-a" : null);
    assert.equal(getPreviewPreference("a", branch).targetId, branch === "br-a" ? "assoc-a" : null);
  }
});

test("native recovery accepts only the requested session in the current connection", async () => {
  const { hydrateNativeWindow, resetNativeWindowStore, useNativeWindows } = await import("../../../lib/browser/control/native-window-store.ts");
  resetBrowserResources();
  resetNativeWindowStore();
  const old = hydrateNativeWindow("a", async () => ({ window: nativeFrame(100) }));
  resetNativeWindowStore();
  await old;
  assert.deepEqual(useNativeWindows.getState().windows, {});
  await hydrateNativeWindow("a", async () => ({ window: nativeFrame(5, "b") }));
  assert.deepEqual(useNativeWindows.getState().windows, {});
  const restored = await hydrateNativeWindow("a", async () => ({ window: nativeFrame(1) }));
  assert.equal(restored.windowId, 7);
  assert.equal(latestFollowTarget("a", null), "native:7");
});

test("100 successive native frames update the image with just one preference write", async () => {
  const { ingestNativeWindow, resetNativeWindowStore, useNativeWindows } = await import("../../../lib/browser/control/native-window-store.ts");
  const previous = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  let writes = 0;
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    setItem(key) { if (key === "openprogram.resource-preview") writes++; },
  } });
  try {
    resetBrowserResources();
    resetNativeWindowStore();
    for (let i = 1; i <= 100; i++) ingestNativeWindow(nativeFrame(i));
    assert.equal(useNativeWindows.getState().windows.a.sequence, 100);
    assert.equal(writes, 1);
  } finally {
    if (previous) Object.defineProperty(globalThis, "localStorage", previous);
    else delete globalThis.localStorage;
    resetNativeWindowStore();
    resetBrowserResources();
  }
});

test("a reset retires an outstanding resource read without swallowing its successor", async () => {
  const { viewedBranchFor } = await import("../../../lib/chat/resources/session-resources.ts");
  resetBrowserResources();
  const old = recoverSessionResources("a", async () => ({ items: [browserItem()], current_branch_id: "br-a" }));
  resetBrowserResources();
  const current = recoverSessionResources("a", async () => ({ items: [], current_branch_id: "br-b" }));
  await Promise.all([old, current]);
  assert.equal(viewedBranchFor("a"), "br-b");
  assert.deepEqual(useBrowserResourceStore.getState().rows, {});
});

test("disconnected reads cannot overwrite the reconnected resource snapshot", async () => {
  const { viewedBranchFor } = await import("../../../lib/chat/resources/session-resources.ts");
  resetBrowserResources();
  const old = recoverSessionResources("a", async () => ({ items: [browserItem()], current_branch_id: "br-a" }));
  setBrowserConnection(false);
  setBrowserConnection(true);
  const current = recoverSessionResources("a", async () => ({ items: [], current_branch_id: "br-b" }));
  await Promise.all([old, current]);
  assert.equal(viewedBranchFor("a"), "br-b");
  assert.deepEqual(useBrowserResourceStore.getState().rows, {});
});

test("retiring preview reads aborts the underlying requests even if the transport later resolves", async () => {
  const { hydrateNativeWindow, resetNativeWindowStore, useNativeWindows } = await import("../../../lib/browser/control/native-window-store.ts");
  resetBrowserResources();
  resetNativeWindowStore();
  const signals = [];
  const native = hydrateNativeWindow("a", async (_url, init) => {
    signals.push(init.signal);
    return { window: nativeFrame(1) };
  });
  const resources = recoverSessionResources("a", async (_url, init) => {
    signals.push(init.signal);
    return { items: [browserItem()] };
  });
  resetNativeWindowStore();
  setBrowserConnection(false);
  await Promise.all([native, resources]);
  assert.deepEqual(signals.map(signal => signal?.aborted), [true, true]);
  assert.deepEqual(useNativeWindows.getState().windows, {});
  assert.deepEqual(useBrowserResourceStore.getState().rows, {});
  resetBrowserResources();
});

test("a live native action during a read keeps its own image and selection", async () => {
  const { hydrateNativeWindow, ingestNativeWindow, resetNativeWindowStore, useNativeWindows } = await import("../../../lib/browser/control/native-window-store.ts");
  resetBrowserResources();
  resetNativeWindowStore();
  const old = hydrateNativeWindow("a", async () => ({ window: nativeFrame(8) }));
  ingestNativeWindow({ ...nativeFrame(7), window_id: 99, app_name: "Calendar" });
  await old;
  assert.equal(useNativeWindows.getState().windows.a.windowId, 99);
  assert.equal(latestFollowTarget("a", null), "native:99");
  resetNativeWindowStore();
  resetBrowserResources();
});

test("ending a native window watch retires its pending read without retiring a later owner", async (t) => {
  const { watchNativeWindowSession, resetNativeWindowStore, useNativeWindows } = await import("../../../lib/browser/control/native-window-store.ts");
  resetBrowserResources();
  resetNativeWindowStore();
  t.after(() => { resetNativeWindowStore(); resetBrowserResources(); });
  const reads = [];
  const fetcher = async (_url, init) => new Promise(resolve => reads.push({ signal: init.signal, resolve }));
  const old = watchNativeWindowSession("a", fetcher);
  const stop = watchNativeWindowSession("b", fetcher);
  assert.equal(reads[0].signal.aborted, true);
  old();
  assert.equal(reads[1].signal.aborted, false);
  stop();
  assert.equal(reads[1].signal.aborted, true);
  const next = watchNativeWindowSession("a", fetcher);
  const release = watchNativeWindowSession("a", fetcher);
  next();
  assert.equal(reads.length, 3);
  assert.equal(reads[2].signal.aborted, false, "cleanup cannot abort a new owner of the same watch");
  reads[2].resolve({ window: { ...nativeFrame(1), execution_id: "new" } });
  reads[0].resolve({ window: { ...nativeFrame(90), execution_id: "old" } });
  reads[1].resolve({ window: nativeFrame(2, "b") });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(useNativeWindows.getState().windows.a.executionId, "new");
  assert.equal(useNativeWindows.getState().windows.b, undefined);
  release();
});
