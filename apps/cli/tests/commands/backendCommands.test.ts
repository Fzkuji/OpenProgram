import { afterEach, describe, expect, it, vi } from 'vitest';

import { findBackendCommand, loadBackendCommands } from '../../src/commands/registry.js';

describe('the commands of a conversation', () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it('are asked for by its id, and an earlier answer that comes late is dropped', async () => {
    const waiting: Array<(name: string) => void> = [];
    const asked: string[] = [];
    vi.stubGlobal('fetch', vi.fn((url: unknown) => {
      asked.push(new URL(String(url)).search);
      return new Promise<Response>((resolve) => {
        waiting.push((name) => resolve(Response.json({ commands: [{ name }] })));
      });
    }));
    const first = loadBackendCommands('chat a');
    const second = loadBackendCommands('b');
    await vi.waitFor(() => expect(waiting).toHaveLength(2));
    waiting[1]!('of-b');
    await second;
    waiting[0]!('of-a');
    await first;
    expect(asked).toEqual(['?session_id=chat%20a', '?session_id=b']);
    expect(findBackendCommand('of-b')).toBeTruthy();
    expect(findBackendCommand('of-a')).toBeUndefined();
  });
});
