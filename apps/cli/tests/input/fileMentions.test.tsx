/** `@` in the input while the files are still searched: Enter waits, and is never lost. */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { PromptInput } from '../../src/components/PromptInput/PromptInput.js';
import { KEYS, renderWithKeys } from '../keyHarness.js';
import { screen, temporaryState } from '../repl/interactiveClient.js';

const own = vi.hoisted(() => ({ search: vi.fn() }));
vi.mock('../../src/utils/fileCompletions.js', async (actual) => ({
  ...await actual<typeof import('../../src/utils/fileCompletions.js')>(), conversationFiles: own.search, fileCompletions: own.search,
}));
temporaryState();
afterEach(() => { own.search.mockReset(); });

const file = (path: string) => ({ path, isDir: false });

/** An input whose searches for a word of two letters and more are answered by `answer`. */
function input(conversationId: string | undefined, first = [file('README.md'), file('src/alpha.ts')]) {
  let answer: ((found: object) => void) | undefined;
  own.search.mockImplementation((needle: string) =>
    needle ? new Promise((resolve) => { answer = resolve; }) : Promise.resolve({ matches: first }));
  const onSubmit = vi.fn();
  const view = renderWithKeys(<PromptInput onSubmit={onSubmit} conversationId={conversationId} />);
  return { view, onSubmit, answer: async (found: object) => {
    await vi.waitFor(() => expect(answer).toBeDefined(), { interval: 10 });
    const resolve = answer!;
    answer = undefined;
    resolve(found);
    await view.settle();
  } };
}

describe.each([['of a conversation', 'c1'], ['before the first message', undefined]])('files %s', (_name, conversationId) => {
  it('Enter waits for the search and then sends what names no file', async () => {
    const { view, onSubmit, answer } = input(conversationId);
    try {
      await view.type('ask @');
      await vi.waitFor(() => expect(screen(view)).toContain('README.md'));
      await view.type('alice');
      expect(screen(view)).toContain('searching…');
      expect(screen(view)).not.toContain('README.md');
      await view.type(KEYS.enter);
      expect(onSubmit).not.toHaveBeenCalled();
      expect(screen(view)).toContain('enter again sends the message as it is');
      await answer({ matches: [] });
      expect(onSubmit).toHaveBeenCalledExactlyOnceWith('ask @alice', []);
    } finally { view.unmount(); }
  });

  it('the second Enter does not wait, Esc takes the first back, and a match is inserted', async () => {
    const { view, onSubmit, answer } = input(conversationId);
    try {
      await view.type('ask @');
      await vi.waitFor(() => expect(screen(view)).toContain('README.md'));
      await view.type('alice');
      await view.type(KEYS.enter);
      await view.type(KEYS.enter);
      expect(onSubmit).toHaveBeenCalledExactlyOnceWith('ask @alice', []);
      await view.type('see @al');
      expect(screen(view), 'those of the earlier letters that still match').toContain('src/alpha.ts');
      await view.type(KEYS.enter);
      await view.type(KEYS.escape);
      await answer({ matches: [] });
      expect(onSubmit).toHaveBeenCalledOnce();
      expect(screen(view)).toContain('see @al');
      await view.type('p');
      await view.type(KEYS.enter);
      await answer({ matches: [file('src/alpha.ts')] });
      expect(screen(view)).toContain('see @src/alpha.ts');
      expect(onSubmit).toHaveBeenCalledOnce();
    } finally { view.unmount(); }
  });

  it('sends nothing by itself when the files could not be searched', async () => {
    const { view, onSubmit, answer } = input(conversationId);
    try {
      await view.type('ask @al');
      await view.type(KEYS.enter);
      await answer({ matches: [], problem: 'the folder takes too long to list; type the path' });
      expect(screen(view)).toContain('takes too long');
      expect(onSubmit).not.toHaveBeenCalled();
      await view.type(KEYS.enter);
      expect(onSubmit).toHaveBeenCalledExactlyOnceWith('ask @al', []);
    } finally { view.unmount(); }
  });
});
