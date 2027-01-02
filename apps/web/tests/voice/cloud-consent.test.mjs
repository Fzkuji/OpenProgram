// Ask before cloud: one question for a service that was not allowed yet, and nothing is sent before the answer.
import assert from "node:assert/strict";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";

const calls = globalThis.__calls = [];
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/ui/confirm-dialog": "export const confirmAction = async (request) => { globalThis.__calls.push(['ask', request.title]); return globalThis.__answer; };",
  },
  replace: {
    "/lib/net/fetch-client.ts": "export const jsonFetch = async (url, init) => { globalThis.__calls.push([url, JSON.parse(init.body).provider]); if (globalThis.__refusal) throw new Error(globalThis.__refusal); return {}; };",
    "/lib/prefs/settings-cache.ts": "export const cachedFetch = async () => globalThis.__status; export const refreshSettings = async (url) => { globalThis.__calls.push(['refresh', url]); return true; }; export const prefetchSettings = async () => {};",
    "/lib/format-utils/toast.ts": "export const showToast = (message) => { globalThis.__calls.push(['toast', message]); };",
  },
});
const { unapprovedServices } = await import("../../lib/voice/speech-service.ts");
const { askForCloud } = await import("../../lib/voice/cloud-consent.ts");
const { toggleReading } = await import("../../lib/voice/read-aloud.ts");
const { useReadAloud } = await import("../../lib/voice/on-demand.ts");

const en = (text) => text;
const ask = { cloud_policy: "ask_before_cloud", cloud_approved_providers: ["groq"] };
const taken = () => calls.splice(0);

test("only a cloud service that was not allowed yet is asked about", () => {
  assert.deepEqual(unapprovedServices(ask, "openai", "elevenlabs", "openai"), ["openai", "elevenlabs"]);
  assert.deepEqual(unapprovedServices(ask, "groq", "local", "none", null), []);
  assert.deepEqual(unapprovedServices({ cloud_policy: "cloud_allowed" }, "openai"), []);
  assert.deepEqual(unapprovedServices({}, "openai"), [], "an older Worker names no policy");
});

test("a yes is kept for every service asked about, a no keeps nothing", async () => {
  globalThis.__answer = true;
  assert.equal(await askForCloud(["groq", "elevenlabs"], en), true);
  assert.deepEqual(taken(), [
    ["ask", "Use Groq and ElevenLabs for speech?"],
    ["/api/voice/cloud-consent", "groq"], ["/api/voice/cloud-consent", "elevenlabs"],
    ["refresh", "/api/voice/status"],
  ]);
  globalThis.__answer = false;
  assert.equal(await askForCloud(["openai"], en), false);
  assert.deepEqual(taken(), [["ask", "Use OpenAI for speech?"]]);
});

test("a permission that could not be saved is none, and says why", async () => {
  globalThis.__answer = true;
  globalThis.__refusal = "forbidden";
  try {
    assert.equal(await askForCloud(["openai"], en), false);
    assert.deepEqual(taken().at(-1), ["toast", "The permission was not saved: forbidden"]);
  } finally {
    delete globalThis.__refusal;
  }
});

test("reading aloud asks first, and sends the text only after a yes", async () => {
  globalThis.__status = { ...ask, speech: { provider: "openai" } };
  const fetched = globalThis.fetch;
  globalThis.fetch = async (url) => { calls.push([url]); return { ok: false, status: 422, json: async () => ({ error: "no key" }) }; };
  try {
    globalThis.__answer = false;
    await toggleReading("m1", "Hello.");
    assert.deepEqual(taken(), [["ask", "Use OpenAI for speech?"]]);
    assert.equal(useReadAloud.getState().id, null);
    globalThis.__answer = true;
    await toggleReading("m1", "Hello.");
    assert.deepEqual(taken().map(([name]) => name),
      ["ask", "/api/voice/cloud-consent", "refresh", "/api/voice/speak", "toast"]);
  } finally {
    globalThis.fetch = fetched;
  }
});
