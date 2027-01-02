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
    export const systemVoicesReady = async () => t().voices;
    export const openReading = (id) => { t().reading = id; t().log.push('open ' + id); return { say: (w) => t().log.push('say ' + w), end: () => t().log.push('end') }; };
    export const pauseReading = () => { t().sounding = false; t().log.push('pause'); };
    export const resumeReading = () => { t().sounding = true; t().log.push('resume'); };
    export const stopReading = () => { t().sounding = false; t().reading = null; t().log.push('stop'); };`,
  './cloud-consent': 'export const askForCloud = async (ids) => { globalThis.talk.asked.push(ids); return globalThis.talk.allowed; };',
  './on-demand': `export { NOT_TALKING, useVoiceConversation } from ${JSON.stringify(new URL('../../lib/voice/on-demand.ts', import.meta.url).href)};
    export const useReadAloud = { getState: () => ({ sounding: globalThis.talk.sounding, id: globalThis.talk.reading }) };`,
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
  endVoiceConversation, joinConversation, setOpenRequest, startVoiceConversation,
} = await import('../../lib/voice/conversation.ts');
const { useVoiceConversation } = await import('../../lib/voice/on-demand.ts');

const { reportDictating, reportDictationEnded } = await import('../../lib/voice/microphone-use.ts');
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
const phase = () => useVoiceConversation.getState().phase;

function status(over = {}) {
  return { resolved_engine: 'openai', engines: [{ id: 'openai', available: true }, { id: 'local', available: true, model_ready: false }],
    speech: { provider: 'none', engines: [] }, ...over };
}

async function fixture(fn, { voiceStatus = status(), voices = true, micError = null, allowed = true } = {}) {
  const talk = globalThis.talk = {
    toasts: [], asked: [], allowed, log: [], readers: new Set(), sent: [], drafts: [], said: [], sounding: false, reading: null, voices, micError,
    accept: true, running: false, stops: 0, answers: [], picks: [], confirm: true,
    store: { messageOrder: {}, rowsByView: {}, runningTasks: {} },
  };
  const fetched = globalThis.fetch;
  globalThis.fetch = async (url) => {
    if (!String(url).includes('transcribe')) return { ok: true, json: async () => voiceStatus };
    const next = talk.said.shift() ?? '';
    if (next instanceof Error) throw next;
    return typeof next === 'string' ? { ok: true, json: async () => ({ text: next }) } : { ok: false, json: async () => next };
  };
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
    stop: () => { if (talk.running) talk.stops += 1; return talk.running; },
    answer: async (info, action, value) => { talk.answers.push([info.decision.id, action, value]); return talk.confirm; },
    showPicks: (info, picks) => talk.picks.push(structuredClone([...picks])),
  });
  // The voice reads the words to their end.
  talk.finishReading = () => { talk.reading = null; talk.sounding = false; talk.frames(8, 0.1, false); };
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

const approval = (over = {}) => ({
  title: 'Run this command?', subject: 'npm test',
  decision: { id: 'q1', kind: 'approval', prompt: '', options: [], risk_level: 'medium', tool: 'bash', args: { command: 'npm test' } }, ...over,
});

test('an approval is read out and takes only the phrase for it', () => fixture(async (talk) => {
  setOpenRequest(approval());
  talk.frames(20, 0.1, false);
  assert.equal(phase(), 'deciding');
  assert.equal(useVoiceConversation.getState().request, 'voice');
  assert.deepEqual(talk.log.slice(-3), ['open request:q1', 'say Run this command?\nnpm test\nSay “allow once” or “deny”.', 'end']);
  talk.finishReading();
  await talk.speak('Yes');
  assert.deepEqual([talk.sent, talk.answers], [[], []]);
  talk.frames(1, 0.1, false);
  assert.match(talk.log.at(-2), /^say I heard: Yes\./);
  assert.match(useVoiceConversation.getState().note, /Heard: Yes/);
  talk.finishReading();
  await talk.speak('Allow once.');
  assert.deepEqual(talk.answers, [['q1', 'execution.wait.answer', { answer: 'approve', scope: 'once' }]]);
  setOpenRequest(null);
  await talk.speak('Go on');
  assert.deepEqual(talk.sent, ['Go on']);
}));

test('what was said before a request stays a message and is sent after it', () => fixture(async (talk) => {
  talk.said.push('Also run the linter');
  talk.frames(10, 0.8, true);
  setOpenRequest(approval());
  talk.frames(11, 0.1, false);
  talk.recorder.callbacks.onPhrase(new Blob(['a']));
  await settle();
  talk.frames(25, 0.1, false);
  assert.deepEqual([talk.sent, talk.answers], [[], []]);
  talk.finishReading();
  await talk.speak('No.');
  assert.deepEqual(talk.answers, [['q1', 'execution.wait.decline', undefined]]);
  setOpenRequest(null);
  talk.frames(25, 0.1, false);
  await settle();
  assert.deepEqual(talk.sent, ['Also run the linter']);
}));

test('nothing the voice says of a request is kept as its answer', () => fixture(async (talk) => {
  setOpenRequest(approval());
  talk.frames(20, 0.1, false);
  talk.sounding = true;
  talk.frames(10, 0.3, true);
  talk.recorder.restarts.length = 0;
  // The user speaks over it: the microphone starts from here, without the last syllables of the voice.
  talk.frames(6, 0.9, true);
  assert.deepEqual(talk.recorder.restarts, [0]);
  assert.equal(talk.log.at(-1), 'pause');
}));

test('a critical operation is refused by voice and allowed only on the screen', () => fixture(async (talk) => {
  const critical = approval();
  critical.decision.risk_level = 'high';
  setOpenRequest(critical);
  talk.frames(20, 0.1, false);
  assert.equal(useVoiceConversation.getState().request, 'screen');
  talk.finishReading();
  await talk.speak('allow once');
  assert.deepEqual(talk.answers, []);
  await talk.speak('deny');
  assert.deepEqual(talk.answers, [['q1', 'execution.wait.decline', undefined]]);
}));

test('an answer that is not confirmed is left to the card', () => fixture(async (talk) => {
  talk.confirm = false;
  setOpenRequest(approval());
  talk.frames(20, 0.1, false);
  talk.finishReading();
  await talk.speak('allow once');
  assert.match(useVoiceConversation.getState().note, /not confirmed/);
  setOpenRequest(approval({ unconfirmed: true }));
  talk.frames(20, 0.1, false);
  assert.match(talk.log.at(-2), /not confirmed that your answer arrived/);
  talk.finishReading();
  await talk.speak('deny');
  assert.equal(talk.answers.length, 1);
}));

test('several questions are asked one after the other and shown on the card', () => fixture(async (talk) => {
  setOpenRequest({ decision: { id: 'q2', kind: 'ask_many', prompt: '', options: [], questions: [
    { prompt: 'Size?', options: ['S', 'L'], multi: false, allow_custom: false },
    { prompt: 'Color?', options: ['Red', 'Blue'], multi: false, allow_custom: false },
  ] } });
  talk.frames(20, 0.1, false);
  talk.finishReading();
  await talk.speak('Two');
  talk.frames(1, 0.1, false);
  assert.match(talk.log.at(-2), /^say Question 2 of 2\. Color\?/);
  talk.finishReading();
  await talk.speak('the first one');
  assert.deepEqual(talk.answers, [['q2', 'execution.wait.answer', ['L', 'Red']]]);
  assert.deepEqual(talk.picks.at(0), [{ picked: ['L'], custom: '' }]);
}));

test('a request waits until the reply before it has been read', () => fixture(async (talk) => {
  talk.text('r', ['I will run the tests. ']);
  assert.equal(talk.reading, 'r');
  setOpenRequest(approval());
  talk.frames(20, 0.1, false);
  assert.ok(!talk.log.includes('open request:q1'));
  talk.finishReading();
  assert.ok(talk.log.includes('open request:q1'));
}));

test('a spoken stop ends the turn and is no message', () => fixture(async (talk) => {
  talk.running = true;
  await talk.speak('Stop.');
  assert.deepEqual([talk.stops, talk.sent], [1, []]);
  assert.equal(useVoiceConversation.getState().note, 'Stopped.');
  talk.running = false;
  await talk.speak('停！');
  assert.equal(useVoiceConversation.getState().note, 'Nothing is running.');
  await talk.speak('Stop using tabs');
  assert.deepEqual(talk.sent, ['Stop using tabs']);
  await talk.speak('End conversation');
  assert.equal(useVoiceConversation.getState().chat, null);
}));

test('a message with a missing phrase is not sent: the rest goes into the input box', () => fixture(async (talk) => {
  talk.said.push('Delete the folder', { error: 'No speech was recognized.' });
  talk.frames(10, 0.8, true);
  talk.recorder.callbacks.onPhrase(new Blob(['a']));
  talk.recorder.callbacks.onPhrase(new Blob(['b']));
  await settle();
  talk.frames(25, 0.1, false);
  await settle();
  assert.deepEqual(talk.sent, []);
  assert.deepEqual(talk.drafts, ['Delete the folder']);
  assert.match(talk.toasts[0][0], /No speech was recognized\. The rest is in the input box/);
  assert.equal(useVoiceConversation.getState().chat, 'c', 'the conversation goes on');
}));

test('a Worker that does not answer is asked once more, then named', () => fixture(async (talk) => {
  const gone = () => new TypeError('Failed to fetch');
  talk.said.push(gone(), 'Hello');
  talk.frames(10, 0.8, true);
  talk.recorder.callbacks.onPhrase(new Blob(['a']));
  await new Promise((resolve) => setTimeout(resolve, 1600));
  talk.frames(25, 0.1, false);
  await settle();
  assert.deepEqual(talk.sent, ['Hello']);
  talk.said.push(gone(), gone());
  talk.frames(10, 0.8, true);
  talk.recorder.callbacks.onPhrase(new Blob(['b']));
  await new Promise((resolve) => setTimeout(resolve, 1600));
  talk.frames(25, 0.1, false);
  await settle();
  assert.match(talk.toasts[0][0], /Worker does not answer/);
}));

test('while someone dictates nothing is heard, and another conversation ends this one', () => fixture(async (talk) => {
  assert.deepEqual(talk.recorder.restarts, []);
  reportDictating();
  talk.frames(3, 0.8, true);
  assert.equal(phase(), 'held');
  talk.recorder.callbacks.onPhrase(new Blob(['dictated']));
  reportDictationEnded();
  talk.frames(30, 0.1, false);
  await settle();
  assert.deepEqual(talk.sent, []);
  assert.equal(talk.recorder.restarts.length, 2);
  await talk.speak('For you');
  assert.deepEqual(talk.sent, ['For you']);
}));

test('a reply that ends with an error says so once, an old one does not', () => fixture(async (talk) => {
  talk.text('old', ['Old. '], 'error');
  assert.deepEqual(talk.log, []);
  await talk.speak('Hi');
  talk.log.length = 0;
  talk.text('new', ['One. ']);
  talk.text('new', ['One. '], 'error');
  talk.text('new', ['One. '], 'error');
  assert.equal(talk.log.filter((entry) => /stopped with an error/.test(entry)).length, 1);
}));

test('a microphone that gives no voice is mentioned once', () => fixture(async (talk) => {
  talk.frames(200, 0, false);
  assert.match(useVoiceConversation.getState().note, /Nothing heard yet/);
}));

test('a message that was not taken goes into the input box and ends the conversation', () => fixture(async (talk) => {
  talk.accept = false;
  await talk.speak('Lost words');
  assert.deepEqual(talk.drafts, ['Lost words']);
  assert.equal(useVoiceConversation.getState().chat, null);
  assert.equal(talk.recorder.released, true);
}));

test('a phrase still being transcribed at the end reaches the input box, or its loss is said', async () => {
  const ending = (outcome) => fixture(async (talk) => {
    talk.said.push('First.');
    talk.recorder.callbacks.onPhrase(new Blob(['a']));
    await settle();
    let answer;
    const fetched = globalThis.fetch;
    globalThis.fetch = () => new Promise((resolve) => { answer = resolve; });
    talk.recorder.callbacks.onPhrase(new Blob(['b']));
    endVoiceConversation();
    await settle();
    globalThis.fetch = fetched;
    answer(outcome);
    await settle();
    globalThis.ended = talk;
  });
  await ending({ ok: true, json: async () => ({ text: 'Second.' }) });
  assert.deepEqual([globalThis.ended.drafts, globalThis.ended.toasts], [['First. Second.'], []]);
  await ending({ ok: false, json: async () => ({ error: 'the key is refused' }) });
  assert.deepEqual(globalThis.ended.drafts, ['First.']);
  assert.match(globalThis.ended.toasts[0][0], /could not be transcribed.*the key is refused/);
});

test('nothing is downloaded: a missing local model is named', () =>
  fixture(async (talk) => {
    assert.equal(talk.recorder, undefined);
    assert.match(talk.toasts[0][0], /not downloaded yet/);
    assert.equal(talk.toasts[0][1].link.href, '/settings/features');
    assert.equal(useVoiceConversation.getState().chat, null);
  }, { voiceStatus: status({ resolved_engine: 'local' }) }));

test('the recognizer and the reader are asked about in one question before the microphone opens', async () => {
  const voiceStatus = status({ cloud_policy: 'ask_before_cloud', cloud_approved_providers: [],
    speech: { provider: 'elevenlabs', engines: [{ id: 'elevenlabs', available: true }] } });
  await fixture(async (talk) => {
    assert.deepEqual(talk.asked, [['openai', 'elevenlabs']]);
    assert.equal(phase(), 'listening');
  }, { voiceStatus });
  await fixture(async (talk) => {
    assert.equal(talk.recorder, undefined);
    assert.equal(useVoiceConversation.getState().chat, null);
    assert.deepEqual(talk.toasts, []);
  }, { voiceStatus, allowed: false });
});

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
