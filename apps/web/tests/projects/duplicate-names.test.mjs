import assert from 'node:assert/strict';
import test from 'node:test';
import { duplicateNamePrefixes, machineNamePrefixes, projectMachineName, projectTitles } from '../../lib/projects/duplicate-names.ts';

test('a name used once gets no prefix', () => {
  const prefixes = duplicateNamePrefixes([
    { id: 'a', name: 'ICDM 2026', path: '/Users/me/Projects/Conferences/ICDM 2026' },
    { id: 'b', name: 'NeurIPS 2026', path: '/Users/me/Projects/Conferences/NeurIPS 2026' },
  ]);
  assert.equal(prefixes.size, 0);
});

test('same-named projects get their differing parent folder', () => {
  const prefixes = duplicateNamePrefixes([
    { id: 'a', name: 'NeurIPS 2026', path: '/Users/me/Projects/Conferences/NeurIPS 2026' },
    { id: 'b', name: 'neurips 2026', path: '/Users/me/Dropbox/NeurIPS 2026' },
  ]);
  assert.equal(prefixes.get('a'), 'Conferences');
  assert.equal(prefixes.get('b'), 'Dropbox');
});

test('equal parents reach further up until they differ', () => {
  const prefixes = duplicateNamePrefixes([
    { id: 'a', name: 'paper', path: '/work/a/drafts/paper' },
    { id: 'b', name: 'paper', path: '/work/b/drafts/paper' },
  ]);
  assert.equal(prefixes.get('a'), 'a/drafts');
  assert.equal(prefixes.get('b'), 'b/drafts');
});

const MACHINES = [{ id: 'local', name: 'This computer' }, { id: 'studio', name: 'Mac Studio' }];

test('a project is named after its computer in Settings, else as the server calls it, and not at all on this one', () => {
  assert.equal(projectMachineName({ id: 'home', name: 'Home', is_default: true, machine_id: 'studio' }, MACHINES), null);
  assert.equal(projectMachineName({ id: 'a', name: 'App', machine_id: 'local' }, MACHINES), null);
  assert.equal(projectMachineName({ id: 'b', name: 'App', machine_id: 'studio', machine_name: 'Old' }, MACHINES), 'Mac Studio');
  assert.equal(projectMachineName({ id: 'c', name: 'App', machine_id: 'node-1', machine_name: 'Office Linux' }, MACHINES), 'Office Linux');
  assert.equal(projectMachineName({ id: 'd', name: 'App', machine_id: 'gone' }, MACHINES), 'gone');
});

test('a parent folder is added only between projects of one computer', () => {
  const projects = [
    { id: 'l1', name: 'OpenProgram', path: '/Users/me/Work/OpenProgram' },
    { id: 'l2', name: 'openprogram', path: '/Users/me/Lab/openprogram', machine_id: 'local' },
    { id: 'r1', name: 'OpenProgram', path: '/Users/studio/Code/OpenProgram', machine_id: 'studio' },
    { id: 'r2', name: 'Docs', path: '/Users/studio/A/Docs', machine_id: 'studio' },
    { id: 'r3', name: 'Docs', path: '/Users/studio/B/Docs', machine_id: 'studio' },
  ];
  assert.deepEqual(Object.fromEntries(machineNamePrefixes(projects)), { l1: 'Work', l2: 'Lab', r2: 'A', r3: 'B' });
  assert.deepEqual([...projectTitles(projects, MACHINES).values()], [
    'Work / OpenProgram', 'Lab / openprogram', 'OpenProgram · Mac Studio', 'A / Docs · Mac Studio', 'B / Docs · Mac Studio',
  ]);
});
