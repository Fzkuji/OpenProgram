// Which project an application opens on when none was named.
import assert from 'node:assert/strict';
import test from 'node:test';
import { projectToOpenOn } from '../../lib/applications/launch-project.ts';

const projects = ['a', 'b'].map((id) => ({ id, name: id, path: `/${id}` }));

test('the open chat\'s project, when its folder is on this computer', () => {
  assert.equal(projectToOpenOn('b', { projects, bindings: ['a'] }), 'b');
});

test('for a chat on another computer the only one used before, and otherwise it asks', () => {
  assert.equal(projectToOpenOn('remote', { projects, bindings: ['a'] }), 'a');
  assert.equal(projectToOpenOn('remote', { projects, bindings: ['a', 'b'] }), null);
  assert.equal(projectToOpenOn('remote', { projects, bindings: [] }), null);
  assert.equal(projectToOpenOn(undefined, { projects, bindings: [] }), null);
});
