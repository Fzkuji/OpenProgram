/**
 * Keys typed faster than the terminal is read. One read of stdin then holds
 * several of them, and each has to be handled by what the one before it left.
 */
import React, { useEffect, useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { Text, useInput } from '../../src/runtime/index';
import { INITIAL_STATE, parseMultipleKeypresses, typedKeys, type ParsedKey } from '../../src/runtime/ink/parse-keypress.js';
import { Picker } from '../../src/components/Picker.js';
import { MultiSelect } from '../../src/ui/MultiSelect.js';
import { QuestionPicker } from '../../src/screens/repl/pickers/question.js';
import { PromptInput } from '../../src/components/PromptInput/PromptInput.js';
import type { QueuedMessage } from '../../src/utils/messageQueue.js';
import { KEYS, renderWithKeys } from '../keyHarness.js';
import { interactive, temporaryState } from '../repl/interactiveClient.js';

temporaryState();

const items = ['alpha', 'beta', 'gamma'].map(label => ({ label, value: label }));

/** The view that `keys` leaves, all of them returned by one read. */
async function typed(node: React.ReactNode, keys: string, check: () => void) {
  const view = renderWithKeys(node);
  try {
    await view.settle();
    await view.type(keys);
    check();
  } finally { view.unmount(); }
}

describe('several keys in one read', () => {
  it('moves the choice of a list before Enter takes it', async () => {
    const onSelect = vi.fn();
    await typed(<Picker title="Pick" items={items} onSelect={onSelect} onCancel={() => {}} />,
      KEYS.down + KEYS.down + KEYS.enter, () => expect(onSelect).toHaveBeenCalledWith(items[2]));
  });

  it('takes the match of a filter that left fewer rows than the choice was at', async () => {
    const onSelect = vi.fn();
    await typed(<Picker title="Pick" items={items} onSelect={onSelect} onCancel={() => {}} />,
      KEYS.down + KEYS.down + 'b' + KEYS.enter, () => expect(onSelect).toHaveBeenCalledWith(items[1]));
  });

  it('checks the option the cursor was moved to', async () => {
    const onSubmit = vi.fn();
    await typed(<MultiSelect options={items} onSubmit={onSubmit} />,
      KEYS.down + ' ' + KEYS.down + ' ' + KEYS.enter, () => expect(onSubmit).toHaveBeenCalledWith(['beta', 'gamma']));
  });

  it('answers a question with the option the cursor was moved to', async () => {
    const send = vi.fn();
    await typed(<QuestionPicker client={{ send } as never} onResolve={() => {}}
      decision={{ id: 'q', prompt: 'Which?', options: ['one', 'two'], kind: 'ask' } as never} />,
      KEYS.down + KEYS.enter, () => expect(JSON.stringify(send.mock.calls)).toContain('two'));
  });

  const prompt = (props: Partial<React.ComponentProps<typeof PromptInput>>) =>
    <PromptInput onSubmit={() => {}} {...props} />;

  it('walks back through two sent messages', async () => {
    const onSubmit = vi.fn();
    await typed(prompt({ onSubmit, history: ['older', 'newer'] }), KEYS.up + KEYS.up + KEYS.enter,
      () => expect(onSubmit).toHaveBeenCalledWith('older', []));
  });

  it('completes the rest of a message sent before', async () => {
    const onSubmit = vi.fn();
    await typed(prompt({ onSubmit, history: ['repeat this'] }), 'rep\x1b[C' + KEYS.enter,
      () => expect(onSubmit).toHaveBeenCalledWith('repeat this', []));
  });

  it('runs the command the menu shows', async () => {
    const onSubmit = vi.fn();
    const first = vi.fn();
    await typed(prompt({ onSubmit: first }), '/', () => {});
    await typed(prompt({ onSubmit: first }), '/' + KEYS.enter, () => {});
    await typed(prompt({ onSubmit }), '/' + KEYS.down + KEYS.enter, () => {});
    expect(first).toHaveBeenCalledOnce();
    expect(onSubmit).toHaveBeenCalledOnce();
    expect(onSubmit.mock.calls[0]![0]).toMatch(/^\/\w/);
    expect(onSubmit.mock.calls[0]![0]).not.toBe(first.mock.calls[0]![0]);
  });

  it('edits the selected queued message although the letter follows the arrow at once', async () => {
    const onSubmit = vi.fn();
    const Queue = () => {
      const [queued, setQueued] = useState<QueuedMessage[]>([
        { id: 'a', text: 'first', attachments: [] }, { id: 'b', text: 'second', attachments: [] },
      ] as never);
      return prompt({
        onSubmit, queued,
        onTakeQueued: index => { setQueued(rows => rows.filter((_, at) => at !== index)); return queued[index]; },
      });
    };
    await typed(<Queue />, KEYS.up + KEYS.up + 'e!' + KEYS.enter,
      () => expect(onSubmit).toHaveBeenCalledWith('first!', []));
  });

  it('gives each letter of a run to the view the letter before it opened', async () => {
    const heard: string[] = [];
    const Second = () => { useInput(input => { heard.push('second:' + input); }); return <Text>second</Text>; };
    const First = () => {
      const [open, setOpen] = useState(false);
      useInput(input => { if (!open) { heard.push('first:' + input); setOpen(true); } });
      return open ? <Second /> : <Text>first</Text>;
    };
    await typed(<First />, 'ab', () => expect(heard).toEqual(['first:a', 'second:b']));
  });
});

describe('a key right after a frame of the Worker', () => {
  it('reaches the input that the frame mounted', async () => {
    const { view, sendText, chats, reply, emit } = interactive();
    const load = (branch: string, seq: number) => ({ type: 'session_loaded', data: {
      id: 'selected', active_branch_id: branch, messages: [], run_active: false, run_seq: seq,
    } });
    try {
      emit(load('a', 1));
      await view.settle();
      await sendText('bound draft');
      reply({ type: 'error', code: 'branch_config_conflict', msg_id: 'receipt', content: 'Changed.',
        client_request_id: chats()[0]!.client_request_id });
      await view.settle();
      emit(load('b', 2));
      await view.settle();
      // No turn of the event loop between the frame and the keys: the input
      // of the branch is neither rendered nor listening when they are read.
      emit(load('a', 3));
      await view.type(KEYS.up + 'e' + KEYS.enter);
      expect(chats().map(chat => chat.text)).toEqual(['bound draft', 'bound draft']);
    } finally { view.unmount(); }
  });
});

describe('the cost of many keys in one read', () => {
  it('renders twice per key, once for its effects, a wheel turn once, and pasted text once', async () => {
    let renders = 0;
    let text = '';
    const Counter = () => {
      const [value, setValue] = useState('');
      renders++;
      text = value;
      const [, setSeen] = useState('');
      useEffect(() => setSeen(value), [value]);
      useInput((input, key) => setValue(now => now + (key.wheelUp ? '^' : key.downArrow ? 'v' : input)));
      return <Text>{value.length}</Text>;
    };
    const view = renderWithKeys(<Counter />);
    try {
      await view.settle();
      const cost = async (keys: string) => { const before = renders; await view.type(keys); await view.settle(); return renders - before; };
      // More than React's limit of 50 updates that cause each other.
      expect(await cost(KEYS.down.repeat(400))).toBe(800);
      expect(text).toBe('v'.repeat(400));
      expect(await cost('\x1b[<64;1;1M'.repeat(200))).toBe(2);
      expect(await cost(KEYS.paste('p'.repeat(5000)))).toBe(2);
      // A terminal without bracketed paste.
      expect(await cost('q'.repeat(5000))).toBe(2);
      expect(text).toHaveLength(400 + 200 + 5000 + 5000);
    } finally { view.unmount(); }
  });

  it('takes a run of characters apart only when a person can have typed it', () => {
    const keys = (text: string) => (parseMultipleKeypresses(INITIAL_STATE, text)[0] as ParsedKey[])
      .flatMap(typedKeys).map(key => key.sequence);
    expect(keys('ab c')).toEqual(['a', 'b', ' ', 'c']);
    expect(keys('中é👨‍👩‍👧')).toEqual(['中', 'é', '👨‍👩‍👧']);
    expect(keys('x'.repeat(64))).toHaveLength(64);
    expect(keys('x'.repeat(65))).toHaveLength(1);
    expect(keys(KEYS.paste('ab'))).toEqual(['ab']);
  });
});
