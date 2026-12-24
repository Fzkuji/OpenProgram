// The microphone across the windows of the App or browser: a dictation in one
// is known in the others until it ends or its window is gone, and a second
// voice conversation is announced.
import assert from 'node:assert/strict';
import test from 'node:test';

globalThis.window = {};
const {
  dictating, onConversationElsewhere, onDictating, reportConversation, reportDictating, reportDictationEnded,
} = await import('../../lib/voice/microphone-use.ts');
const other = new BroadcastChannel('openprogram.microphone');
const arrived = () => new Promise((resolve) => setTimeout(resolve, 60));
test.after(() => other.close());

test('a dictation in another window holds this one until it ends', async () => {
  const seen = [];
  const stop = onDictating((on) => seen.push(on));
  other.postMessage({ kind: 'dictating', on: true });
  await arrived();
  assert.equal(dictating(), true);
  other.postMessage({ kind: 'dictating', on: false });
  await arrived();
  assert.deepEqual(seen, [true, false]);
  stop();
});

test('a window that was closed while it dictated holds nobody', { timeout: 10_000 }, async () => {
  other.postMessage({ kind: 'dictating', on: true });
  await arrived();
  assert.equal(dictating(), true);
  await new Promise((resolve) => setTimeout(resolve, 2700));
  assert.equal(dictating(), false);
});

test('a dictation here is reported once a second, a conversation once', async () => {
  const got = [];
  other.onmessage = ({ data }) => got.push(data);
  for (let i = 0; i < 20; i += 1) reportDictating();
  assert.equal(dictating(), true);
  reportDictationEnded();
  let elsewhere = 0;
  const stop = onConversationElsewhere(() => { elsewhere += 1; });
  reportConversation();
  await arrived();
  assert.deepEqual(got, [{ kind: 'dictating', on: true }, { kind: 'dictating', on: false }, { kind: 'conversation' }]);
  assert.equal(elsewhere, 0, 'the window that begins one does not end its own');
  other.postMessage({ kind: 'conversation' });
  await arrived();
  assert.equal(elsewhere, 1);
  stop();
});
