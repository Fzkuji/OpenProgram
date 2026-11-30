import assert from 'node:assert/strict';
import test from 'node:test';
import { createDecorationRedraw, isRendered } from '../../../components/files/explorer/decoration-redraw.ts';

function harness(visible = true) {
  const frames = new Map();
  let next = 1;
  const state = { visible, draws: 0 };
  const redraw = createDecorationRedraw({
    redraw: () => { state.draws++; },
    visible: () => state.visible,
    requestFrame: callback => { const id = next++; frames.set(id, callback); return id; },
    cancelFrame: id => { frames.delete(id); },
  });
  const tick = () => { const pending = [...frames.values()]; frames.clear(); for (const callback of pending) callback(); };
  return { state, redraw, tick, frames };
}

test('many folder values in one frame draw once', () => {
  const { state, redraw, tick, frames } = harness();
  for (let index = 0; index < 40; index++) redraw.request();
  assert.equal(frames.size, 1);
  assert.equal(state.draws, 0);
  tick();
  assert.equal(state.draws, 1);
  tick();
  assert.equal(state.draws, 1);
  redraw.request();
  tick();
  assert.equal(state.draws, 2);
});

test('a hidden tree draws nothing, then draws once when shown', () => {
  const { state, redraw, tick } = harness(false);
  for (let index = 0; index < 10; index++) { redraw.request(); tick(); }
  assert.equal(state.draws, 0);
  redraw.resume();
  assert.equal(state.draws, 0);
  state.visible = true;
  redraw.resume();
  assert.equal(state.draws, 1);
  redraw.resume();
  tick();
  assert.equal(state.draws, 1);
});

test('showing again draws at once instead of waiting a frame, and only if owed', () => {
  const { state, redraw, tick, frames } = harness();
  redraw.resume();
  assert.equal(state.draws, 0);
  redraw.request();
  redraw.resume();
  assert.equal(state.draws, 1);
  assert.equal(frames.size, 0);
  tick();
  assert.equal(state.draws, 1);
});

test('cancel drops the pending draw; later requests still draw', () => {
  const { state, redraw, tick } = harness();
  redraw.request();
  redraw.cancel();
  tick();
  redraw.resume();
  assert.equal(state.draws, 0);
  redraw.request();
  tick();
  assert.equal(state.draws, 1);
});

test('isRendered is false when detached or without a box', () => {
  assert.equal(isRendered(null), false);
  assert.equal(isRendered({ isConnected: false, getClientRects: () => [{}] }), false);
  assert.equal(isRendered({ isConnected: true, getClientRects: () => [] }), false);
  assert.equal(isRendered({ isConnected: true, getClientRects: () => [{}] }), true);
});
