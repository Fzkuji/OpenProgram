// Settings → Voice: the key of ElevenLabs is entered and removed here, the
// system voice is chosen per device, a service that is not offered is named,
// privacy and audio-message settings are persisted, and a Worker that does not
// answer is said.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/live-control/use-live-control-bar": "export const useLiveControlAvailable = () => false;",
    "next/link": "import { createElement as h } from 'react'; export default ({ href, children, ...rest }) => h('a', { href, ...rest }, children);",
  },
  replace: {
    "/components/ui/select.tsx": "import { createElement as h } from 'react'; export const SimpleSelect = ({ value, onValueChange, options, size, ...rest }) => h('select', { value, onChange: () => {}, ref: (node) => { if (node) node.pick = onValueChange; }, ...rest }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
    "/components/ui/switch.tsx": "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, ...rest }) => h('button', { type: 'button', role: 'switch', 'aria-checked': String(Boolean(checked)), onClick: () => onCheckedChange?.(!checked), ...rest });",
    "/components/ui/confirm-dialog.tsx": "import { createElement as h } from 'react'; export const confirmAction = async () => true; export const ConfirmDialog = ({ onConfirm }) => h('button', { type: 'button', 'data-confirm': '', onClick: onConfirm }, 'sure');",
    "/lib/voice/read-aloud.ts": "export const useReadAloud = (pick) => pick({ id: null, sounding: false }); export const toggleReading = async (id, text) => { globalThis.__read = text; };",
    "/lib/voice/recorder.ts": "export const FRAME_MS = 64; export class VoiceRecorder { constructor(callbacks) { this.callbacks = callbacks; globalThis.__recorder = this; } async start() { if (globalThis.__micError) throw globalThis.__micError; } cancel() { this.released = true; } }",
  },
});
installDom();
const { createElement: h } = await import("react");
const { VoiceSettings } = await import("../../components/settings/sections/voice-settings.tsx");
const { useSystemVoice, systemVoiceFor } = await import("../../lib/voice/system-voice.ts");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); });

function serve({
  provider = "none",
  key = "",
  down = false,
  engine = "openai",
  said = "Hello there.",
  cloudPolicy = "ask_before_cloud",
  approvedProviders = [],
  autoVoice = true,
  maxMinutes = 30,
  audioMode = "auto",
} = {}) {
  const calls = [];
  const state = { provider, key, down, engine, cloudPolicy, approvedProviders, autoVoice, maxMinutes, audioMode };
  globalThis.fetch = async (url, init = {}) => {
    const method = init.method ?? "GET";
    if (String(url).includes("/transcribe")) return new Response(JSON.stringify({ text: said }));
    if (method !== "GET") calls.push([method, String(url), init.body ? JSON.parse(init.body) : null]);
    if (state.down) throw new TypeError("Failed to fetch");
    const answer = (body) => new Response(body === null ? null : JSON.stringify(body), { status: body === null ? 204 : 200 });
    if (String(url).includes("/api/config/key/")) {
      if (method === "DELETE") { state.key = ""; return answer(null); }
      return answer({ has_value: Boolean(state.key), masked: state.key ? "sk…9999" : "" });
    }
    if (String(url) === "/api/config") {
      state.key = JSON.parse(init.body).api_keys.ELEVENLABS_API_KEY;
      return answer({ saved: true });
    }
    if (String(url) === "/api/settings") {
      const payload = JSON.parse(init.body);
      if (payload.key === "voice.cloud_policy") state.cloudPolicy = payload.value;
      if (payload.key === "voice.cloud_approved_providers") state.approvedProviders = payload.value;
      if (payload.key === "voice.auto_transcribe_voice_messages") state.autoVoice = payload.value;
      if (payload.key === "voice.max_auto_transcribe_minutes") state.maxMinutes = payload.value;
      if (payload.key === "voice.audio_attachment_mode") state.audioMode = payload.value;
      return answer({ key: payload.key, value: payload.value });
    }
    return answer({
      engine: "auto", language: "auto", model: "",
      cloud_policy: state.cloudPolicy,
      cloud_approved_providers: state.approvedProviders,
      auto_transcribe_voice_messages: state.autoVoice,
      max_auto_transcribe_minutes: state.maxMinutes,
      audio_attachment_mode: state.audioMode,
      resolved_engine: state.engine, resolved_model: "m", default_models: {},
      engines: [{ id: "openai", available: true, detail: "" }],
      speech: { provider: state.provider, voice: "", engines: [{ id: "openai", available: false }, { id: "elevenlabs", available: Boolean(state.key) }] },
    });
  };
  return { calls, state };
}

async function open(options) {
  const served = serve(options);
  const view = await render(h(VoiceSettings));
  await view.act(settle);
  await view.act(settle);
  const button = (name) => [...view.container.querySelectorAll("button")].find((node) => node.textContent.includes(name));
  return { ...served, view, button, says: () => view.container.textContent,
    press: (name) => view.act(async () => { button(name).click(); await settle(); await settle(); }) };
}
const props = (node) => node[Object.keys(node).find((key) => key.startsWith("__reactProps"))];

test("the ElevenLabs key is saved to the credential store and can be removed", async () => {
  const page = await open({ provider: "elevenlabs" });
  assert.match(page.says(), /No API key\. Add one below\./);
  assert.equal(page.button("Remove"), undefined);
  const field = page.view.container.querySelector("#api-key-ELEVENLABS_API_KEY");
  await page.view.act(() => props(field).onChange({ target: { value: "key-123456" } }));
  await page.press("Save");
  assert.deepEqual(page.calls.at(-1), ["POST", "/api/config", { api_keys: { ELEVENLABS_API_KEY: "key-123456" } }]);
  assert.match(page.says(), /Configured/);
  assert.match(page.says(), /sent to ElevenLabs/);
  await page.press("Remove");
  await page.press("sure");
  assert.deepEqual(page.calls.at(-1), ["DELETE", "/api/config/key/ELEVENLABS_API_KEY", null]);
  assert.match(page.says(), /Not set/);
  await page.view.unmount();
});

test("the system voice is chosen for this device and reads its own language", async () => {
  const voices = [{ voiceURI: "u:hui", name: "Huihui", lang: "zh-CN" }, { voiceURI: "u:zira", name: "Zira", lang: "en-US" }];
  window.speechSynthesis = { getVoices: () => voices, addEventListener() {}, removeEventListener() {} };
  const page = await open();
  const pick = [...page.view.container.querySelectorAll("select")].find((node) => node.textContent.includes("Huihui"));
  await page.view.act(() => pick.pick("u:hui"));
  assert.equal(localStorage.getItem("openprogram.systemVoice"), "u:hui");
  assert.equal(systemVoiceFor("zh-CN", voices).name, "Huihui");
  assert.equal(systemVoiceFor("zh-TW", voices).name, "Huihui");
  assert.equal(systemVoiceFor("en-US", voices), null, "text in another language keeps the default");
  await page.view.act(() => pick.pick("default"));
  assert.equal(useSystemVoice.getState().uri, "");
  await page.press("Play");
  assert.equal(globalThis.__read, "This is how replies sound.");
  await page.view.unmount();
  delete window.speechSynthesis;
});

test("a microphone is chosen for this device and tested with a sentence", async () => {
  let list = [{ kind: "audioinput", deviceId: "", label: "" }];
  Object.defineProperty(globalThis.navigator, "mediaDevices", { configurable: true, value: {
    enumerateDevices: async () => list, addEventListener() {}, removeEventListener() {},
  } });
  const page = await open();
  assert.match(page.says(), /Test the microphone once to list/);
  list = [{ kind: "audioinput", deviceId: "default", label: "Default" }, { kind: "audioinput", deviceId: "usb-1", label: "USB mic" }, { kind: "audiooutput", deviceId: "x", label: "Speaker" }];
  await page.press("Test");
  assert.match(page.says(), /Say a sentence, then pause/);
  const picker = () => [...page.view.container.querySelectorAll("select")].find((node) => node.getAttribute("aria-label") === "Microphone");
  assert.deepEqual([...picker().querySelectorAll("option")].map((node) => node.textContent), ["System default", "USB mic"]);
  await page.view.act(async () => { await globalThis.__recorder.callbacks.onPhrase(new Blob(["wav"])); });
  assert.match(page.says(), /Understood: Hello there\./);
  assert.equal(globalThis.__recorder.released, true);
  await page.view.act(() => picker().pick("usb-1"));
  assert.equal(localStorage.getItem("openprogram.microphone"), "usb-1");
  await page.view.act(() => picker().pick("default"));
  assert.equal(localStorage.getItem("openprogram.microphone"), null);

  globalThis.__micError = new DOMException("raw", "NotFoundError");
  await page.press("Test");
  assert.match(page.says(), /No microphone was found/);
  delete globalThis.__micError;
  await page.press("Test");
  const running = globalThis.__recorder;
  await page.view.unmount();
  assert.equal(running.released, true, "leaving the page closes the microphone");
});

test("a working microphone without an engine says both", async () => {
  const page = await open({ engine: null });
  await page.press("Test");
  await page.view.act(async () => { await globalThis.__recorder.callbacks.onPhrase(new Blob(["wav"])); });
  assert.match(page.says(), /The microphone works\. No speech engine is set up/);
  await page.view.unmount();
});

test("a browser without voices and a service that is not offered are named", async () => {
  let page = await open();
  assert.match(page.says(), /This browser offers no voice/);
  await page.view.unmount();
  invalidateAllSettings();
  page = await open({ provider: "edge-tts" });
  assert.match(page.says(), /does not offer this service/);
  await page.view.unmount();
});

test("a Worker that does not answer is said, and asked again on request", async () => {
  const page = await open({ down: true });
  assert.match(page.says(), /could not be loaded/);
  page.state.down = false;
  await page.press("Try again");
  assert.match(page.says(), /Speech to text/);
  await page.view.unmount();
});

test("privacy policy, approved cloud providers, and audio message controls save through /api/settings", async () => {
  const page = await open({ cloudPolicy: "ask_before_cloud", approvedProviders: ["openai"], autoVoice: true, maxMinutes: 30, audioMode: "auto" });
  const selectByLabel = (label) =>
    [...page.view.container.querySelectorAll("select")].find((node) => node.getAttribute("aria-label") === label);

  await page.press("Revoke all");
  assert.deepEqual(page.calls.at(-1), ["POST", "/api/settings", { key: "voice.cloud_approved_providers", value: [] }]);

  const policy = selectByLabel("Cloud audio privacy policy");
  assert.ok(policy);
  await page.view.act(async () => { policy.pick("local_only"); await settle(); await settle(); });
  assert.deepEqual(page.calls.at(-1), ["POST", "/api/settings", { key: "voice.cloud_policy", value: "local_only" }]);

  const toggle = page.view.container.querySelector('button[role="switch"][aria-label="Auto-transcribe voice messages"]');
  assert.ok(toggle);
  await page.view.act(async () => { toggle.click(); await settle(); await settle(); });
  assert.deepEqual(page.calls.at(-1), ["POST", "/api/settings", { key: "voice.auto_transcribe_voice_messages", value: false }]);

  const mode = selectByLabel("Uploaded audio files");
  assert.ok(mode);
  await page.view.act(async () => { mode.pick("path_only"); await settle(); await settle(); });
  assert.deepEqual(page.calls.at(-1), ["POST", "/api/settings", { key: "voice.audio_attachment_mode", value: "path_only" }]);

  const minutesInput = page.view.container.querySelector('input[aria-label="Max automatic transcription length"]');
  assert.ok(minutesInput);
  // Out-of-range value shows inline validation error; reverting back to saved value clears it.
  await page.view.act(() => props(minutesInput).onChange({ target: { value: "500" } }));
  await page.view.act(() => props(minutesInput).onBlur());
  assert.match(page.says(), /between 1 and 240/);
  await page.view.act(() => props(minutesInput).onChange({ target: { value: "30" } }));
  await page.view.act(() => props(minutesInput).onBlur());
  assert.doesNotMatch(page.says(), /between 1 and 240/);

  await page.view.act(() => props(minutesInput).onChange({ target: { value: "45" } }));
  await page.view.act(async () => { props(minutesInput).onBlur(); await settle(); await settle(); });
  assert.deepEqual(page.calls.at(-1), ["POST", "/api/settings", { key: "voice.max_auto_transcribe_minutes", value: 45 }]);

  await page.view.unmount();
});
