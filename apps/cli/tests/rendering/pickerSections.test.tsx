import React, { useState } from 'react';
import { expect, it } from 'vitest';
import { Picker } from '../../src/components/Picker.js';
import { applyListFrame, conversationItems, EMPTY_LIST, type ConversationList } from '../../src/screens/repl/conversationList.js';
import { ThemeProvider } from '../../src/theme/ThemeProvider.js';
import { renderWithKeys } from '../keyHarness.js';

const NOW = 1_000_000;
const plain = (frame: string) => frame.replace(/\x1b\[(\d+)C/g, (_, n) => ' '.repeat(Number(n))).replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

it('a live list keeps the chosen conversation while others arrive above it', async () => {
  const start = applyListFrame(EMPTY_LIST, { type: 'sessions_list', data: [
    { id: 'a', title: '多设备消息同步与扫码连接', project: 'OpenProgram', updated_at: NOW - 60 },
    { id: 'b', title: 'Beta', project: 'OpenProgram', updated_at: NOW - 7200 },
    { id: 'c', title: 'Gamma', project: 'Papers', updated_at: NOW - 90000 },
  ] } as never);
  let push: (change: (list: ConversationList) => ConversationList) => void = () => {};
  const picked: string[] = [];
  function Live() {
    const [list, setList] = useState(start);
    push = setList;
    return <Picker title="Resume a session" items={conversationItems(list, NOW)} labelShare={0.6}
      onSelect={(item) => picked.push(item.value)} onCancel={() => {}} />;
  }
  const screen = renderWithKeys(<ThemeProvider><Live /></ThemeProvider>);
  await screen.type('');
  const first = plain(screen.frames.join(''));
  expect(first).toMatch(/OpenProgram[\s\S]*多设备[\s\S]*Beta[\s\S]*Papers[\s\S]*Gamma/);
  await screen.type('\x1b[B');
  push((list) => applyListFrame(list, { type: 'session_updated',
    data: { id: 'n', title: 'New one', project: 'OpenProgram', updated_at: NOW, status: 'needs_input' } } as never));
  await screen.type('');
  expect(plain(screen.frames.join(''))).toContain('New one');
  await screen.type('\r');
  expect(picked).toEqual(['b']);
});
