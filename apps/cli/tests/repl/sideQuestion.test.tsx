/** /btw: a question beside the running turn, answered by one model request and kept nowhere. */
import { describe, expect, it } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { interactive, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const answer = (frame: Record<string, unknown>, data: object) => ({
  type: 'side_question_answer', data: { action: 'side_question', session_id: frame.session_id, request_id: frame.request_id, ...data },
});

describe('/btw', () => {
  it('is asked while a turn runs, answers in its panel, and takes the earlier ones along', async () => {
    const { view, messages, chats, sendText, ack, emit } = interactive();
    try {
      await sendText('long task');
      ack(chats()[0]!.client_request_id, 'run-1');
      await sendText('/btw which file is that?');
      const [first] = messages('side_question');
      expect(first).toMatchObject({ session_id: 'selected', question: 'which file is that?', earlier: [] });
      expect(chats()).toHaveLength(1);
      expect(screen(view)).toMatch(/Side question.*which file is that\?.*Answering…/);
      // Another terminal's answer does not land here.
      emit(answer({ ...first, request_id: 'other' }, { text: 'not this one' }));
      emit(answer(first!, { text: 'It is **main.py**.' }));
      await view.settle();
      expect(screen(view)).toContain('It is main.py.');
      expect(screen(view)).not.toContain('not this one');

      await sendText('and the line?');
      expect(messages('side_question')[1]).toMatchObject({
        question: 'and the line?', earlier: [{ question: 'which file is that?', answer: 'It is **main.py**.' }],
      });
      emit(answer(messages('side_question')[1]!, { error_code: 'timeout' }));
      await view.settle();
      expect(screen(view)).toContain('The model did not answer in time.');

      await view.type(KEYS.escape);
      expect(screen(view)).not.toContain('Side question');
      // The turn was not stopped, and the panel comes back with what was asked.
      expect(messages('execution.cancel')).toHaveLength(0);
      await sendText('/btw');
      expect(screen(view)).toContain('It is main.py.');

      // Closed before the answer comes: it is said, and what was typed is kept.
      await sendText('and the class?');
      await view.type('half a que');
      await view.type(KEYS.escape);
      emit(answer(messages('side_question')[2]!, { text: 'Main.' }));
      await view.settle();
      expect(screen(view)).toContain('The side question is answered. /btw shows it.');
      await sendText('/btw');
      expect(screen(view)).toMatch(/Main\..*half a que/);
      await view.type('\x0c');
      expect(screen(view)).not.toMatch(/Main\.\s/);
    } finally { view.unmount(); }
  });

  it('is stopped, asked again, and names the model that answered', async () => {
    const { view, messages, sendText, emit } = interactive();
    try {
      await sendText('/btw which file?');
      expect(screen(view)).toContain('ctrl+x stop');
      await view.type('\x18');
      const [first, stop] = messages('side_question');
      expect(stop).toMatchObject({ session_id: 'selected', stop: first!.question_id });
      emit(answer(first!, { text: 'too late' }));
      await view.settle();
      expect(screen(view)).toContain('Stopped before the answer came.');
      expect(screen(view)).not.toContain('too late');
      await view.type('\x12');
      const again = messages('side_question')[2]!;
      expect(again).toMatchObject({ question: 'which file?' });
      expect(again.question_id).not.toBe(first!.question_id);
      emit(answer(again, { error_code: 'failed', model: 'openai/gpt-6', error_reason: 'rate_limit' }));
      await view.settle();
      expect(screen(view)).toContain('No answer: gpt-6 hit a limit.');
      await view.type('\x12');
      emit(answer(messages('side_question')[3]!, { text: 'main.py', model: 'anthropic/opus' }));
      await view.settle();
      expect(screen(view)).toMatch(/main\.py.*opus/);
      expect(screen(view).match(/which file\?/g)).toHaveLength(1);
    } finally { view.unmount(); }
  });

  it('says when nothing can be asked, and when the connection is lost', async () => {
    const fresh = interactive(null);
    try {
      await fresh.sendText('/btw what is this?');
      expect(screen(fresh.view)).toContain('There is nothing in this conversation to ask about yet.');
      expect(fresh.messages('side_question')).toHaveLength(0);
    } finally { fresh.view.unmount(); }

    const { view, sendText, connection } = interactive();
    try {
      await sendText('/btw anything?');
      connection('disconnected');
      connection('connected');
      await sendText('/btw');
      expect(screen(view)).toContain('Not connected to OpenProgram.');
    } finally { view.unmount(); }
  });
});
