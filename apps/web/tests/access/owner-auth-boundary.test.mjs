import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { createElement as h } from "react";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
  },
});

installDom();
const { OwnerAuthBoundary } = await import("../../lib/net/auth/owner-auth-boundary.tsx");
const OWNER_AUTH_FAILURE = "Owner authentication failed. Open a new authenticated URL and try again.";
const { PAIRING_FAILURE } = await import("../../lib/net/auth/owner-auth-bootstrap.ts");

const views = [];
afterEach(async () => {
  while (views.length) {
    await views.pop().unmount();
  }
});

test("Desktop auth failure shows retryable recovery UI without browser-link instructions and auto-recovers", async () => {
  let retries = 0;
  let succeed = false;

  const view = await render(
    h(OwnerAuthBoundary, {
      waitForBootstrap: () => Promise.reject(new Error(OWNER_AUTH_FAILURE)),
      retryBootstrap: async () => {
        retries += 1;
        if (!succeed) throw new Error(OWNER_AUTH_FAILURE);
      },
      isDesktop: () => true,
      autoRetryMs: 25,
    }, h("div", { "data-app-ready": "" }, "Ready")),
  );
  views.push(view);

  await view.act(async () => {
    await Promise.resolve();
  });

  const alert = view.container.querySelector('[role="alert"]');
  assert.ok(alert, "renders an accessible alert region");
  assert.equal(alert.textContent.includes("Open a new authenticated URL"), false);
  assert.match(alert.textContent, /Connecting to OpenProgram/);

  const retryButton = view.container.querySelector("button");
  assert.ok(retryButton, "renders a Retry button");

  await view.act(async () => {
    retryButton.click();
    await new Promise((resolve) => setTimeout(resolve, 10));
  });
  assert.ok(retries >= 1);
  assert.equal(view.container.querySelector('[data-app-ready]'), null);

  succeed = true;
  await view.act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 60));
  });
  assert.ok(view.container.querySelector('[data-app-ready]'), "children mount after automatic recovery");
  assert.equal(view.container.querySelector('[role="alert"]'), null);
});

test("Non-desktop browser auth and pairing failures show their styled messages without Desktop retry", async () => {
  const browserView = await render(
    h(OwnerAuthBoundary, {
      waitForBootstrap: () => Promise.reject(new Error(OWNER_AUTH_FAILURE)),
      retryBootstrap: async () => {},
      isDesktop: () => false,
    }, h("div", null, "App")),
  );
  views.push(browserView);
  await browserView.act(async () => {
    await Promise.resolve();
  });
  assert.equal(browserView.container.querySelector('[role="alert"]')?.textContent.includes(OWNER_AUTH_FAILURE), true);
  assert.equal(browserView.container.querySelector("button"), null);

  const pairView = await render(
    h(OwnerAuthBoundary, {
      waitForBootstrap: () => Promise.reject(new Error(PAIRING_FAILURE)),
      retryBootstrap: async () => {},
      isDesktop: () => true,
    }, h("div", null, "App")),
  );
  views.push(pairView);
  await pairView.act(async () => {
    await Promise.resolve();
  });
  assert.equal(pairView.container.querySelector('[role="alert"]')?.textContent.includes(PAIRING_FAILURE), true);
  assert.equal(pairView.container.querySelector("button"), null);
});
