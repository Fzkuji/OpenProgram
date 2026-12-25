/** The line about a turn that waits for a permission of the operating system. */
import { describe, expect, it, vi } from 'vitest';
import { systemAccessText } from '../../src/screens/repl/useSystemAccessWaits.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const WAITS = 'GET /api/system/access/waits';
const REPORT = 'GET /api/system/access';
const wait = { required_capabilities: ['screen_recording'], target_app: 'Notes' };
const rows = (status: string) => [{ id: 'screen_recording', status, label: 'Screen', settings_label: 'Screen Recording' }];

describe('a turn that waits for a system permission', () => {
  it('names the permission while it waits, and nothing afterwards', async () => {
    let waits: object[] = [];
    const worker = workerRoutes({ [WAITS]: () => ({ waits }), [REPORT]: { capabilities: rows('not_granted') } });
    const { view, emit } = interactive('selected');
    try {
      await vi.waitFor(() => expect(worker.of(WAITS)[0]?.query).toEqual({ session_id: 'selected' }));
      expect(worker.of(REPORT)).toHaveLength(0);
      waits = [wait];
      emit({ type: 'system_access.waiting', data: { session_id: 'other' } });
      await view.settle();
      expect(worker.of(WAITS)).toHaveLength(1);
      emit({ type: 'system_access.waiting', data: { session_id: 'selected', required_capabilities: ['screen_recording'] } });
      await vi.waitFor(() => expect(screen(view)).toContain('Waiting for a system permission to use Notes: Screen Recording'));
      waits = [];
      emit({ type: 'system_access.resolved', data: { session_id: 'selected' } });
      await vi.waitFor(() => expect(screen(view)).not.toContain('system permission'));
    } finally { view.unmount(); }
  });

  it('shows the id without the report, and says when everything is granted', () => {
    expect(systemAccessText([wait], [])).toContain('screen_recording');
    expect(systemAccessText([wait], rows('granted'))).toContain('granted');
    expect(systemAccessText([], [])).toBe('');
  });
});
