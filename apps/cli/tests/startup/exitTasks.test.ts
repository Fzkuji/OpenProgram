import { afterEach, expect, it, vi } from 'vitest';
import { beforeExit, exitNotice, runExitTasks, setExitNotice } from '../../src/utils/exitTasks.js';
import { parseTuiOptions } from '../../src/options.js';

afterEach(() => vi.unstubAllEnvs());

it('runs what has to be done before the end, but not longer than its limit', async () => {
  const done: string[] = [];
  const offs = [
    beforeExit(async () => { done.push('deleted'); }),
    beforeExit(async () => { throw new Error('refused'); }),
    beforeExit(() => new Promise(() => { /* never answered */ })),
  ];
  const removed = beforeExit(async () => { done.push('removed'); });
  removed();
  const started = Date.now();
  await runExitTasks(50);
  expect(Date.now() - started).toBeLessThan(2000);
  expect(done).toEqual(['deleted']);
  for (const off of offs) off();
  await runExitTasks(60_000);
});

it('keeps one line for the shell', () => {
  setExitNotice('later');
  expect(exitNotice()).toBe('later');
  setExitNotice('');
});

it('starts with a private chat when the launcher says so', () => {
  expect(parseTuiOptions([]).startsPrivate).toBe(false);
  vi.stubEnv('OPENPROGRAM_TUI_PRIVATE', '1');
  expect(parseTuiOptions([]).startsPrivate).toBe(true);
});
