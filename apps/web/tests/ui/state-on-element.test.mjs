// What a stylesheet needs to know about a state deep inside an element, the
// component that has the state says on the element: a :has() looking for it
// would be asked again on every streamed word (scripts/postcss-has-ancestor.cjs).
import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement as h } from "react";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader();
installDom();
globalThis.HTMLFormElement ??= class {}; // Radix asks whether its slider sits in a form

const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { Field, FieldContent, FieldTitle } = await import("../../components/ui/field.tsx");
const { ThinkingEffortPill } = await import("../../components/chat/composer/controls/effort/thinking-effort-pill.tsx");
const { WelcomeScreen } = await import("../../components/chat/welcome/welcome-screen.tsx");
const { useSessionStore } = await import("../../lib/session-store/index.ts");

test("a field says whether it holds a content column", async () => {
  const view = await render(h("div", null,
    h(Field, { id: "with" }, h("input", { role: "radio" }), h(FieldContent, null, h(FieldTitle, null, "t"))),
    h(Field, { id: "without" }, h("div", null, h(FieldContent)))));
  const has = (id) => view.container.querySelector(`#${id}`).hasAttribute("data-with-content");
  assert.equal(has("with"), true);
  assert.equal(has("without"), false, "a direct child only, as the kit's rule reads");
  await view.unmount();
});

test("the conversation carries the open effort card, and only while it is open", async () => {
  const draw = (expanded) => h("div", { id: "chatView" }, h(ThinkingEffortPill, {
    expanded, onToggle: () => {}, value: "low", onChange: () => {},
    options: [{ value: "low", label: "Low" }, { value: "high", label: "High" }] }));
  const view = await render(draw(false));
  const open = () => view.container.querySelector("#chatView").hasAttribute("data-effort-open");
  assert.equal(open(), false);
  await view.rerender(draw(true));
  assert.equal(open(), true);
  await view.rerender(draw(false));
  assert.equal(open(), false);
  await view.unmount();
});

test("the chat area is locked while the welcome panel is drawn", async () => {
  useSessionStore.setState({ welcomeVisible: true, activeChatKey: "local_1", currentSessionId: null, conversations: {} });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } } });
  const view = await render(h("div", { className: "chat-area" }, h("div", { id: "welcome-mount" },
    h(QueryClientProvider, { client }, h(WelcomeScreen)))));
  const area = view.container.querySelector(".chat-area");
  assert.ok(view.container.querySelector("#welcome-mount").firstElementChild);
  assert.equal(area.hasAttribute("data-welcome"), true);
  await view.act(async () => useSessionStore.setState({ welcomeVisible: false }));
  await view.act(async () => new Promise((resolve) => setTimeout(resolve, 700)));
  assert.equal(view.container.querySelector("#welcome-mount").firstElementChild, null);
  assert.equal(area.hasAttribute("data-welcome"), false);
  await view.unmount();
});
