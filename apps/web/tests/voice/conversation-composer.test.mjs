// The composer's part in a voice conversation: the shortcut and /voice, what
// Stop ends, which version of a request is answered, and the card's words.
import assert from 'node:assert/strict';
import test from 'node:test';
import { installLoader, STUBS } from '../_support/load.mjs';
import { installDom, render } from '../_support/dom.mjs';

installLoader({
  stubs: { '@/lib/i18n': STUBS.i18n },
  replace: {
    '/lib/voice/conversation.ts': `import { useVoiceConversation } from './on-demand.ts';
      const log = (...entry) => (globalThis.__log ??= []).push(entry);
      export const startVoiceConversation = async (chat) => { log('start', chat); useVoiceConversation.setState({ chat, phase: 'listening', recognizer: 'openai', reader: 'none' }); };
      export const endVoiceConversation = () => { log('end'); useVoiceConversation.setState({ chat: null }); };
      export const joinConversation = (host) => { globalThis.__host = host; return () => {}; };
      export const setOpenRequest = (request) => log('request', request?.decision.id ?? null, request?.unconfirmed ?? false);`,
    '/lib/chat/add-to-draft.ts': 'export const addToDraft = (chat, text) => (globalThis.__log ??= []).push(["draft", chat, text]);',
    '/lib/live-control/live-control-store.ts': 'export const useLiveControlStore = { getState: () => ({ active: Boolean(globalThis.__live) }) };',
    '/lib/format-utils/toast.ts': 'export const showToast = (message) => (globalThis.__log ??= []).push(["toast", message]);',
    '/lib/chat/decisions/answer-wait.ts': `import { useSessionStore } from '@/lib/session-store';
      export const openDecisionFor = (chat) => useSessionStore.getState().pendingDecisions.find((q) => q.sessionId === chat) ?? null;
      export const sendWaitAnswer = async (q, action, value) => { (globalThis.__log ??= []).push(['answer', q.expectedVersion, action, value]); return true; };`,
    '/lib/session-store/index.ts': `import { create } from 'zustand';
      export const useSessionStore = create(() => ({ runningTasks: {}, pendingDecisions: [], dequeueDecision() {}, activeChatKey: null, currentSessionId: null }));`,
  },
});
installDom();
const { createElement: h, Fragment } = await import('react');
const { useSessionStore } = await import('../../lib/session-store/index.ts');
const { useDecisionDrafts } = await import('../../lib/chat/decisions/decision-drafts.ts');
const { useDecisionSubmissions } = await import('../../lib/chat/decisions/decision-submissions.ts');
const { configureKeybindings, dispatchKeydown } = await import('../../lib/keybindings/registry.ts');
configureKeybindings({ platform: 'windows' });
await import('../../lib/voice/conversation.ts');
const { useVoiceConversation } = await import('../../lib/voice/on-demand.ts');
const { VoiceConversation } = await import('../../components/chat/composer/voice/voice-conversation.tsx');
const { useTalking } = await import('../../components/chat/composer/voice/voice-conversation-button.tsx');
const { ChatShortcuts } = await import('../../components/chat/composer/chat-shortcuts.tsx');

const question = (over) => ({ id: 'q', sessionId: 'c', executionId: 'e', expectedVersion: 1, kind: 'ask', prompt: '?', options: ['a'], multi: false, allow_custom: false, ...over });

async function composer(front = true) {
  globalThis.__log = [];
  let stops = 0;
  useSessionStore.setState({ currentSessionId: front ? 'c' : 'other' });
  const Composer = () => {
    const talking = useTalking('c');
    return h(Fragment, null,
      h(ChatShortcuts, { sessionId: 'c', chat: 'c', bound: true, talks: true }),
      talking ? h(VoiceConversation, { chat: 'c', blocked: false, submit: async () => true, stop: () => { stops += 1; } }) : null);
  };
  const view = await render(h(Composer));
  return {
    view, log: globalThis.__log, stops: () => stops,
    // Ctrl+Shift+; as Windows reports it.
    press: async () => {
      await view.act(() => dispatchKeydown({
        key: ':', code: 'Semicolon', ctrlKey: true, shiftKey: true, altKey: false, metaKey: false, preventDefault() {},
      }));
      // The conversation's code is read with the first one.
      await view.act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    },
    close: async () => { await view.unmount(); useVoiceConversation.setState({ chat: null }); useSessionStore.setState({ runningTasks: {}, pendingDecisions: [] }); },
  };
}

test('the shortcut starts and ends the conversation of the chat in front', async () => {
  let page = await composer();
  await page.press();
  assert.deepEqual(page.log[0], ['start', 'c']);
  await page.press();
  assert.deepEqual(page.log.at(-1), ['end']);
  await page.close();
  page = await composer(false);
  await page.press();
  assert.deepEqual(page.log, []);
  await page.close();
  page = await composer();
  globalThis.__live = true;
  await page.press();
  delete globalThis.__live;
  assert.match(page.log[0][1], /Live Control uses the microphone/);
  await page.close();
});

test('Stop ends a turn or the run behind a request, and says when there is none', async () => {
  const page = await composer();
  await page.press();
  assert.equal(globalThis.__host.stop(), false);
  await page.view.act(() => useSessionStore.setState({ runningTasks: { c: {} } }));
  assert.equal(globalThis.__host.stop(), true);
  await page.view.act(() => useSessionStore.setState({ runningTasks: {}, pendingDecisions: [question()] }));
  assert.equal(globalThis.__host.stop(), true);
  assert.equal(page.stops(), 2);
  await page.close();
});

test('the request is handed over, answered in its newest version, and its picks shown', async () => {
  const page = await composer();
  await page.press();
  const many = question({ kind: 'ask_many', questions: [{ prompt: 'A', options: ['a', 'b'] }, { prompt: 'B', options: ['c'] }] });
  await page.view.act(() => useSessionStore.setState({ pendingDecisions: [many] }));
  assert.deepEqual(page.log.at(-1), ['request', 'q', false]);
  await page.view.act(() => useDecisionSubmissions.getState().setSubmission('q', { decision: many, command: {}, status: 'unknown' }));
  assert.deepEqual(page.log.at(-1), ['request', 'q', true]);
  globalThis.__host.showPicks({ decision: many }, [{ picked: ['b'], custom: '' }]);
  const draft = useDecisionDrafts.getState().drafts[JSON.stringify(['c', 'q'])];
  assert.equal(draft.stepIndex, 1);
  assert.deepEqual([...draft.answers[0].picked], ['b']);
  await page.view.act(() => useSessionStore.setState({ pendingDecisions: [{ ...many, expectedVersion: 4 }] }));
  assert.equal(await globalThis.__host.answer({ decision: many }, 'execution.wait.answer', ['b', 'c']), true);
  assert.deepEqual(page.log.at(-1), ['answer', 4, 'execution.wait.answer', ['b', 'c']]);
  await page.view.act(() => useSessionStore.setState({ pendingDecisions: [] }));
  assert.equal(await globalThis.__host.answer({ decision: many }, 'execution.wait.answer', ['b', 'c']), false);
  await page.close();
});

test('the card says how a request is decided and what just happened', async () => {
  const page = await composer();
  await page.press();
  const says = async (state) => {
    await page.view.act(() => useVoiceConversation.setState(state));
    return page.view.container.textContent;
  };
  assert.match(await says({ phase: 'deciding', request: 'voice' }), /by voice or on its card/);
  assert.match(await says({ phase: 'deciding', request: 'screen' }), /on the screen/);
  assert.match(await says({ note: 'Stopped.' }), /Stopped\./);
  await page.close();
});
