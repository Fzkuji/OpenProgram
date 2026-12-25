// The hint of a private chat names the agents that keep their own copy.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
installLoader({ stubs: {
  "@/lib/i18n": STUBS.i18n,
  "@/components/chat/composer/attach/attach-idb": "export const forgetStoredAttachments = () => {};",
  "@/components/chat/top-bar/menus/harness-menu": "export const useHarness = () => ({});",
  "@/lib/chat/send/session-draft-persistence": "export const updateSessionDraftState = () => {};",
  "@/lib/session-store": "export const useSessionStore = () => false;",
  "@/lib/session-store/conversation-summary": "export const privateChatTitle = () => 'Private chat';",
  "@/lib/tabs/center-tabs-store": "export const useCenterTabs = {};",
  "../../top-bar/bound-chat": "export const useBoundChat = () => ({});",
} });
const { keptCopies } = await import("../../../components/chat/composer/state/use-private-chat.ts");

const agents = [
  { id: "codex", label: "Codex", installed: true, keepsPrivateCopy: false },
  { id: "cursor", label: "Cursor", installed: true, keepsPrivateCopy: true },
  { id: "goose", label: "Goose", installed: true, keepsPrivateCopy: true },
  { id: "pi", label: "Pi", installed: false, keepsPrivateCopy: true },
];
const en = (english) => english;

test("the chosen agent, else each installed one that keeps a copy", () => {
  assert.match(keptCopies("cursor", agents, en), /^Cursor has no way to delete its own copy/);
  assert.equal(keptCopies("codex", agents, en), "");
  assert.match(keptCopies(null, agents, en), /runs in Cursor or Goose leaves/);
  assert.equal(keptCopies(null, undefined, en), "");
});
