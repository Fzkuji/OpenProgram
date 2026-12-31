import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import {
  formatCardCwd,
  isLiveCapableNode,
  isSafeHttpUrl,
  isSessionNode,
  isTerminalNode,
  LINK_CARD_PREVIEW_SIZE,
  linkHostname,
  liveCardKindLabel,
  makeSessionNode,
  makeTerminalNode,
  SESSION_CARD_DEFAULT_SIZE,
  sessionCardTitle,
  TERMINAL_CARD_DEFAULT_SIZE,
  workbenchTerminalId,
  workbenchTerminalPrefix,
} from "../../lib/workbench/live-cards.ts";

const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
const en = (english) => english;
const zh = (_english, chinese) => chinese;

test("isSafeHttpUrl allows only http and https URLs with a host", () => {
  assert.equal(isSafeHttpUrl("https://example.com"), true);
  assert.equal(isSafeHttpUrl("http://localhost:3000/app"), true);
  assert.equal(isSafeHttpUrl("  https://127.0.0.1:8080/x?y=1  "), true);
  assert.equal(isSafeHttpUrl("javascript:alert(1)"), false);
  assert.equal(isSafeHttpUrl("data:text/html,<script>alert(1)</script>"), false);
  assert.equal(isSafeHttpUrl("file:///etc/passwd"), false);
  assert.equal(isSafeHttpUrl("vbscript:msgbox(1)"), false);
  assert.equal(isSafeHttpUrl("about:blank"), false);
  assert.equal(isSafeHttpUrl("/relative/path"), false);
  assert.equal(isSafeHttpUrl(""), false);
  assert.equal(isSafeHttpUrl("not a url"), false);
  assert.equal(isSafeHttpUrl(null), false);
  assert.equal(isSafeHttpUrl(42), false);
});

test("linkHostname extracts host cleanly and falls back on malformed input", () => {
  assert.equal(linkHostname("https://example.com:8443/docs"), "example.com:8443");
  assert.equal(linkHostname("http://localhost:18100/chat"), "localhost:18100");
  assert.equal(linkHostname("not-a-url"), "not-a-url");
});

test("session and terminal type guards, labels, and default sizes", () => {
  const textNode = { id: "t1", type: "text", text: "note", x: 0, y: 0, width: 200, height: 120 };
  const fileNode = { id: "f1", type: "file", file: "a.md", x: 0, y: 0, width: 400, height: 400 };
  const linkNode = { id: "l1", type: "link", url: "https://example.com", x: 0, y: 0, width: 360, height: 180 };
  const groupNode = { id: "g1", type: "group", label: "Group", x: 0, y: 0, width: 600, height: 400 };
  const sessionNode = { id: "s1", type: "session", sessionId: "local_1", title: "Plan", x: 0, y: 0, width: 460, height: 560 };
  const badSessionNode = { id: "s2", type: "session", x: 0, y: 0, width: 460, height: 560 };
  const terminalNode = { id: "m1", type: "terminal", cwd: "/repo", label: "Shell", x: 0, y: 0, width: 560, height: 360 };

  assert.equal(isSessionNode(sessionNode), true);
  assert.equal(isSessionNode(badSessionNode), false);
  assert.equal(isSessionNode(terminalNode), false);
  assert.equal(isTerminalNode(terminalNode), true);
  assert.equal(isTerminalNode(sessionNode), false);

  assert.equal(isLiveCapableNode(fileNode), true);
  assert.equal(isLiveCapableNode(linkNode), true);
  assert.equal(isLiveCapableNode(sessionNode), true);
  assert.equal(isLiveCapableNode(terminalNode), true);
  assert.equal(isLiveCapableNode(textNode), false);
  assert.equal(isLiveCapableNode(groupNode), false);

  assert.equal(liveCardKindLabel(sessionNode, en), "SESSION");
  assert.equal(liveCardKindLabel(sessionNode, zh), "对话");
  assert.equal(liveCardKindLabel(terminalNode, en), "TERMINAL");
  assert.equal(liveCardKindLabel(terminalNode, zh), "终端");
  assert.equal(liveCardKindLabel(fileNode, en), null);

  assert.deepEqual(SESSION_CARD_DEFAULT_SIZE, { width: 460, height: 560 });
  assert.deepEqual(TERMINAL_CARD_DEFAULT_SIZE, { width: 560, height: 360 });
  assert.deepEqual(LINK_CARD_PREVIEW_SIZE, { width: 560, height: 420 });
});

test("node builders and formatting helpers produce clean defaults", () => {
  assert.deepEqual(makeSessionNode("local_abc", "  Review  "), {
    type: "session",
    sessionId: "local_abc",
    title: "Review",
    width: 460,
    height: 560,
  });
  assert.deepEqual(makeSessionNode("local_xyz"), {
    type: "session",
    sessionId: "local_xyz",
    width: 460,
    height: 560,
  });
  assert.deepEqual(makeTerminalNode({ cwd: " /work ", label: " Build " }), {
    type: "terminal",
    cwd: "/work",
    label: "Build",
    width: 560,
    height: 360,
  });
  // The desktop app starts a shell only under `terminal:<window>:shell:<name>`
  // with this alphabet (ownTerminal and TAB_NAME in terminal-resource-ipc.js).
  const board = workbenchTerminalPrefix("w7", "p1", "Boards/Plan 一.canvas");
  assert.match(workbenchTerminalId(board, "Node_42"), /^terminal:w7:shell:[a-z0-9-]{1,64}$/);
  assert.equal(workbenchTerminalId(board, "a"), workbenchTerminalId(board, "a"));
  assert.notEqual(workbenchTerminalId(board, "a"), workbenchTerminalId(board, "b"));
  assert.notEqual(board, workbenchTerminalPrefix("w7", "p1", "Boards/Other.canvas"));
  assert.equal(formatCardCwd("/custom", "/project"), "/custom");
  assert.equal(formatCardCwd("", "/project"), "/project");
  assert.equal(formatCardCwd(undefined, null), "~");
  assert.equal(sessionCardTitle("Live Title", "Saved Title", "Fallback"), "Live Title");
  assert.equal(sessionCardTitle("", "Saved Title", "Fallback"), "Saved Title");
  assert.equal(sessionCardTitle(undefined, undefined, "Fallback"), "Fallback");
});

test("live card components preserve security, isolation, and reuse contracts", () => {
  const webCard = read("components/workbench/live-web-card.tsx");
  assert.match(webCard, /isSafeHttpUrl\(node\.url\)/);
  assert.match(webCard, /sandbox="allow-scripts allow-same-origin allow-forms allow-popups"/);
  assert.match(webCard, /referrerPolicy="no-referrer"/);
  assert.doesNotMatch(webCard, /dangerouslySetInnerHTML/);

  const sessionCard = read("components/workbench/live-session-card.tsx");
  assert.match(sessionCard, /SessionScopeProvider/);
  assert.match(sessionCard, /TranscriptRows/);
  assert.match(sessionCard, /Composer/);
  assert.match(sessionCard, /wb-session:\$\{node\.id\}:\$\{sessionId\}/);
  assert.match(sessionCard, /headerPickerOpen/);
  assert.match(sessionCard, /emptyPickerOpen/);
  assert.match(sessionCard, /!sessionMissing/);
  assert.doesNotMatch(sessionCard, /setActive\(/, "embedded session card must never hijack center tab activeId");

  const terminalCard = read("components/workbench/live-terminal-card.tsx");
  assert.match(terminalCard, /loadXterm/);
  assert.match(terminalCard, /TerminalResourceView/);
  assert.match(terminalCard, /if \(\(live \|\| running\) && !activated\) setActivated\(true\)/);
  assert.match(terminalCard, /if \(!api \|\| !activated \|\| !cwdReady \|\| !host\) return;/);

  const preview = read("components/workbench/workbench-preview.tsx");
  assert.match(preview, /<LiveWebCard/);
  assert.match(preview, /<LiveSessionCard/);
  assert.match(preview, /<LiveTerminalCard/);
  assert.match(preview, /<SessionCardPicker/);
  assert.match(preview, /<TerminalCardButton/);
  assert.match(preview, /supportsLive=\{isLiveCapableNode\}/);
  assert.match(preview, /nodeKindLabel=\{\(node\) => liveCardKindLabel\(node, text\) \?\? undefined\}/);
});
