import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if ((specifier.startsWith("./") || specifier.startsWith("../")) && !/\.[a-z]+$/i.test(specifier) && context.parentURL) {
      const candidate = new URL(`${specifier}.ts`, context.parentURL);
      if (existsSync(fileURLToPath(candidate))) {
        return { url: candidate.href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

import { runTabId } from "../../lib/tabs/center-tab-ids.ts";
import { openRunTabLayout } from "../../lib/tabs/panes/run-tab-layout.ts";
import {
  formatIoValue,
  layoutRunDag,
  relatedEdgeIds,
  summarizeRunTree,
} from "../../lib/execution/run-dag-layout.ts";
import {
  createLiveReader,
  emitRunDagTurnEnd,
  emitRunDagUpdate,
  subscribeRunDagTurnEnd,
  subscribeRunDagUpdate,
} from "../../lib/execution/run-dag-events.ts";
const { normalizeTabPageHistory } = await import("../../lib/tabs/navigation/page-history.ts");

test("runTabId is deterministic per session and optional root node", () => {
  assert.equal(runTabId("s1"), "run:s1:session");
  assert.equal(runTabId("s1", "node_1"), "run:s1:node_1");
  assert.notEqual(runTabId("s1", "node_1"), runTabId("s1", "node_2"));
  assert.notEqual(runTabId("s1", "node_1"), runTabId("s2", "node_1"));
});

test("openRunTabLayout groups beside an unsplit chat and updates label on reopen", () => {
  const result = openRunTabLayout(
    [{ id: "s:s1", kind: "session", title: "Chat", sessionId: "s1" }],
    [],
    "s1",
    { rootNodeId: "c1", label: "analyze" },
    "s:s1",
  );
  assert.equal(result.id, "run:s1:c1");
  assert.deepEqual(result.groups[0].memberIds, ["s:s1", "run:s1:c1"]);
  const reopened = openRunTabLayout(
    result.tabs,
    result.groups,
    "s1",
    { rootNodeId: "c1", label: "analyze_v2" },
    "s:s1",
  );
  assert.equal(reopened.tabs.filter((t) => t.id === "run:s1:c1").length, 1);
  assert.equal(reopened.tabs.find((t) => t.id === "run:s1:c1").runLabel, "analyze_v2");
});

test("openRunTabLayout preserves an existing multi-pane split", () => {
  const tabs = [
    { id: "s:s1", kind: "session", title: "Chat", sessionId: "s1" },
    { id: "f:p:a.py", kind: "file", title: "a.py", projectId: "p", path: "a.py" },
  ];
  const groups = [{
    id: "g:existing",
    memberIds: ["s:s1", "f:p:a.py"],
    visibleIds: ["s:s1", "f:p:a.py"],
    focusedId: "s:s1",
  }];
  const result = openRunTabLayout(tabs, groups, "s1", { rootNodeId: "c1" });
  assert.deepEqual(result.groups, groups);
  assert.equal(result.tabs.some((t) => t.id === "run:s1:c1"), true);
});

test("normalizeTabPageHistory accepts run tab entries", () => {
  const tab = {
    id: "run:s1:session",
    kind: "run",
    title: "Run",
    runSessionId: "s1",
    pageHistory: {
      entries: [{ id: "run:s1:session", kind: "run", title: "Run", runSessionId: "s1" }],
      index: 0,
    },
  };
  assert.equal(normalizeTabPageHistory(tab), tab);
});

test("layoutRunDag lays out nested nodes without overlapping and computes edges/summary", () => {
  const tree = {
    path: "root",
    name: "pipeline",
    node_type: "code",
    status: "running",
    duration_ms: 1500,
    children: [
      { path: "step1", name: "fetch", node_type: "code", status: "completed", duration_ms: 300, output: "fetched" },
      {
        path: "step2",
        name: "reason",
        node_type: "llm",
        status: "running",
        children: [
          { path: "step2a", name: "search", node_type: "code", status: "error", error: "timeout" },
        ],
      },
    ],
  };
  const layout = layoutRunDag(tree, [{ id: "step2", _lane: 2 }]);
  assert.equal(layout.nodes.length, 4);
  assert.equal(layout.edges.length, 3);
  assert.equal(layout.byId.get("step2").lane, 2);
  assert.equal(layout.byId.get("step2a").statusTone, "error");
  assert.ok(layout.byId.get("step2").x > layout.byId.get("root").x);
  assert.ok(layout.byId.get("step2a").x > layout.byId.get("step2").x);

  const summary = summarizeRunTree(tree);
  assert.equal(summary.total, 4);
  assert.equal(summary.running, 2);
  assert.equal(summary.completed, 1);
  assert.equal(summary.error, 1);
  assert.equal(summary.duration_ms, 1500);

  const highlighted = relatedEdgeIds(layout, "step2");
  assert.equal(highlighted.has("root->step2"), true);
  assert.equal(highlighted.has("step2->step2a"), true);
  assert.equal(highlighted.has("root->step1"), false);
  assert.equal(formatIoValue({ ok: true }), '{\n  "ok": true\n}');
});

test("a change while a run writes without a pause is read again, one read at a time", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  let reads = 0, finish;
  const live = createLiveReader(() => { reads += 1; return new Promise((resolve) => { finish = resolve; }); });
  const off = subscribeRunDagUpdate((sessionId) => { if (sessionId === "s1") live.request(); });
  emitRunDagUpdate("s2");
  t.mock.timers.tick(1_000);
  assert.equal(reads, 0, "another conversation's change reads nothing");
  // A change every 100 ms does not put the read off.
  for (let i = 0; i < 6; i += 1) { emitRunDagUpdate("s1"); t.mock.timers.tick(100); }
  assert.equal(reads, 1);
  t.mock.timers.tick(5_000);
  assert.equal(reads, 1, "no second read while the first is under way");
  finish();
  await settle();
  t.mock.timers.tick(500);
  assert.equal(reads, 2, "what changed during the read is read after it");
  off();
  finish();
  await settle();
  emitRunDagUpdate("s1");
  t.mock.timers.tick(500);
  assert.equal(reads, 2);

  const ends = [];
  const offEnd = subscribeRunDagTurnEnd((ev) => ends.push(ev));
  emitRunDagTurnEnd({ sessionId: "s1", msgId: "m1", type: "result" });
  offEnd();
  assert.deepEqual(ends.map((end) => end.type), ["result"]);
});
