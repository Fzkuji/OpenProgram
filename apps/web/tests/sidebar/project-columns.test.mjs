import test from 'node:test';
import assert from 'node:assert/strict';
import { layoutName, ProjectColumns } from '../../lib/projects/project-columns.ts';
import { steadyRecency, STEADY_SECONDS } from '../../lib/projects/steady-recency.ts';

const cards = (heights) => Object.entries(heights).map(([id, height]) => ({ id, height }));

test('a card that folds or grows leaves every other card in its column', () => {
  const columns = new ProjectColumns();
  const first = columns.arrange('/2', 2, cards({ a: 300, b: 100, c: 100, d: 100 }));
  assert.deepEqual(first, [['a'], ['b', 'c', 'd']]);
  assert.deepEqual(columns.arrange('/2', 2, cards({ a: 38, b: 100, c: 100, d: 100 })), first);
  assert.deepEqual(columns.arrange('/2', 2, cards({ a: 38, b: 2000, c: 100, d: 100 })), first);
  // A new one takes the shortest column, and the order within a column is the list's.
  assert.deepEqual(columns.arrange('/2', 2, cards({ e: 50, a: 38, d: 100, b: 100, c: 100 })), [['e', 'a'], ['d', 'b', 'c']]);
});

test('a card carried to another column stays there, and the arrows walk its own column', () => {
  const columns = new ProjectColumns();
  columns.arrange('/2', 2, cards({ a: 100, b: 100, c: 100, d: 100 }));
  assert.equal(columns.beside('a', 1), 'c');
  assert.equal(columns.beside('a', -1), undefined);
  columns.stand('a', 'b');
  assert.deepEqual(columns.arrange('/2', 2, cards({ a: 100, b: 100, c: 100, d: 100 })), [['c'], ['a', 'b', 'd']]);
});

test('the whole list keeps its columns over a restart, a filtered one does not', () => {
  const columns = new ProjectColumns();
  const all = cards({ a: 300, b: 100, c: 100 });
  const drawn = columns.arrange(layoutName('', 2, ''), 2, all);
  columns.arrange(layoutName('', 2, 'running'), 2, cards({ c: 100 }));
  const stored = columns.toStore();
  assert.deepEqual(Object.keys(JSON.parse(stored)), ['/2']);
  assert.equal(columns.toStore(), null, 'nothing changed since');
  assert.deepEqual(new ProjectColumns(stored).arrange('/2', 2, all), drawn);
  // Far too uneven by now, or not from here at all: shared out anew.
  assert.deepEqual(new ProjectColumns('{"/2":{"a":0,"b":0,"c":0}}').arrange('/2', 2, cards({ a: 900, b: 900, c: 900 })), [['a', 'c'], ['b']]);
  assert.deepEqual(new ProjectColumns('{"/2":{"a":7}}').arrange('/2', 2, cards({ a: 1 })), [['a'], []]);
  assert.deepEqual(new ProjectColumns('no').arrange('/2', 2, cards({ a: 1 })), [['a'], []]);
});

test('recordGrid walks visual columns in row-aligned squares mode', () => {
  const columns = new ProjectColumns();
  columns.recordGrid('/2?d=sq', 2, ['a', 'b', 'c', 'd', 'e']);
  assert.equal(columns.beside('a', 1), 'c');
  assert.equal(columns.beside('c', 1), 'e');
  assert.equal(columns.beside('b', 1), 'd');
  assert.equal(columns.beside('d', -1), 'b');
});

test('removing pinned cards or loose chats compacts left and never leaves a centered or blank leading column', () => {
  // Loose pinned chats pinned to col 0 placed project `a` in col 1; once loose chats
  // are unpinned, `a` must shift into col 0 instead of floating in the middle of 3 columns.
  const columns = new ProjectColumns();
  assert.deepEqual(
    columns.arrange('__pinned__/3', 3, [
      { id: 'chats', height: 90, column: 0 },
      { id: 'a', height: 220 },
    ]),
    [['chats'], ['a'], []],
  );
  assert.deepEqual(columns.arrange('__pinned__/3', 3, cards({ a: 220 })), [['a'], [], []]);
  const stored = columns.toStore();
  assert.equal(JSON.parse(stored)['__pinned__/3'].a, 0);

  // Re-pinning loose chats at col 0 rebalances `a` back into col 1 instead of stacking in col 0.
  assert.deepEqual(
    columns.arrange('__pinned__/3', 3, [
      { id: 'chats', height: 90, column: 0 },
      { id: 'a', height: 220 },
    ]),
    [['chats'], ['a'], []],
  );

  // Stored middle-only or interior-gap placements heal immediately on reload too.
  assert.deepEqual(
    new ProjectColumns('{"__pinned__/3":{"chats":0,"a":1}}').arrange('__pinned__/3', 3, cards({ a: 220 })),
    [['a'], [], []],
  );
  assert.deepEqual(
    new ProjectColumns('{"__pinned__/3":{"a":0,"b":2}}').arrange('__pinned__/3', 3, cards({ a: 150, b: 150 })),
    [['a'], ['b'], []],
  );
  // Empty column alongside stacked columns rebalances across all available columns.
  assert.deepEqual(
    new ProjectColumns('{"__pinned__/3":{"a":1,"b":1,"c":2,"d":2}}').arrange('__pinned__/3', 3, cards({ a: 100, b: 100, c: 100, d: 100 })),
    [['a', 'd'], ['b'], ['c']],
  );
  // Dragging to reorder in a 2-card 3-column section keeps both cards side-by-side from col 0.
  const two = new ProjectColumns();
  two.arrange('__pinned__/3', 3, cards({ a: 100, b: 100 }));
  two.stand('a', 'b');
  assert.deepEqual(two.arrange('__pinned__/3', 3, cards({ b: 100, a: 100 })), [['b'], ['a'], []]);
});

test('two projects that are active by turns do not change places', () => {
  const placed = steadyRecency();
  assert.equal(placed('a', 1000), 1000);
  assert.equal(placed('a', 1000 + STEADY_SECONDS), 1000);
  assert.equal(placed('a', 1001 + STEADY_SECONDS), 1001 + STEADY_SECONDS);
  assert.equal(placed('a', 500), 500, 'its newest chat was deleted');
});
