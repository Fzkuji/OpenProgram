import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { ensurePhoneSessionTab } from "../../components/phone/phone-session-tab.ts";

const web = dirname(fileURLToPath(new URL("../../package.json", import.meta.url)));
const read = (rel) => readFileSync(join(web, rel), "utf8");

test("SHELL-01: ensurePhoneSessionTab creates and preloads missing tab on direct /s/<id> load", () => {
  const preloaded = [];
  const opened = [];
  const tabs = [];

  const created = ensurePhoneSessionTab("sess-123", {
    findTab: (id) => tabs.find((t) => t.sessionId === id),
    preloadSession: (id) => preloaded.push(id),
    openSessionTab: (id, title) => {
      opened.push({ id, title });
      tabs.push({ id: `s:${id}`, sessionId: id });
    },
    getTitle: () => "Direct URL Chat",
  });

  assert.equal(created, true);
  assert.deepEqual(preloaded, ["sess-123"]);
  assert.deepEqual(opened, [{ id: "sess-123", title: "Direct URL Chat" }]);

  // Subsequent call is a no-op once the session tab exists.
  const again = ensurePhoneSessionTab("sess-123", {
    findTab: (id) => tabs.find((t) => t.sessionId === id),
    preloadSession: (id) => preloaded.push(id),
    openSessionTab: (id, title) => opened.push({ id, title }),
  });
  assert.equal(again, false);
  assert.equal(preloaded.length, 1);
  assert.equal(opened.length, 1);

  // Null/empty sessionId is ignored.
  assert.equal(
    ensurePhoneSessionTab(null, {
      findTab: () => undefined,
      preloadSession: () => { throw new Error("should not preload"); },
      openSessionTab: () => { throw new Error("should not open"); },
    }),
    false,
  );
});

test("SHELL-01: PhoneConversation uses ensurePhoneSessionTab and DelayedLoading skeleton", () => {
  const src = read("components/phone/phone-conversation.tsx");
  assert.match(src, /ensurePhoneSessionTab/);
  assert.match(src, /<DelayedLoading/);
});

test("SHELL-02: PhoneApp only hides TAB_ROOT back button inside native mobileBridge, and PhoneHome exposes Settings on phone Web", () => {
  const app = read("components/phone/phone-app.tsx");
  assert.match(app, /Boolean\(mobileBridge\(\)\)\s*&&\s*TAB_ROOT\.test/);

  const home = read("components/phone/phone-home.tsx");
  assert.match(home, /!mobileBridge\(\)[\s\S]*?\/settings\/general/);
});

test("SHELL-13 & CHAT-05: PhoneDetails tiles, centered Navbar title, disambiguation, unified labels, and visible bypass shield", () => {
  const home = read("components/phone/phone-home.tsx");
  assert.match(home, /projectTitles\(projects, machines\)/);
  assert.match(home, /t\("nav\.agents"\)/);
  assert.doesNotMatch(home, /text\("Agents",\s*"Agent"\)/);

  const details = read("components/phone/phone-details.tsx");
  assert.match(details, /text\("Activity",\s*"运行记录"\)/);
  assert.doesNotMatch(details, /text\("Activity",\s*"活动"\)/);

  const titleMenu = read("components/layout/phone-title-menu.tsx");
  assert.match(titleMenu, /en:\s*"Activity",\s*zh:\s*"运行记录"/);

  const css = read("app/styles/base/phone-app.css");
  assert.match(css, /\.phone-app \.button\.phone-details-tile\s*\{[^}]*line-height:\s*1\.25/);
  assert.match(css, /\.phone-app \.button\.phone-details-tile\s*\{[^}]*padding:\s*8px 4px/);
  assert.match(css, /\.ios \.phone-app \.navbar-inner:not\(:has\(\.right\)\) \.title\s*\{[^}]*left:\s*50%\s*!important;/s);
  // CHAT-05: Full access warning shield stays visible on touch phones.
  assert.match(
    css,
    /\.phone-composer-settings\s*>\s*:not\(\.phone-composer-mark\):not\(\.phone-composer-danger\):not\(\.phone-composer-permission\[data-mode="bypass"\]\)\s*\{\s*display:\s*none;\s*\}/,
  );
});

test("private chats the phone has open are listed on Projects, where they can be opened and ended", () => {
  const rows = read("components/phone/phone-private-chats.tsx");
  assert.match(rows, /onClick=\{\(\) => openSessionWhenReady\(id\)\}/);
  assert.match(rows, /deleteSessionAndRefocus\(id/);
  assert.match(read("components/phone/phone-home.tsx"), /\{q \? null : <PhonePrivateChats \/>\}/);
});

test("the voice conversation button and the model stand side by side in the phone's field", () => {
  const css = read("app/styles/base/phone-app.css");
  const block = (selector) => css.slice(css.indexOf(`${selector} {`)).split("}")[0];
  const px = (text, name) => Number(text.match(new RegExp(`(?:^|\\s)${name}: (\\d+)px`))[1]);
  const model = block(".phone-app .phone-conversation .phone-composer-settings");
  const talk = block(".phone-app .phone-conversation [data-phone-layout] [data-composer-conversation]");
  assert.ok(px(talk, "right") >= px(model, "right") + px(model, "width"), "they do not lie on each other");
  const row = css.match(/\[data-phone-layout\]\[data-conversation-shown\] \[data-composer-text-row\] \{ padding-right: (\d+)px/);
  // The field ends 48px before the box does.
  assert.ok(Number(row[1]) + 48 >= px(talk, "right") + px(talk, "width"), "the text ends before the button");
});
