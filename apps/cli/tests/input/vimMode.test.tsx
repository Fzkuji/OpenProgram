import React from 'react';
import { mkdtempSync, rmSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { KEYS, renderWithKeys } from '../keyHarness.js';
import { PromptInput } from '../../src/components/PromptInput/PromptInput.js';
import { terminalVimKeys } from '../../src/utils/vim.js';
import { vimEnabledIn, vimSettingMayHaveChanged } from '../../src/utils/vimSetting.js';

const stripAnsi = (s: string): string => s.replace(/\x1b\[(\d*)C/g, (_m, n: string) => ' '.repeat(Number(n || '1'))).replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

let stateDir = '';
beforeEach(() => {
  stateDir = mkdtempSync(join(tmpdir(), 'op-vim-'));
  vi.stubEnv('OPENPROGRAM_STATE_DIR', stateDir);
});
afterEach(() => {
  vi.unstubAllEnvs();
  rmSync(stateDir, { recursive: true, force: true });
});

/** What was drawn since frame `mark`. */
const drawnSince = (frames: string[], mark: number): string => stripAnsi(frames.slice(mark).join(''));

function mount(vim: boolean, sent: string[], busy = false) {
  return renderWithKeys(
    <PromptInput vim={vim} busy={busy} onSubmit={(text) => sent.push(text)} onCancel={() => sent.push('<stop>')} />,
  );
}

describe('vim mode in the TUI prompt input', () => {
  it('off: no mode label, and Esc clears the draft as before', async () => {
    const sent: string[] = [];
    const view = mount(false, sent);
    try {
      await view.type('hello');
      await view.type(KEYS.escape);
      await view.type('x');
      await view.type(KEYS.enter);
      expect(sent).toEqual(['x']);
      expect(drawnSince(view.frames, 0)).not.toMatch(/NORMAL|INSERT/);
    } finally {
      view.unmount();
    }
  });

  it('on: Esc never clears the draft; a quiet Esc in NORMAL does nothing', async () => {
    const sent: string[] = [];
    const view = mount(true, sent);
    try {
      await view.type('keep me');
      await view.type(KEYS.escape);
      await view.type(KEYS.escape);
      await view.type(KEYS.enter);
      expect(sent).toEqual(['keep me']);
    } finally {
      view.unmount();
    }
  });

  it('on: INSERT label; Esc to NORMAL, where keys edit instead of typing; Enter sends', async () => {
    const sent: string[] = [];
    const view = mount(true, sent);
    try {
      await view.type('foo bar');
      expect(drawnSince(view.frames, 0)).toContain('INSERT');
      let mark = view.frames.length;
      await view.type(KEYS.escape);
      expect(drawnSince(view.frames, mark)).toContain('NORMAL');
      for (const key of ['0', 'd', 'w']) await view.type(key);
      // The next message starts in INSERT.
      mark = view.frames.length;
      await view.type(KEYS.enter);
      expect(sent).toEqual(['bar']);
      expect(drawnSince(view.frames, mark)).toContain('INSERT');
      await view.type('one two');
      await view.type(KEYS.escape);
      for (const key of ['b', 'd', 'w', 'u', 'A', '!']) await view.type(key);
      await view.type(KEYS.escape);
      await view.type(KEYS.enter);
      expect(sent).toEqual(['bar', 'one two!']);
    } finally {
      view.unmount();
    }
  });

  it('on: a quiet Escape in NORMAL still stops a running turn', async () => {
    const sent: string[] = [];
    const view = mount(true, sent, true);
    try {
      await view.type(KEYS.escape);
      expect(sent).toEqual([]);
      await view.type(KEYS.escape);
      expect(sent).toEqual(['<stop>']);
    } finally {
      view.unmount();
    }
  });
});

describe('vim mode plumbing', () => {
  it('maps terminal keys to vim keys', () => {
    expect(terminalVimKeys('d', {})).toEqual(['d']);
    expect(terminalVimKeys('', { escape: true, meta: true })).toEqual(['Escape']);
    expect(terminalVimKeys('', { return: true })).toEqual(['Enter']);
    expect(terminalVimKeys('r', { ctrl: true })).toEqual(['ctrl+r']);
    expect(terminalVimKeys('a', { ctrl: true })).toBeNull();
    expect(terminalVimKeys('', { leftArrow: true })).toBeNull();
    expect(terminalVimKeys('\t', { tab: true })).toBeNull();
    expect(terminalVimKeys('dw', {})).toEqual(['d', 'w']);
  });

  it('follows the editor.vim_mode row and the frames that may change it', () => {
    expect(vimEnabledIn(null)).toBe(false);
    expect(vimEnabledIn({ settings: [{ key: 'editor.vim_mode', value: true }] })).toBe(true);
    expect(vimSettingMayHaveChanged({ type: 'changed', topic: 'settings' })).toBe(true);
    expect(vimSettingMayHaveChanged({ type: 'changed', topic: 'routing' })).toBe(false);
    expect(vimSettingMayHaveChanged({ type: 'chat_response', data: { type: 'local_command', command: 'vim' } })).toBe(true);
    expect(vimSettingMayHaveChanged({ type: 'chat_response', data: { type: 'local_command', command: 'usage' } })).toBe(false);
  });
});
