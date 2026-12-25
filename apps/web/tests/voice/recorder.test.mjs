// The microphone's audio context: one that starts suspended, or is interrupted
// by a phone call, is resumed while recording and left alone afterwards.
import assert from 'node:assert/strict';
import test from 'node:test';
import { installLoader } from '../_support/load.mjs';

installLoader();
const { VoiceRecorder } = await import('../../lib/voice/recorder.ts');

test('a suspended audio context is resumed while recording only', async () => {
  let context;
  const node = () => ({ connect() {}, disconnect() {} });
  globalThis.AudioContext = class {
    sampleRate = 16_000; state = 'suspended'; resumed = 0; destination = {};
    constructor() { context = this; }
    createMediaStreamSource = node;
    createScriptProcessor = node;
    async resume() { this.resumed += 1; this.state = 'running'; }
    async close() { this.state = 'closed'; }
  };
  Object.defineProperty(globalThis.navigator, 'mediaDevices', { configurable: true, value: {
    getUserMedia: async () => ({ getTracks: () => [{ stop() {} }], getAudioTracks: () => [] }),
  } });
  const recorder = new VoiceRecorder({ onPhrase() {}, onLevel() {} });
  await recorder.start();
  assert.equal(context.resumed, 1);
  context.state = 'interrupted';
  context.onstatechange();
  assert.equal(context.resumed, 2);
  recorder.cancel();
  context.onstatechange();
  assert.equal(context.resumed, 2);
});

test('the microphone of the settings is asked for, and a page without one says why', async () => {
  const asked = [];
  const node = () => ({ connect() {}, disconnect() {} });
  globalThis.AudioContext = class {
    sampleRate = 16_000; state = 'running'; destination = {};
    createMediaStreamSource = node;
    createScriptProcessor = node;
    async close() {}
  };
  const saved = new Map([['openprogram.microphone', 'usb-1']]);
  globalThis.localStorage = { getItem: (key) => saved.get(key) ?? null, setItem: (key, value) => saved.set(key, value), removeItem: (key) => saved.delete(key) };
  const devices = { getUserMedia: async ({ audio }) => { asked.push(audio.deviceId); return { getTracks: () => [], getAudioTracks: () => [] }; } };
  Object.defineProperty(globalThis.navigator, 'mediaDevices', { configurable: true, value: devices });
  const open = async (...rest) => { const recorder = new VoiceRecorder({ onPhrase() {}, onLevel() {} }, ...rest); await recorder.start(); return recorder; };
  (await open()).cancel();
  (await open('other')).cancel();
  saved.clear();
  (await open()).cancel();
  assert.deepEqual(asked, [{ ideal: 'usb-1' }, { exact: 'other' }, undefined]);
  const { dictating } = await import('../../lib/voice/microphone-use.ts');
  const dictation = await open(undefined, true);
  assert.equal(dictating(), true);
  dictation.cancel();
  assert.equal(dictating(), false);
  Object.defineProperty(globalThis.navigator, 'mediaDevices', { configurable: true, value: undefined });
  await assert.rejects(open(), { name: 'SecurityError' });
  delete globalThis.localStorage;
});
