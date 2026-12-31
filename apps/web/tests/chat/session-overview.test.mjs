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

  const merged = mergeLiveSessionArtifacts(base, liveRows);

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
  assert.deepEqual(merged.subagents.map((s) => [s.id, s.status]), [["exec-1", "completed"]]);
});

test("a sub-agent folded into its reply is listed once, with the state of its card", () => {
  const base = { outputs: [], sources: [], subagents: [
    { id: "job-1", label: "scout", status: "queued", job_id: "job-1", card_id: "c1", anchor_id: "a1", updated_at: 1 },
  ] };
  const attach = (status, head) => ({ job_id: "job-1", execution_id: "job-1", label: "scout", status, head_id: head });
  const reply = (status, head) => ({ id: "a1", role: "assistant", attachCards: [{ id: "c1", role: "assistant", attach: attach(status, head) }] });
  const running = mergeLiveSessionArtifacts(base, [reply("running", null)]).subagents;
  assert.deepEqual(running.map((s) => [s.id, s.status, s.card_id, s.anchor_id]), [["job-1", "running", "c1", "a1"]]);
  assert.deepEqual(mergeLiveSessionArtifacts(base, [reply("completed", "h1")]).subagents.map((s) => [s.status, s.head_msg_id]), [["completed", "h1"]]);
});

test("a card that gets its branch later stays one entry", () => {
  const base = { outputs: [], sources: [], subagents: [{ id: "c1", label: "scout", status: "running", card_id: "c1", updated_at: 1 }] };
  const row = { id: "c1", role: "assistant", attach: { label: "scout", status: "completed", head_id: "h1" } };
  assert.deepEqual(mergeLiveSessionArtifacts(base, [row]).subagents.map((s) => [s.id, s.status]), [["h1", "completed"]]);
});

test("resolveOverviewFileTarget resolves project-relative and inside-root absolute paths", () => {
  const project = { id: "proj-1", path: "/Users/dev/app" };
  assert.deepEqual(resolveOverviewFileTarget("src/index.ts", project), { projectId: "proj-1", path: "src/index.ts" });
  assert.deepEqual(resolveOverviewFileTarget("/Users/dev/app/src/a.ts", project), { projectId: "proj-1", path: "src/a.ts" });
  assert.equal(resolveOverviewFileTarget("/etc/passwd", project), null);
  assert.equal(resolveOverviewFileTarget("../outside.ts", project), null);
  assert.equal(resolveOverviewFileTarget("src/a.ts", null), null);
});
