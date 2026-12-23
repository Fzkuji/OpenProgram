import assert from "node:assert/strict";
import test from "node:test";
import { createStore } from "zustand/vanilla";
import { joinedWrites } from "../../lib/session-store/one-write.ts";

function counted() {
  const { store, asOneWrite } = joinedWrites();
  const api = createStore(store(() => ({ rows: 0, head: "a" })));
  const told = [];
  const off = api.subscribe((state, previous) => told.push([previous, state]));
  return { api, asOneWrite, told, off };
}

test("several writes reach readers once, from the state before to the state after", () => {
  const { api, asOneWrite, told } = counted();
  const before = api.getState();
  const result = asOneWrite(() => {
    api.setState({ rows: 1 });
    asOneWrite(() => api.setState({ rows: 2 }));
    assert.equal(api.getState().rows, 2, "whoever reads the store meanwhile has the newest state");
    api.setState({ head: "b" });
    assert.equal(told.length, 0);
    return "done";
  });
  assert.equal(result, "done");
  assert.deepEqual(told, [[before, { rows: 2, head: "b" }]]);
});

test("a write outside is told at once, and work that changes nothing tells nothing", () => {
  const { api, asOneWrite, told, off } = counted();
  asOneWrite(() => {});
  assert.equal(told.length, 0);
  api.setState({ rows: 1 });
  assert.equal(told.length, 1);
  off();
  api.setState({ rows: 2 });
  assert.equal(told.length, 1);
});

test("what was written before a failure is told", () => {
  const { api, asOneWrite, told } = counted();
  assert.throws(() => asOneWrite(() => { api.setState({ rows: 1 }); throw new Error("broken"); }), /broken/);
  assert.equal(told.length, 1);
  api.setState({ rows: 2 });
  assert.equal(told.length, 2);
});
