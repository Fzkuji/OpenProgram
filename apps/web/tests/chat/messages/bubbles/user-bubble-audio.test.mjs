import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/session-store": 'export const useSessionStore = s => s({ currentSessionId: "S1", messageOrder: {}, rowsByView: {} });',
    "@/lib/i18n": 'export const useTranslation = () => ({ text: (en) => en });',
    "@/lib/prefs/user-profile": 'export const useUserProfile = () => ({ name: "User", avatar: {} });',
    "@/lib/files/files-shared": 'export const absRawFileUrl = (p, sid) => `/raw?path=${encodeURIComponent(p)}&s=${sid ?? ""}`;',
    "@/lib/files/archive": 'export const formatBytes = n => `${Math.round(n / 1024)} KB`;',
    "@/components/files/file-type-icon":
      'import { createElement } from "react"; export const FileTypeIcon = ({ name }) => createElement("span", { "data-file-icon": name });',
    "@/components/ui/tooltip": 'export const HoverTip = ({ children }) => children; export const TipBody = () => null;',
    "@/components/ui/button": 'export const buttonVariants = () => "btn";',
    "@/components/ui/disclosure-motion": 'export const MotionDrawer = ({ open, children }) => open ? children : null;',
    "@/components/solar-icons": 'export const SolarIcon = () => null;',
    "./message-actions": 'export const MessageActions = () => null;',
    "./attachment-preview": 'export const AttachmentPreview = () => null;',
    "./audio-attachment-card":
      'import { createElement } from "react"; export const AudioAttachmentList = ({ items }) => createElement("div", { className: "stub-audio-list" }, items.map(a => createElement("div", { key: a.attachmentId, className: "stub-audio-item", "data-id": a.attachmentId, "data-status": a.transcription?.status ?? "" })));',
    "../../recording/recording-card": 'export const RecordingCard = () => null;',
    "../../rewind/rewind-context-menu": 'export const RewindContextMenu = ({ children }) => children;',
    "../editing/message-editor": 'export const MessageEditor = () => null;',
    "../list/transcript-view-scope": 'export const useRowSessionId = own => own ?? "S1";',
  },
});

installDom();
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { UserBubble } = await import(
  "../../../../components/chat/messages/bubbles/user-bubble.tsx"
);
const { mergeAudioAttachmentList, formatAudioDuration } = await import(
  "../../../../lib/chat/transcript/model/audio-attachments.ts"
);

async function mount(msg) {
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => {
    root.render(createElement(UserBubble, { msg, sessionIdOverride: "S1" }));
    await new Promise((r) => setTimeout(r, 10));
  });
  return {
    host,
    async close() {
      await act(() => root.unmount());
      host.remove();
    },
  };
}

test("voice-only message renders AudioAttachmentList, hides (see attachment), and deduplicates generic audio chip", async () => {
  const audioPath = "/tmp/S1/files/voice_01.m4a";
  const pdfPath = "/tmp/S1/files/spec.pdf";
  const msg = {
    id: "u1",
    role: "user",
    rowKind: "user",
    content:
      `[attachment: voice_01.m4a (m4a, 24 KB) @json "${audioPath}"]\n`
      + `[attachment: spec.pdf (pdf, 100 KB) @json "${pdfPath}"]\n\n(see attachment)`,
    audioAttachments: [
      {
        attachmentId: "att_v1",
        path: audioPath,
        filename: "voice_01.m4a",
        kind: "voice",
        transcription: { status: "completed", text: "Hello from iOS" },
      },
    ],
  };

  const v = await mount(msg);
  try {
    assert.ok(v.host.querySelector(".message-content.is-attachment-only"));
    assert.equal(v.host.querySelector(".user-md"), null, "boilerplate (see attachment) is suppressed");
    const audioItems = v.host.querySelectorAll(".stub-audio-item");
    assert.equal(audioItems.length, 1);
    assert.equal(audioItems[0].getAttribute("data-id"), "att_v1");
    // Generic file cards keep spec.pdf but omit duplicate voice_01.m4a
    const fileCards = [...v.host.querySelectorAll(".user-attach-file-name")].map((el) => el.textContent);
    assert.deepEqual(fileCards, ["spec.pdf"]);
  } finally {
    await v.close();
  }
});

test("mergeAudioAttachmentList upserts by attachmentId and formatAudioDuration formats cleanly", () => {
  const first = {
    attachmentId: "att_1",
    path: "/a.m4a",
    filename: "a.m4a",
    transcription: { status: "transcribing", progress: 0.4 },
  };
  const updated = mergeAudioAttachmentList([first], {
    attachmentId: "att_1",
    transcription: { status: "completed", text: "Done", progress: 1 },
  });
  assert.equal(updated.length, 1);
  assert.equal(updated[0].path, "/a.m4a");
  assert.equal(updated[0].transcription.status, "completed");
  assert.equal(updated[0].transcription.text, "Done");

  const appended = mergeAudioAttachmentList(updated, {
    attachmentId: "att_2",
    path: "/b.m4a",
    transcription: { status: "pending" },
  });
  assert.equal(appended.length, 2);
  assert.equal(formatAudioDuration(8200), "0:08");
  assert.equal(formatAudioDuration(3661000), "1:01:01");
  assert.equal(formatAudioDuration(null), "");
});
