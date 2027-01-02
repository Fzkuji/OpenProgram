// Contracts for Antigravity dynamic chat-width layout:
// - Container-query fluid gutter on .center-pane-chat and .peer-session-pane
// - Containment audit ensuring viewport-fixed overlays portal to document.body
// - Narrow (<640px) message-rail hiding & horizontal 24px view-controls micro-pill
// - Fluid user bubble width clamp(75%, calc(47% + 175px), 88%)
// - Pure-CSS @container composer compacting & flush alignment with [data-measuring] guard
// - Pure-CSS wide markdown table bleed with nested reset & zero horizontal overflow
// - PostCSS :has() guard acceptance across all modified chat/composer stylesheets
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import postcss from "postcss";

const require = createRequire(import.meta.url);
const hasAncestorPlugin = require("../../scripts/postcss-has-ancestor.cjs");

const webRoot = new URL("../../", import.meta.url);
const readWeb = (rel) => readFileSync(new URL(rel, webRoot), "utf8");
const stripComments = (css) => css.replace(/\/\*[\s\S]*?\*\//g, "");

const centerPaneCss = stripComments(readWeb("app/styles/chat/pane/center-pane.css"));
const transcriptCss = stripComments(readWeb("app/styles/chat/pane/transcript.css"));
const peerPaneCss = stripComments(readWeb("app/styles/chat/pane/peer-session-pane.css"));
const railCss = stripComments(readWeb("app/styles/chat/messages/message-rail.css"));
const bubblesCss = stripComments(readWeb("app/styles/chat/messages/bubbles.css"));
const phoneCss = stripComments(readWeb("app/styles/base/phone.css"));
const phoneAppCss = stripComments(readWeb("app/styles/base/phone-app.css"));
const composerCss = stripComments(readWeb("components/chat/composer/composer.module.css"));
const envRowCss = stripComments(readWeb("components/chat/composer/environment-row/environment-row.module.css"));
const envRowTsx = readWeb("components/chat/composer/environment-row/environment-row.tsx");

function fluidGutter(paneWidth) {
  return Math.min(68, Math.max(16, 0.18 * paneWidth - 68));
}

function fluidBubblePct(colWidth) {
  const pct = (0.47 * colWidth + 175) / colWidth * 100;
  return Math.min(88, Math.max(75, pct));
}

test("chat panes establish named inline-size containers with fluid gutter formula matching desktop and split bounds", () => {
  assert.match(
    centerPaneCss,
    /\.center-pane-chat\s*\{[^}]*container-type:\s*inline-size;[^}]*container-name:\s*chat-pane;/s,
  );
  assert.match(
    centerPaneCss,
    /\.center-pane-chat\s*>\s*\*\s*\{[^}]*--chat-column-gutter:\s*clamp\(16px,\s*calc\(18cqw - 68px\),\s*68px\);/s,
  );
  assert.match(
    peerPaneCss,
    /\.peer-session-pane\s*\{[^}]*container-type:\s*inline-size;[^}]*container-name:\s*chat-pane;/s,
  );
  assert.match(
    peerPaneCss,
    /\.peer-session-pane\s*>\s*\*\s*\{[^}]*--chat-column-gutter:\s*clamp\(16px,\s*calc\(18cqw - 68px\),\s*68px\);/s,
  );
  assert.match(
    peerPaneCss,
    /\.peer-session-pane\s+\.chat-messages\s*\{[^}]*max-width:\s*min\(var\(--chat-column-max\),\s*calc\(100% - 2 \* var\(--chat-column-gutter\)\)\);[^}]*padding:\s*28px 0 max\(var\(--peer-composer-h, 180px\),\s*var\(--composer-hold, 0px\)\) 0;/s,
  );

  // Verify exact fluid gutter curve across desktop and split widths.
  assert.equal(fluidGutter(1330), 68, "wide desktop keeps exact 68px gutter");
  assert.equal(fluidGutter(756), 68, "756px stays at exact 68px gutter");
  assert.equal(Math.round(fluidGutter(550)), 31, "550px split contracts to 31px (+66px vs 64px)");
  assert.equal(Math.round(fluidGutter(467)), 16, "467px hits 16px floor (+96px vs 64px)");
  assert.equal(fluidGutter(400), 16, "400px split holds 16px floor");

  // Phone overrides remain intact.
  assert.match(phoneCss, /\.center-pane-chat\s*>\s*\*,\s*\.peer-session-pane\s*>\s*\*\s*\{\s*--chat-column-gutter:\s*12px;/s);
  assert.match(phoneAppCss, /\.phone-conversation\s+\.peer-session-pane\s*>\s*\*\s*\{\s*--chat-column-gutter:\s*12px;/s);
  assert.match(phoneAppCss, /\.phone-conversation\s+\.peer-session-pane\s+\.chat-messages\s*\{[^}]*max-width:\s*100%;/s);
});

test("containment audit: viewport-fixed overlays portal/append to document.body so chat-pane inline-size never traps them", () => {
  // ImageAnnotator portals via shared Radix Dialog.
  assert.match(readWeb("components/chat/composer/attach/image/image-annotator.tsx"), /<Dialog\s+open/);
  // SelectionQuote, SlashMenu, FileMenu, ScopedDropOverlay, ThinkingEffortPill phone sheet, CodeRainArrivals.
  assert.match(readWeb("components/chat/messages/editing/quote-to-chat.tsx"), /createPortal\([\s\S]*document\.body/);
  assert.match(readWeb("components/chat/composer/slash/slash-menu.tsx"), /createPortal\([\s\S]*document\.body/);
  assert.match(readWeb("components/chat/composer/attach/mention/file-menu.tsx"), /createPortal\([\s\S]*document\.body/);
  assert.match(readWeb("components/chat/composer/index.tsx"), /createPortal\(\s*<ScopedDropOverlay[\s\S]*document\.body/);
  assert.match(readWeb("components/chat/composer/controls/effort/thinking-effort-pill.tsx"), /createPortal\([\s\S]*document\.body/);
  assert.match(readWeb("components/chat/welcome/code-rain-arrivals.tsx"), /document\.body\.append\(canvas\)/);
});

test("narrow chat panes (<640px) hide .msg-rail and tuck .chat-view-controls into a horizontal 24px micro-pill with clearance", () => {
  assert.match(
    railCss,
    /@container chat-pane \(width < 640px\)\s*\{[\s\S]*\.msg-rail-anchor\s*\{[^}]*opacity:\s*0;[^}]*visibility:\s*hidden;[^}]*pointer-events:\s*none;[\s\S]*\.msg-rail\s*\{[^}]*pointer-events:\s*none;/s,
  );
  assert.match(
    centerPaneCss,
    /\.chat-view-controls\s*\{[^}]*right:\s*clamp\(8px,\s*calc\(18cqw - 120px\),\s*16px\);/s,
  );
  assert.match(
    centerPaneCss,
    /@container chat-pane \(width < 640px\)\s*\{[\s\S]*\.chat-view-controls\s*\{[^}]*top:\s*6px;[^}]*right:\s*12px;[^}]*flex-direction:\s*row;[^}]*padding:\s*2px;[^}]*gap:\s*2px;[^}]*border-radius:\s*var\(--radius-md\);[\s\S]*\.chat-view-control-btn\s*\{[^}]*width:\s*var\(--ui-control-inline\);[^}]*height:\s*var\(--ui-control-inline\);[^}]*border-radius:\s*var\(--radius-sm\);/s,
  );
  // Both main and split transcripts add 36px top padding below 640px (> 6px top + 24px pill height = 30px).
  assert.match(
    transcriptCss,
    /@container chat-pane \(width < 640px\)\s*\{\s*\.chat-messages\s*\{\s*padding-top:\s*36px;/s,
  );
  assert.match(
    peerPaneCss,
    /@container chat-pane \(width < 640px\)\s*\{[\s\S]*\.peer-session-pane\s+\.chat-messages\s*\{\s*padding-top:\s*36px;/s,
  );
});

test("user bubbles scale fluidly across both main and split panes without static 88% split override", () => {
  const formula = /max-width:\s*clamp\(75%,\s*calc\(47% \+ 175px\),\s*88%\);/;
  assert.match(bubblesCss.match(/\.message\.user \.message-content\s*\{([^}]*)\}/)?.[1] ?? "", formula);
  assert.match(bubblesCss.match(/\.message\.user > \.user-attachments-detached\s*\{([^}]*)\}/)?.[1] ?? "", formula);
  assert.match(bubblesCss.match(/\.message\.user \.user-channel-speaker\s*\{([^}]*)\}/)?.[1] ?? "", formula);
  assert.doesNotMatch(peerPaneCss, /\.peer-session-pane\s+\.message\.user\s+\.message-content/, "split pane must inherit the unified fluid bubble width");

  assert.equal(fluidBubblePct(900), 75, "900px wide column holds exact 75%");
  assert.equal(fluidBubblePct(760), 75, "760px column holds 75%");
  assert.ok(Math.abs(fluidBubblePct(488) - 82.86) < 0.2, "550px split (488px col) expands to ~82.9%");
  assert.equal(fluidBubblePct(398), 88, "430px split (398px col) hits 88% cap");
});

test("composer aligns flush via fluid gutter and compacts via pure-CSS @container fast paths without corrupting [data-measuring]", () => {
  assert.match(
    composerCss,
    /\.inputArea\s*\{[^}]*padding:\s*12px min\(24px,\s*var\(--chat-column-gutter\)\) 12px;[^}]*--composer-column-gutter:\s*max\(0px,\s*calc\(var\(--chat-column-gutter\) - 24px\)\);/s,
  );
  // Environment row drops viewport 760px width classes in favor of universal container-aware math.
  assert.doesNotMatch(envRowTsx, /min-\[761px\]|max-\[760px\]/);
  assert.match(
    envRowCss,
    /\.envChips\s*\{[^}]*--env-row-w:\s*min\(\s*calc\(var\(--chat-column-max\) \+ 12px\),\s*calc\(100% - 2 \* var\(--composer-column-gutter,\s*var\(--chat-column-gutter\)\) \+ 12px\)\s*\);[^}]*width:\s*var\(--env-row-w\);[^}]*margin-inline:\s*calc\(\(100% - var\(--env-row-w\)\) \/ 2\);/s,
  );

  // Named containers exclude [data-measuring] so JS probe cloning/measuring sees natural widths.
  assert.match(
    composerCss,
    /\.controlsRow:not\(\[data-measuring\]\)\s*\{[^}]*container-type:\s*inline-size;[^}]*container-name:\s*composer-controls;/s,
  );
  assert.match(
    envRowCss,
    /\.envChips:not\(\[data-measuring\]\)\s*\{[^}]*container-type:\s*inline-size;[^}]*container-name:\s*composer-env;/s,
  );

  // Controls row progressive container tiers preserve Model name down through 400-430px split panes (controlsRow ~368-398px).
  assert.match(composerCss, /@container composer-controls \(width < 530px\)[\s\S]*\[data-control="agent"\] \.badge-details/);
  assert.match(composerCss, /@container composer-controls \(width < 480px\)[\s\S]*\.effortValue/);
  assert.match(composerCss, /@container composer-controls \(width < 435px\)[\s\S]*\[data-control="harness"\] \.badge-details/);
  assert.match(composerCss, /@container composer-controls \(width < 370px\)[\s\S]*\.permission-badge \.badge-details/);
  assert.match(composerCss, /@container composer-controls \(width < 300px\)[\s\S]*\.agent-badge \.badge-details/);

  // Environment row progressive container tiers stay gated off touch phones so horizontal finger scrolling survives.
  assert.match(envRowCss, /@media \(hover: hover\), \(min-width: 761px\)\s*\{[\s\S]*@container composer-env \(width < 420px\)[\s\S]*@container composer-env \(width < 350px\)[\s\S]*@container composer-env \(width < 290px\)/s);
});

test("wide markdown tables bleed symmetrically without overflowing .chat-area or bleeding when nested", () => {
  assert.match(transcriptCss, /\.chat-area\s*\{[^}]*overflow-x:\s*hidden;[^}]*overflow-y:\s*auto;/s);
  assert.match(transcriptCss, /\.chat-area\[data-width-settling\][^{]*\{[^}]*overflow-clip-margin:\s*50vw;/s);
  assert.match(bubblesCss, /\.message-content \.md-table\s*\{[^}]*overflow-x:\s*auto;/s);
  assert.match(bubblesCss, /\.md-rendered\[data-written\]\s*\{[^}]*overflow-clip-margin:\s*50vw;/s);
  assert.doesNotMatch(bubblesCss, /:has\(/, "bubbles.css must keep zero runtime :has() selectors");
  assert.match(
    bubblesCss,
    /\.chat-messages \.chat-stream-body > \.chat-text > \.md-rendered > \.md-table[\s\S]*?\{[^}]*width:\s*max-content;[^}]*min-width:\s*100%;[^}]*max-width:\s*calc\(100cqw - 2 \* var\(--chat-column-gutter\)\);[^}]*justify-self:\s*center;/s,
  );
  assert.match(
    bubblesCss,
    /\.message-content :is\(blockquote, li, td, th, \.callout-content\) \.md-table\s*\{[^}]*width:\s*100%;[^}]*max-width:\s*100%;[^}]*justify-self:\s*stretch;/s,
  );
});

test("all modified stylesheets pass postcss-has-ancestor.cjs with zero costly :has() violations", async () => {
  const files = [
    "app/styles/chat/pane/center-pane.css",
    "app/styles/chat/pane/transcript.css",
    "app/styles/chat/pane/peer-session-pane.css",
    "app/styles/chat/messages/message-rail.css",
    "app/styles/chat/messages/bubbles.css",
    "components/chat/composer/composer.module.css",
    "components/chat/composer/environment-row/environment-row.module.css",
  ];
  for (const rel of files) {
    const css = readWeb(rel);
    await assert.doesNotReject(
      () => postcss([hasAncestorPlugin()]).process(css, { from: rel }),
      `${rel} must pass postcss-has-ancestor.cjs`,
    );
  }
});
