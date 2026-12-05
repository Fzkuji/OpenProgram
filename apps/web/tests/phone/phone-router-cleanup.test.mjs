import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom } from "../_support/dom.mjs";

installLoader();
installDom();

const { startPhoneRouter, stopPhoneRouter } = await import("../../components/phone/phone-router.ts");

beforeEach(() => {
  stopPhoneRouter();
  if (!window.history.pushState) window.history.pushState = () => {};
  if (!window.history.replaceState) window.history.replaceState = () => {};
});

test("stopPhoneRouter restores original history methods and removes popstate listener", () => {
  const originalPush = window.history.pushState;
  const originalReplace = window.history.replaceState;
  const removed = [];
  const origRemove = window.removeEventListener.bind(window);
  window.removeEventListener = (type, fn, ...rest) => {
    removed.push(type);
    return origRemove(type, fn, ...rest);
  };

  startPhoneRouter();
  assert.notEqual(window.history.pushState, originalPush);
  assert.notEqual(window.history.replaceState, originalReplace);

  stopPhoneRouter();
  assert.equal(window.history.pushState, originalPush);
  assert.equal(window.history.replaceState, originalReplace);
  assert.ok(removed.includes("popstate"));

  window.removeEventListener = origRemove;
});
