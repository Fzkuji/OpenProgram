import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { backendResourceRows, groupSessionResources, sessionResourceRows } from "../../../lib/chat/resources/session-resources.ts";
import { pinnedKindFor, pinnedResourceUrl, webAddress, workbenchFileName } from "../../../lib/chat/resources/pinned-resources.ts";

const read = (path) => readFileSync(new URL(`../../../${path}`, import.meta.url), "utf8");

test("a pinned workbench or file is a resource row of its own kind, listed first", () => {
  const rows = backendResourceRows([
    { id: "u1", session_id: "s", kind: "machine", title: "VM", target: "vm", status: "attached", source: "usage" },
    { id: "p1", session_id: "s", kind: "file", title: "a.pdf", target: "docs/a.pdf", status: "open", source: "pinned", project_id: "proj" },
    { id: "p2", session_id: "s", kind: "workbench", title: "Board.canvas", target: "workbenches/Board.canvas", status: "open", source: "pinned", project_id: "proj" },
  ], "s");
  const board = rows.find(row => row.sourceId === "p2");
  assert.equal(board.id, "pinned:p2");
  assert.equal(board.source, "pinned");
  assert.equal(board.projectId, "proj");
  assert.equal(board.target, "workbenches/Board.canvas");
  const listed = sessionResourceRows([], rows, "s");
  assert.deepEqual(groupSessionResources(listed).map(group => group.key), ["workbench", "file", "machine"]);
  assert.deepEqual(sessionResourceRows([], rows, "other"), [], "another conversation does not list them");
});

test("a typed workbench name becomes one safe file name", () => {
  assert.equal(workbenchFileName("Paper ideas"), "Paper ideas.canvas");
  assert.equal(workbenchFileName("论文 / 想法.canvas"), "论文 想法.canvas");
  assert.equal(workbenchFileName("../../etc"), "etc.canvas");
  assert.equal(workbenchFileName("   "), "Workbench.canvas");
  assert.equal(workbenchFileName("a:b*c?"), "a b c.canvas");
});

test("a .canvas file is pinned as a workbench, anything else as a file", () => {
  assert.equal(pinnedKindFor("plans/demo.canvas"), "workbench");
  assert.equal(pinnedKindFor("plans/demo.CANVAS"), "workbench");
  assert.equal(pinnedKindFor("docs/a.pdf"), "file");
});

test("only http(s) addresses open as webpages; a bare host gets https", () => {
  assert.equal(webAddress("example.com/x"), "https://example.com/x");
  assert.equal(webAddress("http://localhost:3000"), "http://localhost:3000/");
  assert.equal(webAddress("https://"), null);
  assert.equal(webAddress("javascript:alert(1)"), null);
  assert.equal(webAddress("file:///etc/passwd"), null);
  assert.equal(webAddress("hello"), null);
});

test("pinned rows are added and removed through the conversation's resources route", () => {
  assert.equal(pinnedResourceUrl("a b"), "/api/session/a%20b/resources/pinned");
  assert.equal(pinnedResourceUrl("s", "r/1"), "/api/session/s/resources/pinned/r%2F1");
});

test("the Resources panel has an Add menu, opens pinned files and can remove them", () => {
  const panel = read("components/session-resources/session-resources-panel.tsx");
  assert.match(panel, /<AddResourceMenu sessionId=\{sessionId\} \/>/);
  assert.match(panel, /<AddResourceMenu sessionId=\{sessionId\} variant="empty" \/>/, "an empty panel shows the choices themselves");
  assert.match(panel, /row\.source === "pinned"[\s\S]*openFileTab\(row\.projectId, row\.target\)/);
  assert.match(panel, /method: "DELETE"/);
  const menu = read("components/session-resources/add-resource-menu.tsx");
  for (const entry of ["New workbench", "File or workbench", "Webpage"]) assert.ok(menu.includes(entry), entry);
  assert.match(menu, /attachWebTabResource/, "a webpage is the open page itself, attached to the conversation");
});

test("the board asks for names in place: Electron has no window.prompt", () => {
  assert.doesNotMatch(read("components/workbench/workbench.tsx"), /window\.prompt\(/);
});

test("the resource hook builds its view from the slices it subscribes to", () => {
  // With the React Compiler on, a view read from getState() inside the hook
  // is cached on the first render: the panel stayed empty until it remounted.
  const hook = read("lib/chat/resources/use-session-resources.ts");
  assert.match(hook, /sessionResourceView\(sessionId, \{ rows, snapshotComplete, snapshotFailed, connected, viewedBranch \}\)/);
});
