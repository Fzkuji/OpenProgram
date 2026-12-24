// The Worker answers a page in the page's language: the cookie that names it, and
// the Chinese sentence a refusal brings beside its English one.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom } from "../_support/dom.mjs";

installLoader({ stubs: { "@/lib/net/auth/owner-auth-bootstrap": "export const waitForOwnerAuthBootstrap = async () => {};" } });
installDom();
const { getLocale, onLocaleChange, pageLocale, setLocale } = await import("../../lib/i18n/index.ts");
const { chineseReason } = await import("../../lib/net/error-text.ts");
const { jsonFetch } = await import("../../lib/net/fetch-client.ts");

test("choosing a language names it to the Worker and to who asked to hear of it", () => {
  const heard = [];
  const stop = onLocaleChange((next) => heard.push(next));
  setLocale("zh");
  assert.match(document.cookie, /(^|; )agentic_locale=zh(;|$)/);
  assert.equal(getLocale(), "zh");
  assert.equal(pageLocale(), "zh");
  setLocale("en");
  assert.match(document.cookie, /(^|; )agentic_locale=en(;|$)/);
  stop();
  setLocale("zh");
  assert.deepEqual(heard, ["zh", "en"]);
});

test("the page names its language on every load, before anything is asked", () => {
  const layout = readFileSync(new URL("../../app/layout.tsx", import.meta.url), "utf8");
  assert.ok(layout.indexOf("document.cookie = 'agentic_locale='") > layout.indexOf("localStorage.getItem('agentic_locale')"));
});

test("a refusal is told in Chinese to a page in Chinese, where it says it in Chinese", async () => {
  const refusal = { error: "There is no such link.", message_zh: "没有这个链接。", code: "not_found" };
  document.documentElement.lang = "zh-CN";
  assert.equal(chineseReason(refusal), "没有这个链接。");
  assert.equal(chineseReason({ detail: { message: "x", error_zh: "原因" } }), "原因");
  assert.equal(chineseReason({ error: "only English", message_zh: "" }), "");
  assert.equal(chineseReason("text"), "");
  globalThis.fetch = async () => ({ ok: false, status: 404, text: async () => JSON.stringify(refusal) });
  await assert.rejects(jsonFetch("/api/shares/x"), (error) => error.message === "没有这个链接。" && error.code === "not_found");
  document.documentElement.lang = "en";
  await assert.rejects(jsonFetch("/api/shares/x"), (error) => error.message === "There is no such link.");
});
