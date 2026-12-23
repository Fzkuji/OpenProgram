import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const mocks = {
  '@/lib/format-utils/toast': 'export const showToast = (m, o) => globalThis.talk.toasts.push([m, o]);',
  '@/lib/i18n': 'export const translateText = (en) => en;',
  '@/lib/settings/settings-urls': 'export const VOICE_STATUS_URL = "/api/voice/status";',
  '@/lib/session-store': `export const useSessionStore = {
    getState: () => globalThis.talk.store,
    subscribe: (fn) => { globalThis.talk.readers.add(fn); return () => globalThis.talk.readers.delete(fn); },
  };`,
  '@/lib/session-store/row-text': 'export const subscribeRowText = () => () => {};',
  './recorder': `export const FRAME_MS = 64;
    export class VoiceRecorder {
      constructor(callbacks) { this.callbacks = callbacks; this.restarts = []; globalThis.talk.recorder = this; }
      async start() { if (globalThis.talk.micError) throw globalThis.talk.micError; }
      restart(keep = 0) { this.restarts.push(keep); }
      cancel() { this.released = true; }
    }`,
  './read-aloud': `const t = () => globalThis.talk;
    export const useReadAloud = { getState: () => ({ sounding: t().sounding }) };
    export const systemVoicesReady = async () => t().voices;
    export const openReading = (id) => { t().log.push('open ' + id); return { say: (w) => t().log.push('say ' + w), end: () => t().log.push('end') }; };
    export const pauseReading = () => { t().sounding = false; t().log.push('pause'); };
    export const resumeReading = () => { t().sounding = true; t().log.push('resume'); };
    export const stopReading = () => { t().sounding = false; t().log.push('stop'); };`,
};
const web = new URL('../../', import.meta.url);
registerHooks({
  resolve(specifier, context, next) {
    if (mocks[specifier]) return { url: 'data:text/javascript,' + encodeURIComponent(mocks[specifier]), shortCircuit: true };
    const base = specifier.startsWith('@/') ? new URL(specifier.slice(2), web)
      : specifier.startsWith('./') && context.parentURL?.startsWith('file:') ? new URL(specifier, context.parentURL) : null;
    if (base && !/\.[cm]?[jt]s$/.test(base.pathname) && existsSync(fileURLToPath(base) + '.ts')) return next(base.href + '.ts', context);
    return next(specifier, context);
  },
});
const {
  endVoiceConversation, joinConversation, setDecisionOpen, startVoiceConversation, useVoiceConversation,
} = await import('../../lib/voice/conversation.ts');

const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
const phase = () => useVoiceConversation.getState().phase;

function status(over = {}) {
  return { resolved_engine: 'openai', engines: [{ id: 'openai', available: true }, { id: 'local', available: true, model_ready: false }],
    speech: { provider: 'none', engines: [] }, ...over };
}

async function fixture(fn, { voiceStatus = status(), voices = true, micError = null } = {}) {
  const talk = globalThis.talk = {
    toasts: [], log: [], readers: new Set(), sent: [], drafts: [], said: [], sounding: false, voices, micError, accept: true,
    store: { messageOrder: {}, rowsByView: {}, runningTasks: {} },
  };
  const fetched = globalThis.fetch;
  globalThis.fetch = async (url) => String(url).includes('transcribe')
    ? { ok: true, json: async () => ({ text: talk.said.shift() ?? '' }) }
    : { ok: true, json: async () => voiceStatus };
  talk.write = (id, fields) => {
    const rows = talk.store.rowsByView.c ??= {};
    if (!rows[id]) (talk.store.messageOrder.c ??= []).push(id);
    rows[id] = { id, role: 'assistant', rowKind: 'assistant', status: 'streaming', content: '', ...rows[id], ...fields };
    for (const read of talk.readers) read();
  };
  talk.text = (id, texts, state = 'streaming') => talk.write(id, {
    status: state, blocks: texts.map((t) => t === null ? { type: 'tool' } : { type: 'text', text: t }) });
  talk.frames = (count, level, speaking) => { for (let i = 0; i < count; i++) talk.recorder.callbacks.onLevel(level, speaking); };
  // Speaking, the phrase cut at a pause, then the rest of the pause.
  talk.speak = async (words) => {
    talk.said.push(words);
    talk.frames(10, 0.8, true);
    talk.frames(11, 0.1, false);
    talk.recorder.callbacks.onPhrase(new Blob(['wav']));
    await settle();
    talk.frames(20, 0.1, false);
    await settle();
  };
  const leave = joinConversation({
    send: async (text) => { talk.sent.push(text); return talk.accept; },
    toDraft: (text) => talk.drafts.push(text),
  });
  try {
    await startVoiceConversation('c');
    talk.log.length = 0;
    await fn(talk);
  } finally {
    endVoiceConversation();
    leave();
    globalThis.fetch = fetched;
  }
}

test('what is said is sent after the pause, two phrases as one message', () => fixture(async (talk) => {
  assert.equal(phase(), 'listening');
  assert.equal(useVoiceConversation.getState().recognizer, 'openai');
  talk.said.push('Hello there.', 'How are you?');
  talk.frames(10, 0.8, true);
  assert.equal(phase(), 'hearing');
  talk.frames(11, 0.1, false);
  talk.recorder.callbacks.onPhrase(new Blob(['a']));
  await settle();
  talk.frames(3, 0.1, false);
  assert.equal(phase(), 'transcribing');
  assert.deepEqual(talk.sent, []);
  talk.frames(10, 0.8, true);
  talk.frames(11, 0.1, false);
  talk.recorder.callbacks.onPhrase(new Blob(['b']));
  await settle();
  talk.frames(20, 0.1, false);
  await settle();
  assert.deepEqual(talk.sent, ['Hello there. How are you?']);
}));

test('the reply is read while it is written, without what was there before', () => fixture(async (talk) => {
  talk.text('old', ['An old answer.'], 'done');
  assert.deepEqual(talk.log, []);
  await talk.speak('Hi');
  talk.log.length = 0;
  talk.text('new', ['First. Sec']);
  assert.deepEqual(talk.log, ['open new', 'say First.']);
  talk.text('new', ['First. Second', null, 'Third']);
  talk.text('new', ['First. Second', null, 'Third'], 'done');
  assert.deepEqual(talk.log, ['open new', 'say First.', 'say Second', 'say Third', 'end']);
}));

test('speaking over the voice holds it, sends the words and skips the rest of the text', () => fixture(async (talk) => {
  talk.text('r', ['One. Two']);
  talk.sounding = true;
  talk.frames(30, 0.2, false);
  assert.equal(phase(), 'speaking');
  talk.log.length = 0;
  await talk.speak('Wait, use the other file');
  assert.equal(talk.log[0], 'pause');
  assert.ok(talk.recorder.restarts.includes(600));
  assert.deepEqual(talk.sent, ['Wait, use the other file']);
  assert.ok(talk.log.includes('stop') && !talk.log.includes('resume'));
  talk.log.length = 0;
  talk.text('r', ['One. Two. Three.']);
  assert.deepEqual(talk.log, []);
  talk.text('r', ['One. Two. Three.', null, 'The other file. ']);
  assert.deepEqual(talk.log, ['open r', 'say The other file.']);
}));

test('a noise without words lets the voice go on', () => fixture(async (talk) => {
  talk.text('r', ['One. Two']);
  talk.sounding = true;
  talk.frames(30, 0.2, false);
  talk.log.length = 0;
  await talk.speak('[BLANK_AUDIO]');
  assert.deepEqual(talk.log, ['pause', 'resume']);
  assert.deepEqual(talk.sent, []);
}));

test("the assistant's own voice is not transcribed", () => fixture(async (talk) => {
  talk.text('r', ['One. Two']);
  talk.sounding = true;
  talk.frames(40, 0.5, true);
  talk.recorder.callbacks.onPhrase(new Blob(['echo']));
  talk.sounding = false;
  talk.frames(30, 0.1, false);
  await settle();
  assert.deepEqual(talk.sent, []);
  assert.deepEqual(talk.recorder.restarts, [0]);
  assert.equal(phase(), 'listening');
}));

test('while a request waits nothing said is sent', () => fixture(async (talk) => {
  setDecisionOpen(true);
  await talk.speak('yes');
  assert.equal(phase(), 'deciding');
  assert.deepEqual(talk.sent, []);
  setDecisionOpen(false);
  talk.said.length = 0;
  await talk.speak('Go on');
  assert.deepEqual(talk.sent, ['Go on']);
}));

test('a message that was not taken goes into the input box and ends the conversation', () => fixture(async (talk) => {
  talk.accept = false;
  await talk.speak('Lost words');
  assert.deepEqual(talk.drafts, ['Lost words']);
  assert.equal(useVoiceConversation.getState().chat, null);
  assert.equal(talk.recorder.released, true);
}));

test('nothing is downloaded: a missing local model is named', () =>
  fixture(async (talk) => {
    assert.equal(talk.recorder, undefined);
    assert.match(talk.toasts[0][0], /not downloaded yet/);
    assert.equal(talk.toasts[0][1].link.href, '/settings/features');
    assert.equal(useVoiceConversation.getState().chat, null);
  }, { voiceStatus: status({ resolved_engine: 'local' }) }));

test('a browser without voices and a refused microphone end it with the reason', async () => {
  await fixture(async (talk) => {
    assert.match(talk.toasts[0][0], /no voice/);
    assert.equal(talk.recorder, undefined);
  }, { voices: false });
  await fixture(async (talk) => {
    assert.match(talk.toasts[0][0], /Could not open the microphone/);
    assert.equal(talk.recorder.released, true);
  }, { micError: new Error('busy') });
});

test('a chat that no composer shows any more ends the conversation', () => fixture(async (talk) => {
  joinConversation({ send: async () => true, toDraft() {} })();
  assert.equal(useVoiceConversation.getState().chat, 'c');
  await new Promise((resolve) => setTimeout(resolve, 1100));
  assert.equal(useVoiceConversation.getState().chat, null);
  assert.equal(talk.recorder.released, true);
}));
