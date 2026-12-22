import assert from 'node:assert/strict';
import test from 'node:test';
import { existsSync, readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { fileURLToPath } from 'node:url';
const root = new URL('../../', import.meta.url);
registerHooks({ resolve(specifier, context, next) {
  const base = specifier.startsWith('@/') ? new URL(specifier.slice(2), root) : specifier.startsWith('.') ? new URL(specifier, context.parentURL) : null;
  if (base) for (const suffix of ['.ts', '/index.ts']) if (existsSync(fileURLToPath(base.href + suffix))) return { url: base.href + suffix, shortCircuit: true };
  return next(specifier, context);
} });
const C = await import('../../lib/workbench/json-canvas.ts');
const { describeFileFormat } = await import('../../lib/documents/file-formats.ts');

const sample = () => ({
  nodes: [
    { id: 'g', type: 'group', x: 0, y: 0, width: 500, height: 400, label: 'Results' },
    { id: 'a', type: 'file', file: 'paper/fig1.png', x: 20, y: 40, width: 200, height: 150 },
    { id: 'b', type: 'text', text: '# Plan\nnext', x: 600, y: 0, width: 200, height: 100, color: '4', obsidianOnly: { keep: true } },
    { id: 'z', type: 'text', text: 'no size' },
  ],
  edges: [{ id: 'e', fromNode: 'a', toNode: 'b', fromSide: 'right', toSide: 'left' }],
  extraTopLevel: 1,
});

test('a blank file is an empty workbench and anything not a canvas object is refused, never replaced', () => {
  assert.deepEqual(C.parseCanvas('').doc, { nodes: [], edges: [] });
  assert.deepEqual(C.parseCanvas('  \n').doc, { nodes: [], edges: [] });
  assert.equal(C.parseCanvas('{"nodes": [').doc, null);
  assert.equal(C.parseCanvas('[1,2]').doc, null);
  assert.equal(C.parseCanvas('{"nodes": {}}').doc, null);
  assert.deepEqual(C.parseCanvas('{}').doc, { nodes: [], edges: [] });
});

test('saving writes back fields and nodes the workbench does not use', () => {
  const parsed = C.parseCanvas(JSON.stringify(sample())).doc;
  const moved = C.moveNodes(parsed, ['b'], 10, 5);
  const again = JSON.parse(C.serializeCanvas(moved));
  assert.equal(again.extraTopLevel, 1);
  assert.deepEqual(again.nodes.find((n) => n.id === 'b').obsidianOnly, { keep: true });
  assert.deepEqual(again.nodes.find((n) => n.id === 'z'), { id: 'z', type: 'text', text: 'no size' });
  assert.deepEqual([again.nodes[2].x, again.nodes[2].y], [610, 5]);
  assert.match(C.serializeCanvas(moved), /^\{\n\t"nodes"/);
  assert.deepEqual(C.drawableNodes(parsed).map((n) => n.id), ['g', 'a', 'b']);
});

test('operations never change the document they were given', () => {
  const doc = sample();
  const before = JSON.stringify(doc);
  C.moveNodes(doc, ['a'], 5, 5);
  C.updateNode(doc, 'a', { width: 999 });
  C.removeNodes(doc, ['a']);
  C.bringToFront(doc, ['a']);
  C.addNodes(doc, [{ type: 'text', text: '', width: 10, height: 10 }], { x: 0, y: 0 });
  assert.equal(JSON.stringify(doc), before);
});

test('dragging a group takes along everything wholly inside it', () => {
  assert.deepEqual(C.dragSet(sample(), ['g']).sort(), ['a', 'g']);
  assert.deepEqual(C.dragSet(sample(), ['a']), ['a']);
});

test('removing a node removes the edges that touched it', () => {
  const next = C.removeNodes(sample(), ['b']);
  assert.deepEqual(next.nodes.map((n) => n.id), ['g', 'a', 'z']);
  assert.deepEqual(next.edges, []);
});

test('new nodes get fresh ids, land centred on the point and never exactly on one another', () => {
  const { doc, ids } = C.addNodes(sample(), [
    { type: 'file', file: 'x.pdf', width: 100, height: 200 },
    { type: 'file', file: 'y.pdf', width: 100, height: 200 },
    { type: 'group', width: 50, height: 50 },
  ], { x: 1000, y: 1000 });
  assert.equal(new Set(ids).size, 3);
  for (const id of ids) assert.match(id, /^[0-9a-f]{16}$/);
  const [x, y, group] = ids.map((id) => doc.nodes.find((n) => n.id === id));
  assert.deepEqual([x.x, x.y], [950, 900]);
  assert.deepEqual([y.x, y.y], [982, 932]);
  assert.equal(doc.nodes[0], group, 'a new group goes under everything');
  assert.equal(doc.nodes.at(-1), y);
});

test('a corner resize keeps the opposite corner and the minimum size', () => {
  const rect = { x: 100, y: 100, width: 200, height: 100 };
  assert.deepEqual(C.resizedRect(rect, 'se', 50, 20), { x: 100, y: 100, width: 250, height: 120 });
  assert.deepEqual(C.resizedRect(rect, 'nw', 50, 20), { x: 150, y: 120, width: 150, height: 80 });
  assert.deepEqual(C.resizedRect(rect, 'nw', 500, 500), { x: 300 - C.MIN_NODE_WIDTH, y: 200 - C.MIN_NODE_HEIGHT, width: C.MIN_NODE_WIDTH, height: C.MIN_NODE_HEIGHT });
});

test('to front lifts nodes but keeps groups beneath the cards', () => {
  const doc = sample();
  assert.deepEqual(C.bringToFront(doc, ['a']).nodes.map((n) => n.id), ['g', 'b', 'z', 'a']);
  const twoGroups = { ...doc, nodes: [{ ...doc.nodes[0], id: 'g2' }, ...doc.nodes] };
  assert.deepEqual(C.bringToFront(twoGroups, ['g2']).nodes.map((n) => n.id), ['g', 'g2', 'a', 'b', 'z']);
});

test('edges join two different nodes once, from the side facing the target', () => {
  const doc = sample();
  assert.equal(C.addEdge(doc, { fromNode: 'a', toNode: 'a' }), doc);
  assert.equal(C.addEdge(doc, { fromNode: 'a', toNode: 'b' }), doc);
  const next = C.addEdge(doc, { fromNode: 'b', toNode: 'a', toEnd: 'arrow' });
  assert.equal(next.edges.length, 2);
  assert.equal(next.edges[1].fromNode, 'b');
  const box = { x: 0, y: 0, width: 100, height: 100 };
  assert.deepEqual(['right', 'left', 'bottom', 'top'], [{ x: 300, y: 50 }, { x: -300, y: 60 }, { x: 50, y: 300 }, { x: 40, y: -300 }].map((p) => C.facingSide(box, p)));
});

test('card titles are the file name, the link host, the group label or the first line of a note', () => {
  const [g, a, b] = sample().nodes;
  assert.deepEqual([C.nodeTitle(g), C.nodeTitle(a), C.nodeTitle(b)], ['Results', 'fig1.png', 'Plan']);
  assert.equal(C.nodeTitle({ id: 'l', type: 'link', url: 'https://jsoncanvas.org/spec/1.0/', x: 0, y: 0, width: 1, height: 1 }), 'jsoncanvas.org');
});

test('a .canvas file opens as a workbench in the file viewer and its source stays editable text', () => {
  const format = describeFileFormat('notes/Board.canvas');
  assert.equal(format.richFormat, 'workbench');
  assert.equal(format.textEditable, true);
  const viewer = readFileSync(new URL('components/files/file-viewer.tsx', root), 'utf8');
  assert.match(viewer, /case "workbench":[\s\S]*<WorkbenchPreview source=\{activeText\}/);
  // The board itself must not reach into OpenProgram domain modules (only its
  // own workbench helpers and the shared UI primitives are allowed).
  const board = readFileSync(new URL('components/workbench/workbench.tsx', root), 'utf8');
  assert.doesNotMatch(board, /from "@\/(components\/(?!ui\/)|lib\/(?!workbench\/))/);
});
