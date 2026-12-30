/** /undo, /redo, and interactive /tree DAG branch switcher in the TUI. */
import { describe, expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { formatTurnRevertOutcome } from '../../src/commands/turnUndo.js';
import { buildTreeRows, resolveTreeBranchTarget } from '../../src/screens/repl/panels/TreePanel.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

describe('formatTurnRevertOutcome', () => {
  it('summarizes reverted and reapplied files with clear hints', () => {
    const reverted = formatTurnRevertOutcome('revert', {
      status: 'committed',
      reverted_paths: ['/repo/src/a.ts', '/repo/src/b.ts'],
      observed: ['/repo/gen.txt'],
    });
    expect(reverted).toContain('Reverted 2 files from the last turn: a.ts, b.ts.');
    expect(reverted).toContain('Left untouched (changed by commands): gen.txt');
    expect(reverted).toContain('/redo');

    const reapplied = formatTurnRevertOutcome('reapply', {
      status: 'committed',
      reapplied_paths: ['/repo/src/a.ts'],
    });
    expect(reapplied).toContain('Reapplied 1 file: a.ts.');
    expect(reapplied).toContain('/undo');
  });

  it('reports conflicts, blocked branches, and empty reverts clearly', () => {
    expect(formatTurnRevertOutcome('revert', { status: 'committed', reverted_paths: [] }))
      .toContain('No file edits to revert');
    expect(formatTurnRevertOutcome('revert', { status: 'blocked', errors: ['run_active'] }))
      .toContain('running on this branch');
    expect(formatTurnRevertOutcome('revert', { status: 'error', conflicts: ['/repo/c.ts'] }))
      .toContain('c.ts');
  });
});

describe('buildTreeRows', () => {
  it('renders Unicode DAG branch guides, filters tool calls, and marks HEAD and branch tips', () => {
    const now = 1_700_000_600_000;
    const rows = buildTreeRows({
      session_id: 's1',
      active: 'a2_main',
      trunk_head: 'a2_main',
      branches: [
        { head_msg_id: 'a2_main', name: 'main', is_named: true, active: true, created_at: 1_700_000_480 },
        { head_msg_id: 'a2_alt', name: 'jwt-exp', is_named: true, active: false, created_at: 1_700_000_300 },
      ],
      graph: [
        { id: 'root', predecessor: '', caller: '', role: 'user', display: 'root', preview: 'ROOT' },
        { id: 'u1', predecessor: 'root', caller: 'ROOT', role: 'user', preview: 'Refactor auth', _lane: 0 },
        { id: 't1', predecessor: 'u1', caller: 'a1', role: 'tool', preview: 'edit auth.ts', _lane: 0 },
        { id: 'a1', predecessor: 'u1', caller: '', role: 'assistant', preview: 'Updated middleware', _lane: 0 },
        { id: 'u2_main', predecessor: 'a1', caller: 'ROOT', role: 'user', preview: 'Add rate limit', _lane: 0 },
        { id: 'a2_main', predecessor: 'u2_main', caller: '', role: 'assistant', preview: 'Added limiter', created_at: 1_700_000_480, _lane: 0 },
        { id: 'u2_alt', predecessor: 'a1', caller: 'ROOT', role: 'user', preview: 'Try JWT', _lane: 1 },
        { id: 'a2_alt', predecessor: 'u2_alt', caller: '', role: 'assistant', preview: 'Switched to JWT', created_at: 1_700_000_300, _lane: 1 },
      ],
    }, now);

    // Tool call t1 and root are filtered out.
    expect(rows.map((r) => r.msgId)).toEqual(['u1', 'a1', 'u2_main', 'a2_main', 'u2_alt', 'a2_alt']);
    expect(rows[0]!.label).toBe('[You] Refactor auth');
    expect(rows[1]!.label).toBe('[AI] Updated middleware');
    expect(rows[2]!.label).toBe('├─ [You] Add rate limit');
    expect(rows[3]!.label).toBe('│ [AI] Added limiter');
    expect(rows[3]!.isHead).toBe(true);
    expect(rows[3]!.description).toContain('[main] · HEAD');
    expect(rows[4]!.label).toBe('└─ [You] Try JWT');
    expect(rows[5]!.label).toBe('  [AI] Switched to JWT');
    expect(rows[5]!.isBranchTip).toBe(true);
    expect(rows[5]!.description).toContain('[jwt-exp] · tip');
  });

  it('falls back to rendering branch tips when graph is omitted', () => {
    const rows = buildTreeRows({
      active: 'h1',
      branches: [
        { head_msg_id: 'h1', name: 'main', is_named: true, active: true },
        { head_msg_id: 'h2', name: 'fix-bug', is_named: true, active: false },
      ],
    });
    expect(rows).toHaveLength(2);
    expect(rows[0]!.label).toBe('├─ main');
    expect(rows[0]!.isHead).toBe(true);
    expect(rows[1]!.label).toBe('└─ fix-bug');
    expect(rows[1]!.isHead).toBe(false);
  });
});

describe('resolveTreeBranchTarget', () => {
  const payload = {
    active: 'aaaa1111',
    branches: [
      { head_msg_id: 'aaaa1111', name: 'main', is_named: true, active: true },
      { head_msg_id: 'bbbb2222', name: 'feat-branch', is_named: true, active: false },
      { head_msg_id: 'bbbb3333', name: 'hotfix', is_named: true, active: false },
    ],
  };

  it('resolves branch names, case-insensitive names, exact IDs, and unique ID prefixes', () => {
    expect(resolveTreeBranchTarget('feat-branch', payload)).toEqual({
      ok: true, headMsgId: 'bbbb2222', label: 'feat-branch', isHead: false,
    });
    expect(resolveTreeBranchTarget('FEAT-BRANCH', payload)).toEqual({
      ok: true, headMsgId: 'bbbb2222', label: 'feat-branch', isHead: false,
    });
    expect(resolveTreeBranchTarget('main', payload)).toEqual({
      ok: true, headMsgId: 'aaaa1111', label: 'main', isHead: true,
    });
    expect(resolveTreeBranchTarget('bbbb2', payload)).toEqual({
      ok: true, headMsgId: 'bbbb2222', label: 'feat-branch', isHead: false,
    });
  });

  it('reports ambiguous prefixes and unknown branch targets cleanly', () => {
    expect(resolveTreeBranchTarget('bbbb', payload)).toEqual({
      ok: false,
      reason: 'ambiguous',
      matches: ['feat-branch (bbbb2222)', 'hotfix (bbbb3333)'],
    });
    expect(resolveTreeBranchTarget('no-such-branch', payload)).toEqual({
      ok: false,
      reason: 'not_found',
    });
  });
});

describe('interactive /undo, /redo, and /tree in REPL', () => {
  it('/undo reverts the last turn with file edits and /redo reapplies it', async () => {
    workerRoutes({
      'POST /api/chat/rewind_points': {
        points: [{ msg_id: 'u1', assistant_msg_id: 'a1', file_count: 2, files_affected: ['/p/a.ts', '/p/b.ts'] }],
      },
    });
    const { view, sendText, messages, emit } = interactive();
    try {
      await sendText('/undo');
      await vi.waitFor(() => expect(messages('revert_turn')).toHaveLength(1));
      const revertReq = messages('revert_turn')[0]!;
      expect(revertReq).toMatchObject({ action: 'revert_turn', session_id: 'selected', msg_id: 'a1' });
      emit({
        type: 'revert_turn_result',
        data: {
          session_id: 'selected',
          msg_id: 'a1',
          request_id: revertReq.request_id,
          action: 'revert_turn',
          status: 'committed',
          reverted_paths: ['/p/a.ts', '/p/b.ts'],
        },
      });
      await vi.waitFor(() => expect(output(view)).toContain('Reverted 2 files from the last turn: a.ts, b.ts.'));
      expect(output(view)).toContain('/redo');

      await sendText('/redo');
      await vi.waitFor(() => expect(messages('reapply_turn')).toHaveLength(1));
      const reapplyReq = messages('reapply_turn')[0]!;
      expect(reapplyReq).toMatchObject({ action: 'reapply_turn', session_id: 'selected', msg_id: 'a1' });
      emit({
        type: 'reapply_turn_result',
        data: {
          session_id: 'selected',
          msg_id: 'a1',
          request_id: reapplyReq.request_id,
          action: 'reapply_turn',
          status: 'committed',
          reapplied_paths: ['/p/a.ts', '/p/b.ts'],
        },
      });
      await vi.waitFor(() => expect(output(view)).toContain('Reapplied 2 files: a.ts, b.ts.'));
    } finally { view.unmount(); }
  });

  it('/tree visualizes the DAG branches and checks out the selected branch on Enter', async () => {
    const { view, sendText, messages, emit } = interactive();
    try {
      await sendText('/tree');
      await vi.waitFor(() => expect(messages('list_branches')).toHaveLength(1));
      const req = messages('list_branches')[0]!;
      expect(req).toMatchObject({
        action: 'list_branches',
        session_id: 'selected',
        include_graph: true,
        graph_visible: true,
      });
      emit({
        type: 'branches_list',
        data: {
          request_id: req.request_id,
          session_id: 'selected',
          active: 'a1',
          branches: [
            { head_msg_id: 'a1', name: 'main', is_named: true, active: true },
            { head_msg_id: 'a2', name: 'experiment', is_named: true, active: false },
          ],
          graph: [
            { id: 'u1', predecessor: '', caller: 'ROOT', role: 'user', preview: 'Start feature', _lane: 0 },
            { id: 'a1', predecessor: 'u1', caller: '', role: 'assistant', preview: 'Main reply', _lane: 0 },
            { id: 'a2', predecessor: 'u1', caller: '', role: 'assistant', preview: 'Experiment reply', _lane: 1 },
          ],
        },
      });
      await view.settle();
      const shown = screen(view);
      expect(shown).toContain('Conversation tree (2 branches)');
      expect(shown).toContain('[main]');
      expect(shown).toContain('[experiment]');
      expect(shown).toContain('├─ [AI] Main reply');
      expect(shown).toContain('└─ [AI] Experiment reply');

      // Navigate down to `a2` (row index 2) and press Enter to checkout.
      await view.type(KEYS.down);
      await view.type(KEYS.down);
      await view.type(KEYS.enter);
      await vi.waitFor(() => expect(messages('checkout_branch')).toHaveLength(1));
      expect(messages('checkout_branch')[0]).toMatchObject({
        action: 'checkout_branch',
        session_id: 'selected',
        head_msg_id: 'a2',
      });
      // Unmounting TreePanel informs the Worker that graph view closed.
      expect(messages('list_branches').some((m) => m.graph_visible === false)).toBe(true);
    } finally { view.unmount(); }
  });

  it('/undo queries /api/chat/rewind_points when transcript assistant rows lack embedded turnFiles', async () => {
    workerRoutes({
      'POST /api/chat/rewind_points': {
        points: [
          { msg_id: 'u2', assistant_msg_id: 'a2', file_count: 0, files_affected: [] },
          { msg_id: 'u1', assistant_msg_id: 'a1', file_count: 2, files_affected: ['/p/a.ts', '/p/b.ts'] },
        ],
      },
    });
    const { view, sendText, messages, emit } = interactive();
    try {
      // Populate transcript with a settled Q&A assistant turn `a2` that has no turnFiles.
      emit({
        type: 'transcript_page',
        data: {
          session_id: 'selected',
          revision: 1,
          turns: [
            {
              turn_id: 'u1',
              rows: [
                { id: 'u1', role: 'user', text: 'Edit files', status: 'done' },
                { id: 'a1', role: 'assistant', text: 'Edited a.ts and b.ts', status: 'done' },
              ],
            },
            {
              turn_id: 'u2',
              rows: [
                { id: 'u2', role: 'user', text: 'What did you change?', status: 'done' },
                { id: 'a2', role: 'assistant', text: 'Only two files.', status: 'done' },
              ],
            },
          ],
        },
      });
      await view.settle();

      await sendText('/undo');
      await vi.waitFor(() => expect(messages('revert_turn')).toHaveLength(1));
      // Must pick `a1` (which has file_count: 2 in rewind_points), NOT `a2` (0-edit Q&A turn).
      expect(messages('revert_turn')[0]).toMatchObject({
        action: 'revert_turn',
        session_id: 'selected',
        msg_id: 'a1',
      });
    } finally { view.unmount(); }
  });

  it('/tree <branch_name> resolves branch name via list_branches before checkout_branch and reports unknown targets', async () => {
    const { view, sendText, messages, emit } = interactive();
    try {
      await sendText('/tree feat-branch');
      await vi.waitFor(() => expect(messages('list_branches')).toHaveLength(1));
      const req1 = messages('list_branches')[0]!;
      expect(req1).toMatchObject({
        action: 'list_branches',
        session_id: 'selected',
        include_graph: false,
      });
      emit({
        type: 'branches_list',
        data: {
          request_id: req1.request_id,
          session_id: 'selected',
          active: 'a1',
          branches: [
            { head_msg_id: 'a1', name: 'main', is_named: true, active: true },
            { head_msg_id: 'a2_head_id', name: 'feat-branch', is_named: true, active: false },
          ],
        },
      });
      await vi.waitFor(() => expect(messages('checkout_branch')).toHaveLength(1));
      expect(messages('checkout_branch')[0]).toMatchObject({
        action: 'checkout_branch',
        session_id: 'selected',
        head_msg_id: 'a2_head_id',
      });

      // Unknown branch target prints a clear error and never calls checkout_branch.
      await sendText('/tree does-not-exist');
      await vi.waitFor(() => expect(messages('list_branches')).toHaveLength(2));
      const req2 = messages('list_branches')[1]!;
      emit({
        type: 'branches_list',
        data: {
          request_id: req2.request_id,
          session_id: 'selected',
          active: 'a1',
          branches: [
            { head_msg_id: 'a1', name: 'main', is_named: true, active: true },
          ],
        },
      });
      await vi.waitFor(() => expect(output(view)).toContain('No branch matches "does-not-exist"'));
      expect(messages('checkout_branch')).toHaveLength(1);
    } finally { view.unmount(); }
  });
});
