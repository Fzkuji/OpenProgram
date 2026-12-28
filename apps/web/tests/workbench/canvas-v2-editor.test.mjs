import assert from "node:assert/strict";
import test from "node:test";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

const root = new URL("../../", import.meta.url);
registerHooks({
  resolve(specifier, context, next) {
    const base = specifier.startsWith("@/")
      ? new URL(specifier.slice(2), root)
      : specifier.startsWith(".")
        ? new URL(specifier, context.parentURL)
        : null;
    if (base) {
      for (const suffix of [".ts", "/index.ts"]) {
        if (existsSync(fileURLToPath(base.href + suffix))) {
          return { url: base.href + suffix, shortCircuit: true };
        }
      }
    }
    return next(specifier, context);
  },
});

const C = await import("../../lib/workbench/json-canvas.ts");
const E = await import("../../lib/workbench/workbench-export.ts");
const read = (path) => readFileSync(new URL(path, root), "utf8");

test("grid snap rounds values and rectangles to 24px increments while respecting minimums", () => {
  assert.equal(C.GRID_SIZE, 24);
  assert.equal(C.snapValue(0), 0);
  assert.equal(C.snapValue(11), 0);
  assert.equal(C.snapValue(13), 24);
  assert.equal(C.snapValue(-13), -24);
  assert.equal(C.snapValue(35, 16), 32);
  assert.deepEqual(
    C.snapRect({ x: 13, y: 35, width: 40, height: 10 }),
    { x: 24, y: 24, width: C.MIN_NODE_WIDTH, height: C.MIN_NODE_HEIGHT },
  );
});

test("computeSnapGuides snaps moving edges and centers within threshold and spans matching siblings", () => {
  const siblings = [
    { x: 100, y: 50, width: 200, height: 100 },
    { x: 400, y: 300, width: 100, height: 80 },
  ];
  // Left edge near sibling left edge (100 vs 104) and top near sibling top (53 vs 50).
  const snap1 = C.computeSnapGuides({ x: 104, y: 53, width: 120, height: 80 }, siblings, 6);
  assert.equal(snap1.dx, -4);
  assert.equal(snap1.dy, -3);
  assert.equal(snap1.guides.length, 2);
  assert.deepEqual(snap1.guides.find((g) => g.axis === "x"), { axis: "x", value: 100, from: 50, to: 150 });
  assert.deepEqual(snap1.guides.find((g) => g.axis === "y"), { axis: "y", value: 50, from: 100, to: 300 });

  // CenterX alignment (moving center 202 vs sibling center 200).
  const snapCenter = C.computeSnapGuides({ x: 152, y: 250, width: 100, height: 60 }, siblings, 6);
  assert.equal(snapCenter.dx, -2);
  assert.equal(snapCenter.dy, 0);
  assert.deepEqual(snapCenter.guides, [{ axis: "x", value: 200, from: 50, to: 310 }]);

  // Far away: no snap, no guides.
  const none = C.computeSnapGuides({ x: 900, y: 900, width: 100, height: 60 }, siblings, 6);
  assert.deepEqual(none, { dx: 0, dy: 0, guides: [] });
});

test("marquee helpers normalize inverted corners and find intersecting drawable nodes", () => {
  const rect = C.normalizeRect({ x: 300, y: 250 }, { x: 100, y: 50 });
  assert.deepEqual(rect, { x: 100, y: 50, width: 200, height: 200 });

  const doc = {
    nodes: [
      { id: "a", type: "text", text: "in", x: 0, y: 0, width: 150, height: 100 },
      { id: "b", type: "text", text: "inside", x: 120, y: 120, width: 50, height: 50 },
      { id: "c", type: "text", text: "outside", x: 400, y: 400, width: 100, height: 100 },
      { id: "bad", type: "text", text: "undrawable" },
    ],
    edges: [],
  };
  assert.deepEqual(C.nodesInRect(doc, rect), ["a", "b"]);
});

test("alignNodes aligns 2+ nodes across all six modes and preserves unknown fields", () => {
  const doc = {
    nodes: [
      { id: "a", type: "text", text: "A", x: 10, y: 20, width: 100, height: 60, custom: "keep-a" },
      { id: "b", type: "text", text: "B", x: 200, y: 100, width: 160, height: 80, custom: "keep-b" },
    ],
    edges: [],
  };
  assert.equal(C.alignNodes(doc, ["a"], "left"), doc, "needs 2+ nodes");

  const get = (d, id) => d.nodes.find((n) => n.id === id);
  const left = C.alignNodes(doc, ["a", "b"], "left");
  assert.deepEqual([get(left, "a").x, get(left, "b").x], [10, 10]);
  assert.equal(get(left, "a").custom, "keep-a");

  const right = C.alignNodes(doc, ["a", "b"], "right");
  assert.deepEqual([get(right, "a").x + 100, get(right, "b").x + 160], [360, 360]);

  const centerH = C.alignNodes(doc, ["a", "b"], "centerH");
  // shared bbox x: 10..360 -> center 185
  assert.deepEqual([get(centerH, "a").x + 50, get(centerH, "b").x + 80], [185, 185]);

  const top = C.alignNodes(doc, ["a", "b"], "top");
  assert.deepEqual([get(top, "a").y, get(top, "b").y], [20, 20]);

  const bottom = C.alignNodes(doc, ["a", "b"], "bottom");
  assert.deepEqual([get(bottom, "a").y + 60, get(bottom, "b").y + 80], [180, 180]);

  const centerV = C.alignNodes(doc, ["a", "b"], "centerV");
  // shared bbox y: 20..180 -> center 100
  assert.deepEqual([get(centerV, "a").y + 30, get(centerV, "b").y + 40], [100, 100]);
  assert.equal(doc.nodes[0].x, 10, "input doc must stay immutable");
});

test("distributeNodes spaces 3+ nodes evenly keeping outermost anchored", () => {
  const doc = {
    nodes: [
      { id: "a", type: "text", text: "A", x: 0, y: 0, width: 100, height: 40, tag: 1 },
      { id: "b", type: "text", text: "B", x: 110, y: 20, width: 100, height: 40, tag: 2 },
      { id: "c", type: "text", text: "C", x: 400, y: 300, width: 100, height: 40, tag: 3 },
    ],
    edges: [],
  };
  assert.equal(C.distributeNodes(doc, ["a", "b"], "horizontal"), doc, "needs 3+ nodes");
  const h = C.distributeNodes(doc, ["a", "b", "c"], "horizontal");
  // span = 500, totalSize = 300, gap = 100 -> x: 0, 200, 400
  assert.deepEqual(h.nodes.map((n) => n.x), [0, 200, 400]);
  assert.deepEqual(h.nodes.map((n) => n.tag), [1, 2, 3]);

  const v = C.distributeNodes(doc, ["a", "b", "c"], "vertical");
  // span = 340, totalSize = 120, gap = 110 -> y: 0, 150, 300
  assert.deepEqual(v.nodes.map((n) => n.y), [0, 150, 300]);
});

test("updateEdge and reverseEdge mutate nothing and preserve unknown edge fields", () => {
  const doc = {
    nodes: [
      { id: "a", type: "text", text: "A", x: 0, y: 0, width: 100, height: 60 },
      { id: "b", type: "text", text: "B", x: 300, y: 0, width: 100, height: 60 },
    ],
    edges: [
      { id: "e1", fromNode: "a", toNode: "b", fromSide: "right", toSide: "left", fromEnd: "none", toEnd: "arrow", color: "4", label: "uses", extra: { v: 2 } },
    ],
  };
  const updated = C.updateEdge(doc, "e1", { label: "calls", color: undefined, fromEnd: "arrow" });
  assert.equal(updated.edges[0].label, "calls");
  assert.equal("color" in updated.edges[0], false);
  assert.equal(updated.edges[0].fromEnd, "arrow");
  assert.deepEqual(updated.edges[0].extra, { v: 2 });
  assert.equal(doc.edges[0].label, "uses", "original unchanged");
  assert.equal(C.updateEdge(doc, "missing", { label: "x" }), doc);

  const reversed = C.reverseEdge(doc, "e1");
  assert.deepEqual(reversed.edges[0], {
    id: "e1",
    fromNode: "b",
    toNode: "a",
    fromSide: "left",
    toSide: "right",
    fromEnd: "arrow",
    toEnd: "none",
    color: "4",
    label: "uses",
    extra: { v: 2 },
  });
  assert.equal(C.reverseEdge(doc, "missing"), doc);
});

test("edgeMidpoint computes the exact cubic Bezier midpoint", () => {
  const a = { x: 0, y: 0 };
  const b = { x: 200, y: 100 };
  const mid = C.edgeMidpoint(a, "right", b, "left");
  assert.deepEqual(mid, { x: 100, y: 50 });
  const curved = C.edgeMidpoint({ x: 0, y: 0 }, "top", { x: 200, y: 0 }, "top");
  assert.ok(curved.y < 0, "top-to-top edge bows upward");
});

test("duplicateNodes and clipboard helpers clone nodes and internal edges with fresh ids", () => {
  const doc = {
    nodes: [
      { id: "g1", type: "group", label: "Group", x: 0, y: 0, width: 300, height: 200 },
      { id: "n1", type: "text", text: "One", x: 10, y: 20, width: 100, height: 60, meta: { ok: true } },
      { id: "n2", type: "text", text: "Two", x: 160, y: 20, width: 100, height: 60 },
      { id: "n3", type: "text", text: "External", x: 500, y: 20, width: 100, height: 60 },
    ],
    edges: [
      { id: "e_in", fromNode: "n1", toNode: "n2", label: "internal", custom: 7 },
      { id: "e_out", fromNode: "n2", toNode: "n3", label: "external" },
    ],
  };

  const clip = C.extractSubgraph(doc, ["n1", "n2", "g1"]);
  assert.equal(clip.nodes.length, 3);
  assert.equal(clip.edges.length, 1);
  assert.equal(clip.edges[0].label, "internal");

  const dup = C.duplicateNodes(doc, ["n1", "n2", "g1"]);
  assert.equal(dup.ids.length, 3);
  assert.equal(dup.doc.nodes.length, 7);
  assert.equal(dup.doc.edges.length, 3);
  assert.equal(dup.doc.nodes[0].type, "group", "duplicated groups stay under cards");
  for (const id of dup.ids) assert.ok(!["g1", "n1", "n2", "n3"].includes(id));
  const copiedN1 = dup.doc.nodes.find((n) => n.type === "text" && n.text === "One" && n.id !== "n1");
  assert.deepEqual([copiedN1.x, copiedN1.y], [42, 52]);
  assert.deepEqual(copiedN1.meta, { ok: true });
  const copiedEdge = dup.doc.edges[2];
  assert.equal(copiedEdge.custom, 7);
  assert.equal(copiedEdge.fromNode, copiedN1.id);

  assert.equal(C.parseClipboard(""), null);
  assert.equal(C.parseClipboard("{bad"), null);
  assert.equal(C.parseClipboard(JSON.stringify({ nodes: [], edges: [] })), null);
  const parsed = C.parseClipboard(JSON.stringify(clip));
  assert.equal(parsed.nodes.length, 3);

  const pastedAt = C.insertClipboard(doc, parsed, { at: { x: 1000, y: 1000 } });
  const pastedBox = C.boundsOf(pastedAt.doc.nodes.filter((n) => pastedAt.ids.includes(n.id)));
  assert.equal(Math.round(pastedBox.x + pastedBox.width / 2), 1000);
  assert.equal(Math.round(pastedBox.y + pastedBox.height / 2), 1000);
});

test("searchNodes filters across title, text, file, url, group label, and custom metadata", () => {
  const doc = {
    nodes: [
      { id: "g", type: "group", label: "Research Phase", x: 0, y: 0, width: 400, height: 300 },
      { id: "t", type: "text", text: "# Architecture\nUses JSON Canvas", x: 10, y: 10, width: 200, height: 100 },
      { id: "f", type: "file", file: "docs/spec.pdf", x: 220, y: 10, width: 200, height: 100 },
      { id: "l", type: "link", url: "https://jsoncanvas.org/docs", x: 10, y: 120, width: 200, height: 100 },
      { id: "s", type: "session", sessionId: "sess-42", title: "Release Notes", x: 220, y: 120, width: 200, height: 100 },
      { id: "term", type: "terminal", cwd: "/repo/apps/web", label: "Dev Server", x: 440, y: 10, width: 200, height: 100 },
    ],
    edges: [],
  };
  assert.deepEqual(C.searchNodes(doc, "").map((n) => n.id), ["term", "s", "l", "f", "t", "g"]);
  assert.deepEqual(C.searchNodes(doc, "research").map((n) => n.id), ["g"]);
  assert.deepEqual(C.searchNodes(doc, "canvas").map((n) => n.id), ["l", "t"]);
  assert.deepEqual(C.searchNodes(doc, "spec.pdf").map((n) => n.id), ["f"]);
  assert.deepEqual(C.searchNodes(doc, "release").map((n) => n.id), ["s"]);
  assert.deepEqual(C.searchNodes(doc, "/apps/web").map((n) => n.id), ["term"]);
  assert.equal(C.nodeTitle(doc.nodes.find((n) => n.id === "s")), "Release Notes");
  assert.equal(C.nodeTitle(doc.nodes.find((n) => n.id === "term")), "Dev Server");
});

test("exportCanvasSvg escapes XML/XSS payloads and sanitizes untrusted color attributes", () => {
  const malicious = {
    nodes: [
      { id: 'g"1', type: "group", label: 'Group <script>alert(1)</script> & "friends"', x: 0, y: 0, width: 600, height: 300, color: 'red" onclick="alert(1)' },
      { id: "n1", type: "text", text: "Hello <img src=x onerror=alert(1)> & 'world'\u0000", x: 20, y: 40, width: 240, height: 120, color: "3" },
      { id: "n2", type: "link", url: "https://example.com/?a=1&b=<2>", x: 320, y: 40, width: 240, height: 120, color: "5" },
    ],
    edges: [
      { id: "e1", fromNode: "n1", toNode: "n2", fromEnd: "arrow", toEnd: "arrow", label: "<edge> & \"label\"", color: "4" },
    ],
  };

  const dark = E.exportCanvasSvg(malicious, { theme: "dark", title: "My <Board>" });
  assert.match(dark, /^<svg xmlns="http:\/\/www\.w3\.org\/2000\/svg"/);
  assert.ok(!dark.includes("<script>"), "raw script tag must be escaped");
  assert.ok(!dark.includes("<img "), "raw img tag must be escaped");
  assert.ok(!dark.includes('onclick="alert(1)"'), "malicious color must not break out of attribute");
  assert.ok(!dark.includes("\u0000"), "control chars invalid in XML 1.0 must be stripped");
  assert.ok(dark.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
  assert.ok(dark.includes("&lt;edge&gt; &amp; &quot;label&quot;"));
  assert.ok(dark.includes("marker-start=\"url(#wb-export-arrow-4)\""));
  assert.ok(dark.includes("marker-end=\"url(#wb-export-arrow-4)\""));
  assert.ok(dark.includes("<title>My &lt;Board&gt;</title>"));

  const light = E.exportCanvasSvg({ nodes: [], edges: [] }, { theme: "light" });
  assert.ok(light.includes("Empty workbench"));
  assert.ok(light.includes('fill="white"'));

  const customKind = E.exportCanvasSvg(
    { nodes: [{ id: "s1", type: "session", title: "Chat", x: 0, y: 0, width: 200, height: 120 }], edges: [] },
    { nodeKindLabel: (n) => (n.type === "session" ? "SESSION" : "") },
  );
  assert.ok(customKind.includes(">SESSION</text>"));
});

test("workbench.tsx preserves clean boundaries, supportsLive hook, and zero raw radix imports", () => {
  const board = read("components/workbench/workbench.tsx");
  assert.match(board, /supportsLive\?:\s*\(node:\s*CanvasNode\)\s*=>\s*boolean/);
  assert.match(board, /const canLive = supportsLive \?\? isFileNode;/);
  assert.match(board, /else if \(canLive\(node\)\)/);
  assert.match(board, /single && canLive\(single\)/);
  assert.match(board, /nodeKindLabel\?:\s*\(node:\s*CanvasNode\)\s*=>\s*string/);
  for (const file of [
    "components/workbench/workbench.tsx",
    "components/workbench/workbench-edge-bar.tsx",
    "components/workbench/workbench-search.tsx",
    "components/workbench/workbench-minimap.tsx",
    "lib/workbench/workbench-export.ts",
  ]) {
    const src = read(file);
    assert.doesNotMatch(src, /from ["']@radix-ui\//, `${file} must not import @radix-ui directly`);
    assert.doesNotMatch(src, /from ["']@\/(components\/(?!ui\/)|lib\/(?!workbench\/|utils["']))/, `${file} must stay host-free`);
  }
});
