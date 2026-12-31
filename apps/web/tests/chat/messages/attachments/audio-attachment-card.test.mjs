import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom } from "../../../_support/dom.mjs";

const patches = [];
const fetchCalls = [];
let mockFetchImpl = async () => ({});

installLoader({
  stubs: {
    "lucide-react":
      'import { createElement } from "react"; const I = name => props => createElement("span", { "data-icon": name, ...props }); export const ChevronDown = I("chevron"); export const FileAudio = I("file-audio"); export const Mic = I("mic"); export const RotateCcw = I("retry"); export const ShieldAlert = I("shield");',
    "@/components/ui/badge":
      'import { createElement } from "react"; export const Badge = ({ children }) => createElement("span", { className: "stub-badge" }, children);',
    "@/components/ui/button":
      'import { createElement } from "react"; export const Button = ({ asChild, children, ...props }) => asChild ? children : createElement("button", props, children);',
    "@/components/ui/spinner":
      'import { createElement } from "react"; export const Spinner = () => createElement("span", { className: "stub-spinner" });',
    "@/components/ui/disclosure-motion":
      'import { createElement } from "react"; export const MotionDrawer = ({ open, children }) => open ? createElement("div", { className: "stub-drawer" }, children) : null; export const MorphLabel = ({ text }) => createElement("span", { className: "stub-morph-label" }, text);',
    "@/lib/files/archive": 'export const formatBytes = n => `${Math.round(n / 1024)} KB`;',
    "@/lib/files/files-shared": 'export const absRawFileUrl = (p, sid) => `/raw?path=${encodeURIComponent(p)}&s=${sid ?? ""}`;',
    "@/lib/i18n": 'export const useTranslation = () => ({ text: (en) => en });',
    "@/lib/net/fetch-client":
      'export class HttpError extends Error { constructor(message, status, code, body) { super(message); this.status = status; this.code = code; this.body = body; } } export const jsonFetch = (...args) => globalThis.__audioJsonFetch(...args);',
    "@/lib/session-store":
      'export const useSessionStore = { getState: () => ({ rowsByView: globalThis.__audioRows ?? {}, applyLocalChange: (sid, change) => globalThis.__audioPatches.push({ sid, change }) }) }; export const selectRow = (sid, id) => state => state.rowsByView[sid]?.[id];',
  },
});

globalThis.__audioPatches = patches;
globalThis.__audioJsonFetch = async (url, init) => {
  fetchCalls.push({ url, body: init?.body ? JSON.parse(init.body) : undefined });
  return mockFetchImpl(url, init);
};

installDom();
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { AudioAttachmentCard } = await import(
  "../../../../components/chat/messages/attachments/audio-attachment-card.tsx"
);
const { HttpError } = await import("@/lib/net/fetch-client");

async function mount(attachment) {
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  await act(() =>
    root.render(createElement(AudioAttachmentCard, { attachment, sessionId: "S1", msgId: "M1" })),
  );
  return {
    host,
    async close() {
      await act(() => root.unmount());
      host.remove();
    },
  };
}

function baseAttachment(overrides = {}) {
  return {
    attachmentId: "att_1",
    path: "/tmp/S1/files/voice.m4a",
    filename: "voice.m4a",
    sizeBytes: 24576,
    durationMs: 8200,
    kind: "voice",
    transcription: {
      status: "completed",
      text: "Check the failing test",
      language: "en",
      engine: "local",
    },
    ...overrides,
  };
}

test("renders native audio player, default-expanded voice transcript, drawer toggle, and re-transcribe", async () => {
  patches.length = 0;
  fetchCalls.length = 0;
  globalThis.__audioRows = { S1: { M1: { id: "M1", audioAttachments: [baseAttachment()] } } };
  mockFetchImpl = async () => ({
    public_attachment: baseAttachment({
      transcription: { status: "completed", text: "Updated transcript", language: "en", engine: "local" },
    }),
  });

  const v = await mount(baseAttachment());
  try {
    const audio = v.host.querySelector("audio.user-audio-player");
    assert.ok(audio);
    assert.equal(audio.getAttribute("src"), "/raw?path=%2Ftmp%2FS1%2Ffiles%2Fvoice.m4a&s=S1");
    assert.ok(v.host.textContent.includes("0:08"));
    assert.equal(v.host.querySelector(".user-audio-transcript-text")?.textContent, "Check the failing test");

    const buttons = [...v.host.querySelectorAll("button")];
    const toggleBtn = buttons.find((b) => b.textContent.includes("Hide transcript"));
    assert.ok(toggleBtn);
    await act(() => toggleBtn.click());
    assert.equal(v.host.querySelector(".user-audio-transcript-text"), null);
    assert.ok(toggleBtn.textContent.includes("Show transcript"));

    const retryBtn = buttons.find((b) => b.textContent.includes("Re-transcribe"));
    assert.ok(retryBtn);
    await act(async () => {
      retryBtn.click();
      await Promise.resolve();
    });
    assert.equal(fetchCalls.length, 1);
    assert.equal(fetchCalls[0].url, "/api/sessions/S1/audio/att_1/transcribe");
    assert.deepEqual(fetchCalls[0].body, { force: true, allow_cloud_once: false });
    assert.equal(patches.length, 1);
    assert.equal(patches[0].change.fields.audioAttachments[0].transcription.text, "Updated transcript");
  } finally {
    await v.close();
  }
});

test("renders live transcribing spinner with chunk and percentage progress", async () => {
  const att = baseAttachment({
    transcription: { status: "transcribing", progress: 0.5, chunkIndex: 2, chunkTotal: 4 },
  });
  const v = await mount(att);
  try {
    assert.ok(v.host.querySelector(".stub-spinner"));
    assert.ok(v.host.textContent.includes("Transcribing…"));
    assert.ok(v.host.textContent.includes("2/4 · 50%"));
  } finally {
    await v.close();
  }
});

test("blocked_by_privacy offers Allow once, Always allow provider, and handles 422 public_attachment", async () => {
  patches.length = 0;
  fetchCalls.length = 0;
  const blocked = baseAttachment({
    transcription: {
      status: "blocked_by_privacy",
      errorCode: "cloud_consent_required",
      errorMessage: "Sending audio to OpenAI requires confirmation.",
      service: "OpenAI",
    },
  });
  globalThis.__audioRows = { S1: { M1: { id: "M1", audioAttachments: [blocked] } } };
  mockFetchImpl = async (url) => {
    if (url === "/api/voice/cloud-consent") return { ok: true };
    throw new HttpError(
      "still blocked",
      422,
      "cloud_blocked",
      JSON.stringify({
        public_attachment: baseAttachment({
          transcription: { status: "failed", errorCode: "cloud_blocked", errorMessage: "Blocked now" },
        }),
      }),
    );
  };

  const v = await mount(blocked);
  try {
    const buttons = [...v.host.querySelectorAll("button")];
    const allowOnce = buttons.find((b) => b.textContent.includes("Allow once"));
    const allowAlways = buttons.find((b) => b.textContent.includes("Always allow OpenAI"));
    assert.ok(allowOnce);
    assert.ok(allowAlways);
    assert.ok(v.host.querySelector('a[href="/settings/voice"]'));

    await act(async () => {
      allowOnce.click();
      await Promise.resolve();
    });
    assert.deepEqual(fetchCalls[0], {
      url: "/api/sessions/S1/audio/att_1/transcribe",
      body: { force: true, allow_cloud_once: true },
    });
    // HTTP 422 carrying public_attachment updates store cleanly without raw error alert
    assert.equal(patches.length, 1);
    assert.equal(patches[0].change.fields.audioAttachments[0].transcription.errorMessage, "Blocked now");
    assert.equal(v.host.querySelector(".user-audio-error"), null);

    const allowAlwaysFresh = [...v.host.querySelectorAll("button")].find((b) =>
      b.textContent.includes("Always allow OpenAI"),
    );
    assert.ok(allowAlwaysFresh);
    await act(async () => {
      allowAlwaysFresh.click();
      await Promise.resolve();
      await Promise.resolve();
    });
    assert.deepEqual(fetchCalls[1], {
      url: "/api/voice/cloud-consent",
      body: { provider: "openai" },
    });
    assert.deepEqual(fetchCalls[2], {
      url: "/api/sessions/S1/audio/att_1/transcribe",
      body: { force: true, allow_cloud_once: false },
    });
  } finally {
    await v.close();
  }
});

test("failed, silent, and skipped states render actionable buttons", async () => {
  for (const [status, expectedLabel] of [
    ["failed", "Retry"],
    ["silent", "Retry"],
    ["skipped", "Transcribe"],
  ]) {
    const v = await mount(baseAttachment({ transcription: { status, errorMessage: "reason" } }));
    try {
      const btn = [...v.host.querySelectorAll("button")].find((b) => b.textContent.includes(expectedLabel));
      assert.ok(btn, `expected ${expectedLabel} button for status=${status}`);
    } finally {
      await v.close();
    }
  }
});

test("inFlightRef prevents duplicate concurrent transcribe POSTs and live completion auto-expands voice transcript", async () => {
  patches.length = 0;
  fetchCalls.length = 0;
  let resolveFetch;
  mockFetchImpl = () => new Promise((r) => { resolveFetch = r; });

  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  try {
    // 1. Mount as failed, click Retry twice synchronously before React re-renders.
    await act(() =>
      root.render(createElement(AudioAttachmentCard, {
        attachment: baseAttachment({ transcription: { status: "failed", errorMessage: "boom" } }),
        sessionId: "S1",
        msgId: "M1",
      })),
    );
    const retryBtn = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("Retry"));
    assert.ok(retryBtn);
    await act(() => {
      retryBtn.click();
      retryBtn.click();
    });
    assert.equal(fetchCalls.length, 1, "inFlightRef must block overlapping synchronous POSTs");
    await act(async () => {
      resolveFetch({});
      await Promise.resolve();
    });

    // 2. Live transition from transcribing -> completed auto-expands voice transcript drawer.
    await act(() =>
      root.render(createElement(AudioAttachmentCard, {
        attachment: baseAttachment({ transcription: { status: "transcribing", progress: 0.5 } }),
        sessionId: "S1",
        msgId: "M1",
      })),
    );
    assert.equal(host.querySelector(".user-audio-transcript-text"), null);
    await act(() =>
      root.render(createElement(AudioAttachmentCard, {
        attachment: baseAttachment({ transcription: { status: "completed", text: "Arrived live!" } }),
        sessionId: "S1",
        msgId: "M1",
      })),
    );
    assert.equal(host.querySelector(".user-audio-transcript-text")?.textContent, "Arrived live!");
  } finally {
    await act(() => root.unmount());
    host.remove();
  }
});
