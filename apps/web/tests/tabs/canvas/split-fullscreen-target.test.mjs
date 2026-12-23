/**
 * EXEC-01 regression test: split PeerSessionPane fullscreen must target and
 * reveal the active split pane rather than hiding every non-.center-pane-chat
 * pane inside `.center-body`.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { installLoader } from "../../_support/load.mjs";

installLoader({});

const { resolveFullscreenTarget } = await import("../../../lib/tabs/canvas/canvas-fullscreen.ts");
const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));

describe("split fullscreen target resolution (EXEC-01)", () => {
  test("single session targets the singleton chat host", () => {
    const panes = [{ kind: "session", tabId: "tab-1" }];
    assert.deepEqual(resolveFullscreenTarget(panes, "tab-1", false), { host: "chat" });
    assert.deepEqual(resolveFullscreenTarget(panes, "tab-1", true), { host: "chat" });
  });

  test("split PeerSessionPane in transcript view targets the active peer pane", () => {
    const panes = [
      { kind: "peer", tabId: "tab-a" },
      { kind: "peer", tabId: "tab-b" },
    ];
    assert.deepEqual(resolveFullscreenTarget(panes, "tab-b", false), {
      host: "peer",
      tabId: "tab-b",
    });
    assert.deepEqual(resolveFullscreenTarget(panes, "tab-a", false), {
      host: "peer",
      tabId: "tab-a",
    });
  });

  test("split PeerSessionPane switched to DAG view targets the singleton chat host", () => {
    const panes = [
      { kind: "peer", tabId: "tab-a" },
      { kind: "peer", tabId: "tab-b" },
    ];
    assert.deepEqual(resolveFullscreenTarget(panes, "tab-b", true), { host: "chat" });
  });

  test("non-session panes have no fullscreen target", () => {
    const panes = [{ kind: "tab", tabId: "web-1" }];
    assert.equal(resolveFullscreenTarget(panes, "web-1", false), null);
  });

  test("center-pane.css reveals [data-fullscreen-target='true'] instead of hardcoding .center-pane-chat", () => {
    const css = readFileSync(join(web, "app/styles/chat/pane/center-pane.css"), "utf8");
    assert.match(css, /html\[data-canvas-fullscreen\] \.center-body > :not\(\[data-fullscreen-target="true"\]\):not\(\[data-pip="true"\]\)/);
    assert.match(css, /html\[data-canvas-fullscreen\] \.center-body > \[data-fullscreen-target="true"\]/);
    assert.match(css, /display:\s*flex\s*!important/);
  });
});
