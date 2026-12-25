/**
 * EXEC-02 regression test: touch user-bubble actions stay discoverable in both
 * PhoneMessageMenu (`actionsOf`) and non-phone touch layouts (`message-actions.css`).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { installLoader, STUBS } from "../../../_support/load.mjs";
import { installDom } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/mobile/native-menu": "export const armNativePress = () => {}; export const nativeMenus = () => false;",
    "@/lib/mobile/bridge": "export const haptic = () => {};",
    "framework7-react": "export const Actions = () => null; export const ActionsButton = () => null; export const ActionsGroup = () => null; export const ActionsLabel = () => null;",
  },
});
installDom({ pathname: "/chat" });

const { actionsOf } = await import("../../../../components/phone/phone-message-menu.tsx");
const web = dirname(fileURLToPath(new URL("../../../../package.json", import.meta.url)));

describe("touch user-bubble message actions (EXEC-02)", () => {
  test("actionsOf scans both user .message-actions.user-msg-actions and assistant .message-actions-footer", () => {
    const userMsg = document.createElement("div");
    userMsg.className = "message user";
    userMsg.innerHTML = `
      <div class="message-content">
        <div class="user-md">Hello</div>
        <div class="message-actions user-msg-actions">
          <button type="button" class="message-action-btn" aria-label="Copy" data-symbol="doc.on.doc"><svg></svg></button>
          <button type="button" class="message-action-btn" aria-label="Edit message" data-symbol="square.and.pencil"><svg></svg></button>
          <button type="button" class="message-action-btn" aria-label="Rewind to here" data-symbol="arrow.uturn.backward"><svg></svg></button>
          <button type="button" class="message-nav-btn" aria-label="Previous version" data-symbol="chevron.left"><svg></svg></button>
        </div>
      </div>
    `;
    const foundUser = actionsOf(userMsg);
    assert.deepEqual(
      foundUser.map((a) => a.label),
      ["Copy", "Edit message", "Rewind to here", "Previous version"],
    );

    const assistantMsg = document.createElement("div");
    assistantMsg.className = "message assistant";
    assistantMsg.innerHTML = `
      <div class="message-content">Reply</div>
      <div class="message-actions-footer">
        <div class="message-actions">
          <button type="button" class="message-action-btn" aria-label="Copy"><svg></svg></button>
          <button type="button" class="message-action-btn" aria-label="Regenerate"><svg></svg></button>
        </div>
      </div>
    `;
    const foundAssistant = actionsOf(assistantMsg);
    assert.deepEqual(
      foundAssistant.map((a) => a.label),
      ["Copy", "Regenerate"],
    );
  });

  test("message-actions.css keeps user actions visible on hover:none tablets and hides only under .phone-app", () => {
    const css = readFileSync(join(web, "app/styles/chat/messages/message-actions.css"), "utf8");
    const hoverNoneBlock = css.slice(css.lastIndexOf("@media (hover: none)"));
    assert.match(hoverNoneBlock, /\.message\.user \.message-actions\.user-msg-actions[\s\S]*opacity:\s*1/);
    assert.match(hoverNoneBlock, /\.phone-app \.message-actions\.user-msg-actions[\s\S]*display:\s*none/);
    assert.doesNotMatch(
      hoverNoneBlock,
      /^\s*\.message-actions\.user-msg-actions\s*\{\s*display:\s*none;\s*\}/m,
      "must not blanket-hide .message-actions.user-msg-actions on all touch devices",
    );
  });
});
