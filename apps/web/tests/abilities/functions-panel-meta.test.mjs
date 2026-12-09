import assert from "node:assert/strict";
import test from "node:test";

import { installLoader } from "../_support/load.mjs";

// The read is held open by the test, so a pin made while it is in flight
// can be checked against the answer that arrives after it.
installLoader({
  stubs: {
    "@/lib/net/fetch-client": "export const jsonFetch = (url) => globalThis.__metaRead(url);",
  },
});

const { loadProgramsMeta } = await import("../../lib/runtime-bridge/actions/functions-panel.ts");
const { useFunctions } = await import("../../lib/abilities/functions-store.ts");
const { runtimeState } = await import("../../lib/runtime-bridge/state.ts");

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function reset(meta) {
  useFunctions.getState().setMeta(meta);
  runtimeState.programsMeta = { ...meta };
}

test("loadProgramsMeta applies the server's meta when nothing changed meanwhile", async () => {
  reset({ favorites: [], folders: {} });
  globalThis.__metaRead = async () => ({ favorites: ["goal", "app:browser"], folders: {} });

  await loadProgramsMeta();

  assert.deepEqual(useFunctions.getState().meta.favorites, ["goal", "app:browser"]);
  assert.deepEqual(runtimeState.programsMeta.favorites, ["goal", "app:browser"]);
});

test("loadProgramsMeta keeps a pin made while its read was in flight", async () => {
  reset({ favorites: ["goal"], folders: {} });
  const read = deferred();
  globalThis.__metaRead = () => read.promise;

  const loading = loadProgramsMeta();
  await new Promise((r) => setTimeout(r, 0));
  // The user pins an application before the read answers.
  const pinned = { favorites: ["goal", "app:browser"], folders: {} };
  useFunctions.getState().setMeta(pinned);
  runtimeState.programsMeta = { ...pinned };
  read.resolve({ favorites: ["goal"], folders: {} });
  await loading;

  assert.deepEqual(useFunctions.getState().meta.favorites, ["goal", "app:browser"]);
  assert.deepEqual(runtimeState.programsMeta.favorites, ["goal", "app:browser"]);
});

test("a failed read leaves the store and runtimeState as they were", async () => {
  reset({ favorites: ["goal", "app:browser"], folders: {} });
  globalThis.__metaRead = async () => { throw new Error("HTTP 503"); };

  await loadProgramsMeta();

  assert.deepEqual(useFunctions.getState().meta.favorites, ["goal", "app:browser"]);
  assert.deepEqual(runtimeState.programsMeta.favorites, ["goal", "app:browser"]);
});
