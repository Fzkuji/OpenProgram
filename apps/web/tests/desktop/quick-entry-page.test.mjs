/**
 * The Quick Entry box while an earlier prompt still waits for the App's page:
 * main answers the submission only once that page listens, and the user can
 * open the box again and type before then.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/net/fetch-client": "export const jsonFetch = async () => ({ projects: [], recent_sessions: [] });",
    "@/components/chat/composer/icons": "export const SendIcon = () => null;",
    "@/components/solar-icons": "export const SolarIcon = () => null;",
    "@/components/ui/disclosure-motion": "export const MotionDrawer = () => null;",
  },
});
installDom({ pathname: "/menu-overlay/quick-entry" });
const { createElement } = await import("react");
const { default: QuickEntryPage } = await import("../../app/menu-overlay/quick-entry/page.tsx");

/** The page with a main process that answers each submission when told to. */
async function openBox(context = null) {
  const submissions = [];
  let show;
  window.openprogramDesktop = {
    quickEntry: {
      getContext: async () => context,
      onShow: (listener) => { show = listener; return () => {}; },
      submit: (payload) => new Promise((resolve) => { submissions.push({ text: payload.text, payload, answer: resolve }); }),
      resize() {}, close() {},
    },
  };
  const view = await render(createElement(QuickEntryPage));
  const box = () => view.container.querySelector("textarea");
  const props = (node) => node[Object.keys(node).find((key) => key.startsWith("__reactProps"))];
  return {
    submissions,
    click: (label) => view.act(() => props(view.container.querySelector(`button[aria-label="${label}"]`)).onClick()),
    text: () => props(box()).value,
    type: (value) => view.act(() => props(box()).onChange({ target: { value } })),
    send: () => view.act(() => props(box()).onKeyDown({ key: "Enter", nativeEvent: {}, preventDefault() {} })),
    openAgain: () => view.act(() => show(null)),
    answer: (index, ok) => view.act(() => submissions[index].answer(ok)),
    async close() { await view.unmount(); delete window.openprogramDesktop; },
  };
}

test("a sent prompt leaves the box, and one no window took stays", async () => {
  const box = await openBox();
  await box.type("first");
  await box.send();
  await box.answer(0, false);
  assert.equal(box.text(), "first");
  await box.send();
  await box.answer(1, true);
  assert.equal(box.text(), "");
  assert.deepEqual(box.submissions.map((submission) => submission.text), ["first", "first"]);
  await box.close();
});

test("a late answer leaves the text typed since", async () => {
  const box = await openBox();
  await box.type("first");
  await box.send();
  await box.openAgain();
  assert.equal(box.text(), "");
  await box.type("second");
  await box.answer(0, true);
  assert.equal(box.text(), "second");
  await box.close();
});

test("a prompt refused after the box was opened again comes back", async () => {
  const empty = await openBox();
  await empty.type("first");
  await empty.send();
  await empty.openAgain();
  await empty.answer(0, false);
  assert.equal(empty.text(), "first");
  await empty.close();

  const typed = await openBox();
  await typed.type("first");
  await typed.send();
  await typed.openAgain();
  await typed.type("second");
  await typed.answer(0, false);
  assert.equal(typed.text(), "first\n\nsecond");
  await typed.close();
});

test("an earlier answer does not end a later submission", async () => {
  const box = await openBox();
  await box.type("first");
  await box.send();
  await box.openAgain();
  await box.type("second");
  await box.send();
  await box.answer(0, true);
  assert.equal(box.text(), "second");
  await box.send();
  assert.equal(box.submissions.length, 2, "the second is still on its way");
  await box.answer(1, true);
  assert.equal(box.text(), "");
  await box.close();
});

test("the front window goes along with its selected text, and with its picture when asked for", async () => {
  const context = { appName: "Notepad", windowTitle: "notes.txt", windowId: 42, selection: "marked" };
  const box = await openBox(context);
  await box.type("explain");
  await box.click("Send a picture of this window");
  await box.send();
  assert.deepEqual(box.submissions[0].payload.appContext, context);
  assert.equal(box.submissions[0].payload.includePicture, true);
  await box.answer(0, false);
  await box.click("Leave out the selected text");
  await box.click("Send a picture of this window");
  await box.send();
  assert.equal(box.submissions[1].payload.appContext.selection, undefined);
  assert.equal(box.submissions[1].payload.includePicture, false);
  await box.close();
});
