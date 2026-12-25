import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const mocks = {
  '@/lib/prefs/settings-cache': 'export const cachedFetch = async () => ({ speech: { provider: globalThis.voices.provider ?? "none" } });',
  '@/lib/net/error-text': 'export const errorDetailText = (d, f) => String(d ?? f);',
  '@/lib/format-utils/toast': 'export const showToast = (m) => globalThis.voices.toasts.push(m);',
  '@/lib/i18n': 'export const translateText = (en) => en;',
  '@/lib/storage/local-storage': 'export const readLocal = () => null; export const writeLocal = () => true; export const removeLocal = () => {};',
  '@/lib/settings/settings-urls': 'export const VOICE_STATUS_URL = "/api/voice/status";',
};
registerHooks({
  resolve(specifier, context, next) {
    if (mocks[specifier]) return { url: 'data:text/javascript,' + encodeURIComponent(mocks[specifier]), shortCircuit: true };
    if (specifier.startsWith('./') && context.parentURL?.startsWith('file:')) {
      const base = new URL(specifier, context.parentURL);
      if (existsSync(fileURLToPath(base) + '.ts')) return next(base.href + '.ts', context);
    }
    return next(specifier, context);
  },
});

const voices = globalThis.voices = { toasts: [], spoken: [], now: null };
globalThis.SpeechSynthesisUtterance = class { constructor(text) { this.text = text; } };
globalThis.window = { speechSynthesis: {
  speak(utterance) { voices.spoken.push(utterance.text); voices.now = utterance; },
  cancel() { const cut = voices.now; voices.now = null; cut?.onerror?.({ error: 'interrupted' }); },
  getVoices: () => [{}],
} };
const { reportDictating, reportDictationEnded } = await import('../../lib/voice/microphone-use.ts');
const { openReading, pauseReading, resumeReading, stopReading, toggleReading } = await import('../../lib/voice/read-aloud.ts');
const { useReadAloud } = await import('../../lib/voice/on-demand.ts');
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
const finish = async () => { const said = voices.now; voices.now = null; said.onend(); await settle(); };
const reset = () => { stopReading(); voices.spoken.length = 0; voices.toasts.length = 0; };

test('text is read as it is given, and the reading ends after the last word', async () => {
  reset();
  const text = openReading('m');
  await settle();
  assert.deepEqual(useReadAloud.getState(), { id: 'm', sounding: false });
  text.say('One.');
  await settle();
  assert.equal(useReadAloud.getState().sounding, true);
  text.say('Two.');
  await finish();
  assert.deepEqual(voices.spoken, ['One.', 'Two.']);
  await finish();
  assert.deepEqual(useReadAloud.getState(), { id: 'm', sounding: false });
  text.end();
  await settle();
  assert.equal(useReadAloud.getState().id, null);
  assert.deepEqual(voices.toasts, []);
});

test('a pause goes on where the voice stopped', async () => {
  reset();
  const text = openReading('m');
  text.say('Alpha beta gamma.');
  await settle();
  voices.now.onboundary({ charIndex: 6 });
  pauseReading();
  await settle();
  assert.equal(useReadAloud.getState().sounding, false);
  assert.deepEqual(voices.spoken, ['Alpha beta gamma.']);
  resumeReading();
  await settle();
  assert.deepEqual(voices.spoken, ['Alpha beta gamma.', 'beta gamma.']);
  assert.deepEqual(voices.toasts, []);
});

test('after Stop nothing more of that text is read', async () => {
  reset();
  const text = openReading('m');
  text.say('One.');
  await settle();
  stopReading();
  text.say('Two.');
  await settle();
  assert.deepEqual(voices.spoken, ['One.']);
  assert.equal(useReadAloud.getState().id, null);
});

test('Read aloud reads a whole reply in pieces and a second press stops it', async () => {
  reset();
  const long = Array.from({ length: 12 }, (_, i) => `This is sentence number ${i + 1} of the reply.`).join(' ');
  const reading = toggleReading('m', long);
  await settle();
  while (voices.now) await finish();
  await reading;
  assert.ok(voices.spoken.length > 1);
  assert.equal(voices.spoken.join(' '), long);
  void toggleReading('n', 'Hello.');
  await settle();
  await toggleReading('n', 'Hello.');
  assert.equal(useReadAloud.getState().id, null);
});

test('a dictation holds the voice until it ends, also when the user pauses it meanwhile', async () => {
  reset();
  const text = openReading('m');
  text.say('Alpha beta.');
  await settle();
  voices.now.onboundary({ charIndex: 6 });
  reportDictating();
  await settle();
  assert.equal(useReadAloud.getState().sounding, false);
  pauseReading();
  reportDictationEnded();
  await settle();
  assert.deepEqual(voices.spoken, ['Alpha beta.'], 'the user still speaks');
  resumeReading();
  await settle();
  assert.deepEqual(voices.spoken, ['Alpha beta.', 'beta.']);
  stopReading();
  reportDictating();
  openReading('n').say('Later.');
  await settle();
  assert.deepEqual(voices.spoken.slice(2), [], 'a reading that begins during a dictation waits');
  reportDictationEnded();
  await settle();
  assert.deepEqual(voices.spoken.slice(2), ['Later.']);
  stopReading();
});

test("a service's pieces play on one element, and a stopped reading does not end the next one", async () => {
  reset();
  voices.provider = 'openai';
  const players = [];
  globalThis.Audio = class extends EventTarget {
    constructor() { super(); this.played = []; players.push(this); }
    async play() { this.played.push(this.src); }
    pause() {}
  };
  const fetched = globalThis.fetch;
  globalThis.fetch = async () => ({ ok: true, blob: async () => new Blob(['mp3']) });
  try {
    void toggleReading('a', 'First.');
    await settle();
    assert.equal(useReadAloud.getState().sounding, true);
    void toggleReading('b', 'Second.');
    await settle();
    assert.deepEqual(useReadAloud.getState(), { id: 'b', sounding: true });
    assert.equal(players.length, 1);
    assert.equal(new Set(players[0].played).size, 2);
    stopReading();
    void toggleReading('c', 'Third.');
    await settle();
    players[0].dispatchEvent(new Event('ended'));
    await settle();
    assert.equal(useReadAloud.getState().id, null);
    assert.deepEqual(voices.toasts, []);
  } finally {
    globalThis.fetch = fetched;
    voices.provider = undefined;
    delete globalThis.Audio;
  }
});
