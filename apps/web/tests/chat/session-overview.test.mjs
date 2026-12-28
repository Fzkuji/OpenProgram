import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader();

const {
  mergeLiveSessionArtifacts,
  resolveOverviewFileTarget,
  safeHttpUrl,
} = await import("../../lib/chat/session-overview.ts");

test("safeHttpUrl accepts http/https and rejects unsafe schemes", () => {
  assert.equal(safeHttpUrl("https://example.com/docs."), "https://example.com/docs");
  assert.equal(safeHttpUrl("http://localhost:8080/a"), "http://localhost:8080/a");
  assert.equal(safeHttpUrl("javascript:alert(1)"), "");
  assert.equal(safeHttpUrl("file:///etc/passwd"), "");
});

test("mergeLiveSessionArtifacts merges server snapshot with live tool blocks, newest first", () => {
  const base = {
    session_id: "s1",
    outputs: [
      { path: "/repo/old.ts", name: "old.ts", tool: "write", updated_at: 10 },
      { path: "/repo/first.ts", name: "first.ts", tool: "write", updated_at: 5 },
    ],
    sources: [
      { kind: "file", target: "/repo/README.md", label: "README.md", tool: "read", updated_at: 5 },
      { kind: "url", target: "https://example.com/docs", label: "Docs", tool: "web_search", updated_at: 6 },
    ],
    subagents: [
      { id: "exec-1", label: "Worker 1", status: "running", head_msg_id: "h1", session_id: "sub-1", updated_at: 8 },
    ],
    project_id: "p1",
    project_path: "/repo",
  };

  const liveRows = [
    {
      id: "m1",
      role: "assistant",
      created_at: 20,
      blocks: [
        { type: "tool", tool: "edit", input: JSON.stringify({ file_path: "/repo/first.ts" }) },
        { type: "tool", tool: "apply_patch", input: JSON.stringify({ patch: "*** Update File: /repo/patched.py" }) },
        { type: "tool", tool: "read_file", input: JSON.stringify({ path: "/repo/README.md" }) },
        { type: "tool", tool: "web_fetch", input: JSON.stringify({ url: "https://example.com/guide" }) },
        { type: "tool", tool: "web_search", result: "Example Docs — https://example.com/docs\nhttps://example.org/ref" },
        { type: "tool", tool: "fetch_url", input: JSON.stringify({ url: "javascript:void(0)" }) },
      ],
    },
    {
      id: "m2",
      role: "assistant",
      created_at: 25,
      attach: { execution_id: "exec-1", label: "Worker 1", result_status: "completed", head_id: "h1", session_id: "sub-1" },
    },
  ];

  const branches = [
    { branchId: "b-sub", head: "h2", name: "Sub branch", active: true, updatedAt: 30, subAgent: true },
    { branchId: "b-main", head: "h0", name: "main", active: false, updatedAt: 1, subAgent: false },
  ];

  const merged = mergeLiveSessionArtifacts(base, liveRows, branches);

  assert.deepEqual(merged.outputs.map((o) => o.path), ["/repo/patched.py", "/repo/first.ts", "/repo/old.ts"]);
  assert.equal(merged.outputs[1].tool, "edit");
  assert.deepEqual(merged.sources.map((s) => s.target), [
    "https://example.org/ref",
    "https://example.com/docs",
    "https://example.com/guide",
    "/repo/README.md",
  ]);
  const docs = merged.sources.find((s) => s.target === "https://example.com/docs");
  assert.equal(docs.label, "Example Docs");
  assert.equal(merged.subagents.length, 2);
  assert.equal(merged.subagents.find((s) => s.id === "exec-1").status, "completed");
  assert.equal(merged.subagents.find((s) => s.id === "b-sub").status, "active");
});

test("resolveOverviewFileTarget resolves project-relative and inside-root absolute paths", () => {
  const project = { id: "proj-1", path: "/Users/dev/app" };
  assert.deepEqual(resolveOverviewFileTarget("src/index.ts", project), { projectId: "proj-1", path: "src/index.ts" });
  assert.deepEqual(resolveOverviewFileTarget("/Users/dev/app/src/a.ts", project), { projectId: "proj-1", path: "src/a.ts" });
  assert.equal(resolveOverviewFileTarget("/etc/passwd", project), null);
  assert.equal(resolveOverviewFileTarget("../outside.ts", project), null);
  assert.equal(resolveOverviewFileTarget("src/a.ts", null), null);
});
