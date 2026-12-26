/** Approvals and questions of a turn, answered in the terminal in the form the Worker takes (runtime/execution/waits.py). */
import { describe, expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const asked = (fields: object = {}) => ({ type: 'question.asked', data: {
  id: 'w1', session_id: 'selected', kind: 'approval', execution_id: 'run-1', wait_generation: 2, expected_version: 7,
  prompt: 'Run computer_use?', prompt_zh: '允许执行 computer_use？', options: ['Allow', 'Deny'], options_zh: ['允许', '拒绝'], multi: false, allow_custom: false,
  reason: 'Your rules ask about example.com.', reason_zh: '规则要求先询问 example.com。', detail: 'computer_use\n{"action": "click"}', schema: {}, questions: [], expires_at: 0,
  tool: 'computer_use', args: { action: 'click' }, allowed_scopes: ['once', 'session'], ...fields,
} });
const answers = (messages: (action: string) => Array<Record<string, any>>) =>
  messages('execution.wait.answer').map((frame) => frame.payload);

describe('an approval', () => {
  it('offers the scopes of the request, says why it is asked, and answers as the Worker takes it', async () => {
    const { view, emit, messages } = interactive();
    try {
      emit(asked());
      await view.settle();
      const shown = screen(view);
      expect(shown).toContain('Run computer_use?');
      expect(shown).toContain('Your rules ask about example.com.');
      expect(shown).toMatch(/Allow once.*Allow in this conversation.*Deny/);
      // Not offered by this request, and the Worker would refuse it.
      expect(shown).not.toContain('Always allow');
      expect(shown).not.toMatch(/允许|拒绝|规则/);
      await view.type(KEYS.down);
      await view.type(KEYS.enter);
      expect(answers(messages)).toEqual([{ wait_id: 'w1', generation: 2, answer: { answer: 'approve', scope: 'session' } }]);
      expect(screen(view)).not.toContain('Run computer_use?');
    } finally { view.unmount(); }
  });

  it('is denied by its row, and with a note for the model', async () => {
    const { view, emit, messages } = interactive();
    try {
      emit(asked({ allowed_scopes: ['once', 'session', 'always'] }));
      await view.settle();
      expect(screen(view)).toContain('Always allow in this project');
      await view.type(KEYS.up);
      await view.type(KEYS.enter);
      expect(messages('execution.wait.decline')[0]!.payload).toEqual({ wait_id: 'w1', generation: 2, reason: undefined });
      emit(asked({ id: 'w2' }));
      await view.settle();
      await view.type('use the test account');
      await view.type(KEYS.enter);
      expect(messages('execution.wait.decline')[1]!.payload).toMatchObject({ wait_id: 'w2', reason: 'use the test account' });
      expect(answers(messages)).toEqual([]);
    } finally { view.unmount(); }
  });

  it('comes back when the answer was refused, and is let go when it has ended', async () => {
    let open = [asked({ expected_version: 9 }).data];
    workerRoutes({ 'GET /api/questions': () => ({ questions: open }) });
    const { view, emit, messages } = interactive();
    const refuse = () => emit({ type: 'execution.command.updated', command: {
      command_id: messages('execution.wait.answer').at(-1)!.command_id, status: 'rejected', rejection_code: 'stale_version',
    } });
    try {
      emit(asked());
      await view.settle();
      await view.type(KEYS.enter);
      refuse();
      await vi.waitFor(() => expect(screen(view)).toMatch(/did not take the answer.*Run computer_use\?/));
      await view.type(KEYS.enter);
      expect(messages('execution.wait.answer').at(-1)!.expected_version).toBe(9);
      open = [];
      refuse();
      await vi.waitFor(() => expect(screen(view)).toContain('The request has ended.'));
      expect(screen(view)).not.toContain('Run computer_use?');
    } finally { view.unmount(); }
  });

  it('of another conversation does not take the input', async () => {
    const { view, emit, messages } = interactive();
    try {
      emit(asked({ session_id: 'elsewhere' }));
      await view.settle();
      await view.type(KEYS.enter);
      expect(answers(messages)).toEqual([]);
      expect(screen(view)).not.toContain('Run computer_use?');
    } finally { view.unmount(); }
  });

  it('keeps its choices on the screen under a long command, and says what is left out', async () => {
    const { view, emit } = interactive();
    try {
      emit(asked({ detail: Array.from({ length: 120 }, (_, i) => `line ${i}`).join('\n') }));
      await view.settle();
      expect(screen(view)).toMatch(/line 3.*more lines · enlarge the terminal.*Allow once.*Deny/);
    } finally { view.unmount(); }
  });
});

describe('what the terminal shows as open', () => {
  it('is what the Worker tells: an end takes the card away, whoever ended it, and a late frame does not bring it back', async () => {
    const { view, emit, messages } = interactive();
    try {
      emit(asked());
      emit(asked({ id: 'w2', prompt: 'Run bash?' }));
      await view.settle();
      expect(screen(view)).toContain('Run computer_use?');
      emit({ type: 'question.replied', data: { id: 'w1', session_id: 'selected', execution_id: 'run-1' } });
      await view.settle();
      expect(screen(view)).toContain('Run bash?');
      emit({ type: 'question.rejected', data: { id: 'w2', session_id: 'selected', execution_id: 'run-1', reason: 'cancelled' } });
      emit(asked({ id: 'w2', prompt: 'Run bash?' }));
      await view.settle();
      expect(screen(view)).not.toMatch(/Run (?:bash|computer_use)\?/);
      // The input takes messages again.
      await view.type('go on');
      await view.type(KEYS.enter);
      expect(messages('chat')).toHaveLength(1);
      expect(answers(messages)).toEqual([]);
    } finally { view.unmount(); }
  });

  it('is after a reconnect the list of the Worker: one that ended is gone, one that opened is there', async () => {
    let open = [asked().data];
    workerRoutes({ 'GET /api/questions': () => ({ questions: open }) });
    const { view, connection } = interactive();
    try {
      // Asked before this terminal opened the conversation.
      await vi.waitFor(() => expect(screen(view)).toContain('Run computer_use?'));
      connection('disconnected');
      open = [asked({ id: 'w2', prompt: 'Run bash?' }).data];
      connection('connected');
      await vi.waitFor(() => expect(screen(view)).toContain('Run bash?'));
      expect(screen(view)).not.toContain('Run computer_use?');
      connection('disconnected');
      open = [];
      connection('connected');
      await vi.waitFor(() => expect(screen(view)).not.toContain('Run bash?'));
    } finally { view.unmount(); }
  });
});

describe('several questions at once', () => {
  it('send the last choice with the first Enter, and typed text instead of the option under the cursor', async () => {
    const { view, emit, messages } = interactive();
    try {
      const one = (prompt: string) => ({ prompt, options: ['a', 'b'], multi: false, allow_custom: true });
      emit(asked({ kind: 'ask_many', prompt: '', tool: undefined, args: undefined, detail: '', questions: [one('First?'), one('Second?')] }));
      await view.settle();
      await view.type('something else');
      await view.type(KEYS.enter);
      await view.type(KEYS.down);
      await view.type(KEYS.enter);
      expect(answers(messages)[0]!.answer).toEqual(['something else', 'b']);
    } finally { view.unmount(); }
  });
});

describe('a protected form', () => {
  const SECRET = 'hunter2-horse';
  const form = (fields: object = {}) => asked({
    kind: 'secure_input', prompt: 'To read your invoices', tool: undefined, args: undefined, detail: '', options: [], secure_form: {
      target: 'page', site: 'accounts.example.org', address: 'https://accounts.example.org/login', title: 'Sign in', insecure: false,
      local: true, embedded_in: 'https://shop.example.org', reason: 'To read your invoices',
      fields: [{ name: 'f1', label: 'User', kind: 'text' }, { name: 'f2', label: 'Password', kind: 'password' }], ...fields,
    },
  });

  it('shows who asks, hides the password and sends it in one request only', async () => {
    const bodies: any[] = [];
    workerRoutes({ 'POST /api/execution/wait/secure-input': (body: unknown) => { bodies.push(body); return { command: { status: 'applied' } }; } });
    const { view, emit, messages } = interactive();
    try {
      emit(form());
      await view.settle();
      expect(screen(view)).toMatch(/Protected form for accounts\.example\.org.*Address: https:\/\/accounts\.example\.org\/login.*In a frame of: https:\/\/shop\.example\.org.*The agent's reason: To read your invoices.*A program on this computer/);
      await view.type('ann');
      await view.type(KEYS.enter);
      await view.type(SECRET);
      expect(screen(view)).toMatch(/User: ann.*Password: •{13}/);
      expect(screen(view)).not.toContain('unter');
      await view.type(KEYS.enter);
      await vi.waitFor(() => expect(screen(view)).toContain('Filled in on accounts.example.org'));
      expect(bodies).toHaveLength(1);
      expect(bodies[0]).toMatchObject({ execution_id: 'run-1', payload: { wait_id: 'w1', generation: 2 }, values: { f1: 'ann', f2: SECRET } });
      expect(answers(messages)).toEqual([]);
      expect(screen(view)).not.toContain('unter');
    } finally { view.unmount(); }
  });

  it('stays after a refusal that can be mended, closes after one that cannot, and is cancelled with Escape', async () => {
    let code = 'secure_input_too_long';
    workerRoutes({ 'POST /api/execution/wait/secure-input': () => new Response(
      JSON.stringify({ command: { status: 'rejected', rejection_code: code } }), { status: 409 }) });
    const { view, emit, messages } = interactive();
    const command = { target: 'command', site: undefined, local: undefined, command: 'ssh ann@host', asks: "ann@host's password:", fields: [{ name: 'f1', label: '', kind: 'password' }] };
    try {
      emit(form(command));
      await view.settle();
      expect(screen(view)).toMatch(/Protected form for a command.*ssh ann@host.*ann@host's password:/);
      await view.type(KEYS.enter);
      expect(screen(view)).toContain('Fill in every field.');
      await view.type(SECRET);
      await view.type(KEYS.enter);
      await vi.waitFor(() => expect(screen(view)).toContain('longer than its field takes'));
      code = 'secure_input_moved_on';
      await view.type(KEYS.enter);
      await vi.waitFor(() => expect(screen(view)).toContain('nothing was filled in'));
      expect(screen(view)).not.toContain('Protected form');
      // A form that closed never opens again: the next one is another request.
      const next = form(command);
      emit({ ...next, data: { ...next.data, id: 'w2' } });
      await view.settle();
      await view.type(KEYS.escape);
      await vi.waitFor(() => expect(messages('execution.wait.decline')).toHaveLength(1));
      expect(screen(view)).not.toContain('unter');
    } finally { view.unmount(); }
  });
});
