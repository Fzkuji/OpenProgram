import { describe, expect, it } from 'vitest';
import { applyListFrame, conversationItems, EMPTY_LIST } from '../../src/screens/repl/conversationList.js';

const NOW = 1_000_000;
const frame = (type: string, data: unknown, extra = {}) => ({ type, data, ...extra }) as never;
const rows = [
  { id: 'a', title: 'Alpha', project: 'Web', updated_at: NOW - 60 },
  { id: 'b', title: 'Beta', project: 'Runs', machine_id: 'omen', updated_at: NOW - 10 },
  { id: 'c', title: 'Gamma', project: 'Web', updated_at: NOW - 7200, status: 'needs_input' },
];
const list = applyListFrame(applyListFrame(EMPTY_LIST, frame('sessions_list', rows)),
  frame('machines', { items: [{ id: 'local', name: 'x' }, { id: 'omen', name: 'Omen', status: { state: 'error' } }] }));

describe('the /resume list', () => {
  it('groups by computer and project, with what needs the user first', () => {
    expect(conversationItems(list, NOW).map((item) => [item.section, item.label, item.description])).toEqual([
      ['Needs you', 'Gamma', 'Waiting for you · This computer › Web · 2 h ago'],
      ['This computer › Web', 'Alpha', '1 min ago'],
      ['Omen (not connected) › Runs', 'Beta', 'just now'],
    ]);
  });

  it('follows runs, updates and deletions; a broadcast page is no list', () => {
    const running = applyListFrame(list, frame('running_task', { session_id: 'a' }));
    expect(conversationItems(running, NOW)[1]!.description).toBe('Running · 1 min ago');
    expect(applyListFrame(running, frame('running_task', { session_id: 'a' }))).toBe(running);
    expect(applyListFrame(running, frame('running_task_clear', { session_id: 'a' })).running.size).toBe(0);
    const renamed = applyListFrame(list, frame('session_updated', { id: 'a', title: 'New' }));
    expect(renamed.rows).toEqual([{ id: 'a', title: 'New' }, rows[1], rows[2]]);
    expect(applyListFrame(list, frame('sessions_list', [rows[1]], { broadcast: true }))).toBe(list);
    expect(applyListFrame(list, frame('session_deleted', undefined, { session_id: 'b' })).rows).toHaveLength(2);
    expect(applyListFrame(list, frame('stats', {}))).toBe(list);
  });
});
