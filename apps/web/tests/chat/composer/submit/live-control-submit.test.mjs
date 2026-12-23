/** The composer's text as a Live Control instruction, over the real store and paste store. */
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({ stubs: {
  "@/lib/format-utils/toast": "export const showToast = (message) => { (globalThis.__toasts ??= []).push(message); };",
} });
installDom({ pathname: "/chat" });
globalThis.WebSocket = { OPEN: 1 };

const { createElement } = await import("react");
const { useSessionStore } = await import("../../../../lib/session-store/index.ts");
const { useLiveControlSubmit } = await import("../../../../components/chat/composer/submit/use-live-control-submit.ts");
const { pasteStore, placeholderToken } = await import("../../../../components/chat/composer/paste/paste-store.ts");

const draft = () => useSessionStore.getState().composerDrafts.S ?? "";
const type = (text) => useSessionStore.getState().setComposerInputFor("S", text);

async function mount(hasAttachments = false) {
  const live = { heard: [] };
  function Live() {
    live.submit = useLiveControlSubmit({ owner: "S", input: useSessionStore((s) => s.composerDrafts.S ?? ""), hasAttachments,
      sendUtterance: (text) => { live.heard.push(text); return new Promise((resolve) => { live.answer = resolve; }); } });
    return null;
  }
  return Object.assign(live, await render(createElement(Live)));
}

test("the pasted text goes in full, and the draft stays until the session has it", async () => {
  const live = await mount();
  const token = placeholderToken(pasteStore.add("line\n".repeat(200)));
  await live.act(() => type(`run ${token}`));
  await live.act(async () => {
    const first = live.submit();
    await live.submit();
    assert.equal(live.heard.length, 1, "a second Enter does not send it twice");
    assert.equal(draft(), `run ${token}`);
    live.answer(false);
    await first;
  });
  assert.equal(live.heard[0], `run ${"line\n".repeat(200)}`);
  assert.equal(draft(), `run ${token}`, "a failed instruction stays in the composer");
  await live.act(async () => { const again = live.submit(); live.answer(true); await again; });
  assert.equal(draft(), "");
  await live.unmount();
});

test("text typed while the instruction is sent stays, and attachments are named as kept", async () => {
  const live = await mount(true);
  await live.act(() => type("typed first"));
  await live.act(async () => {
    const pending = live.submit();
    type("typed since");
    live.answer(true);
    await pending;
  });
  assert.equal(draft(), "typed since");
  assert.match(globalThis.__toasts[0], /attachments stay in the composer/);
  await live.unmount();
});
