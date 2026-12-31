/** Adding a chat-channel account asks for each credential the Worker names, one after another. */
import { expect, test } from 'vitest';
import type { ReactElement } from 'react';
import { buildRegisterPicker } from '../../src/screens/repl/pickers/register.js';
import type { RegisterForm } from '../../src/screens/repl/types.js';

test('every field is asked for and sent in one message', () => {
  const sent: Array<Record<string, unknown>> = [];
  let form: RegisterForm = { channel: 'feishu', accountId: 'work' };
  const field = (key: string, secret: boolean) => ({
    key, secret, label: [key, key] as [string, string], hint: ['', ''] as [string, string],
  });
  const step = () => buildRegisterPicker({
    client: { send: (message: Record<string, unknown>) => sent.push(message) },
    channelForms: { feishu: { fields: [field('app_id', false), field('app_secret', true)] } },
    registerForm: form,
    setRegisterForm: (next: RegisterForm | ((f: RegisterForm) => RegisterForm)) => {
      form = typeof next === 'function' ? next(form) : next;
    },
    pushSystem() {}, setPickerKind() {}, setChosenChannel() {}, setConversationId() {}, conversationId: 'c1',
  } as never, 'register_token') as ReactElement<{ mask: boolean; onSubmit: (value: string) => void }>;

  expect(step().props.mask).toBe(false);
  step().props.onSubmit(' cli_1 ');
  expect(sent).toEqual([]);
  expect(step().props.mask).toBe(true);
  step().props.onSubmit('secret');
  expect(sent[0]).toEqual({
    action: 'add_channel_account', channel: 'feishu', account_id: 'work',
    credentials: { app_id: 'cli_1', app_secret: 'secret' },
  });
});
