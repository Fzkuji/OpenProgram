import assert from 'node:assert/strict';
import test from 'node:test';
import { BargeIn } from '../../lib/voice/barge-in.ts';
import { PhraseSegmenter } from '../../lib/voice/segmenter.ts';

const feed = (gate, count, level, speaking, sounding) =>
  Array.from({ length: count }, () => gate.push(level, speaking, sounding)).some(Boolean);

test('the echo of the assistant does not interrupt it', () => {
  const gate = new BargeIn();
  assert.equal(feed(gate, 200, 0.5, true, true), false);
  assert.equal(gate.voiceInAir, true);
});

test('a voice clearly louder than the echo interrupts after a quarter of a second', () => {
  const gate = new BargeIn();
  feed(gate, 30, 0.4, true, true);
  assert.equal(feed(gate, 3, 0.8, true, true), false);
  assert.equal(gate.push(0.8, true, true), true);
});

test('with headphones ordinary speech interrupts', () => {
  const gate = new BargeIn();
  feed(gate, 30, 0.05, false, true);
  assert.equal(feed(gate, 4, 0.45, true, true), true);
});

test('a click is too short to interrupt', () => {
  const gate = new BargeIn();
  feed(gate, 30, 0.05, false, true);
  assert.equal(feed(gate, 2, 0.9, true, true), false);
  assert.equal(feed(gate, 20, 0.05, false, true), false);
});

test('without the assistant speaking nothing is an interruption', () => {
  const gate = new BargeIn();
  assert.equal(feed(gate, 50, 0.9, true, false), false);
  assert.equal(gate.voiceInAir, false);
});

test('the segmenter forgets what was heard except for the last part', () => {
  const rate = 16000;
  const frame = (amplitude) => Float32Array.from({ length: 1024 }, (_, i) => amplitude * Math.sin(i / 10));
  const segmenter = new PhraseSegmenter({ sampleRate: rate });
  for (let i = 0; i < 60; i++) segmenter.push(frame(0.3));
  segmenter.restart(600);
  const kept = segmenter.flush();
  assert.ok(kept && kept.length <= 0.6 * rate && kept.length > 0.4 * rate);
  for (let i = 0; i < 60; i++) segmenter.push(frame(0.3));
  segmenter.restart(0);
  assert.equal(segmenter.flush(), null);
});
