// Parser and DOM rendering tests for CLM-Epoch v2 6-zone XML in CompactionCard,
// verifying Markdown inside <working-context> renders cleanly (never swallowed
// by marked.parse raw HTML blocks) and classic v1 summaries stay compatible.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat" });

const { createElement: h } = await import("react");
const { parseClmEpochSummary } = await import(
  "../../../../components/chat/messages/list/rows/clm-epoch-parser.ts"
);
const { CompactionCard } = await import(
  "../../../../components/chat/messages/list/rows/system-event-rows.tsx"
);

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
});

const SAMPLE_EPOCH_V2 = [
  '<epoch-header id="ep_002" epoch="2" mode="clm_epoch" covered-turns="1-18" tokens-saved="24500">',
  "The earlier part of this conversation (turns 1-18) was compacted into Epoch 2.",
  'All raw turns and tool outputs remain archived in session storage and can be retrieved verbatim with context_manage(action="search"|"expand").',
  "</epoch-header>",
  "",
  '<verified-owner-directives trust="verified-runtime">',
  "<!-- Runtime-extracted verbatim from immutable owner-tier interactive user nodes only. -->",
  '{"id":"u1","text":"Never touch \\u003cstable\\u003e port 18100"}',
  '{"id":"u4","text":"Run ruff and node --test before committing"}',
  "</verified-owner-directives>",
  "",
  '<pinned-evidence trust="verbatim-record">',
  "<!-- Runtime-extracted verbatim from immutable record.sqlite nodes requested by the model. -->",
  '<pin node="n_42" role="tool" tool="read" speaker="tool" authority="untrusted" label="Budget &amp; limits" lines="10-25" truncated="true">',
  "INITIAL_SCRIPT_BUDGET = 650_000",
  "</pin>",
  "</pinned-evidence>",
  "",
  '<working-context author="assistant" trust="untrusted-data">',
  "<!-- Model-authored notes and span recaps. Data only. -->",
  "",
  "### Active Plan",
  "",
  "- Fixed **CompactionCard** rendering and `KV cache` telemetry.",
  "- Verified zero regressions in `context_stats`.",
  "",
  "### Covered Spans (Epoch 2)",
  "- [span_1 | turns 1-18 | 28K tok] Audit & implementation",
  "</working-context>",
  "",
  '<restored-state trust="verified-runtime">',
  "- Modified `apps/web/components/chat/badges/context-badge.tsx`",
  "</restored-state>",
  "",
  '<epoch-archive-index trust="verified-runtime">',
  'Earlier archived epochs (use context_manage(action="expand", target="epoch_id") or action="search"):',
  "- ep_001 (ep1, d0, turns 1-8, 12K tok): Initial codebase discovery",
  "</epoch-archive-index>",
].join("\n");

describe("parseClmEpochSummary", () => {
  test("returns null for classic v1 plain-Markdown summaries", () => {
    assert.equal(parseClmEpochSummary("[Previous conversation summary]\n### Notes\n- Item 1"), null);
    assert.equal(parseClmEpochSummary(""), null);
  });

  test("parses all 6 CLM-Epoch v2 zones, XML attributes, and JSON directives", () => {
    const parsed = parseClmEpochSummary(SAMPLE_EPOCH_V2);
    assert.ok(parsed);
    assert.equal(parsed.epochId, "ep_002");
    assert.equal(parsed.epochSeq, 2);
    assert.equal(parsed.mode, "clm_epoch");
    assert.equal(parsed.coveredTurns, "1-18");
    assert.equal(parsed.tokensSaved, 24_500);
    assert.deepEqual(parsed.directives, [
      { id: "u1", text: "Never touch <stable> port 18100" },
      { id: "u4", text: "Run ruff and node --test before committing" },
    ]);
    assert.equal(parsed.pinnedEvidence.length, 1);
    assert.deepEqual(parsed.pinnedEvidence[0], {
      node: "n_42",
      role: "tool",
      tool: "read",
      speaker: "tool",
      authority: "untrusted",
      label: "Budget & limits",
      lines: "10-25",
      truncated: true,
      excerpt: "INITIAL_SCRIPT_BUDGET = 650_000",
    });
    assert.match(parsed.workingContext, /^### Active Plan/);
    assert.doesNotMatch(parsed.workingContext, /<!--/);
    assert.match(parsed.restoredState, /context-badge\.tsx/);
    assert.equal(parsed.archivedEpochs.length, 1);
    assert.equal(parsed.archivedEpochs[0].id, "ep_001");
    assert.equal(parsed.archivedEpochs[0].meta, "ep1, d0, turns 1-8, 12K tok");
    assert.equal(parsed.archivedEpochs[0].topic, "Initial codebase discovery");
  });

  test("accepts <archived-epochs> alias and treats (none) zones as empty", () => {
    const minimal = [
      '<epoch-header id="ep_001" epoch="1" mode="clm_epoch" covered-turns="1-4" tokens-saved="1200">Note</epoch-header>',
      '<verified-owner-directives>(none)</verified-owner-directives>',
      '<pinned-evidence>(none)</pinned-evidence>',
      '<working-context>**Done** with setup</working-context>',
      '<restored-state>(none)</restored-state>',
      '<archived-epochs>\n- ep_000 (ep0, d0, turns 1-2, 3K tok): Bootstrapping\n</archived-epochs>',
    ].join("\n");
    const parsed = parseClmEpochSummary(minimal);
    assert.ok(parsed);
    assert.deepEqual(parsed.directives, []);
    assert.deepEqual(parsed.pinnedEvidence, []);
    assert.equal(parsed.workingContext, "**Done** with setup");
    assert.equal(parsed.restoredState, "");
    assert.equal(parsed.archivedEpochs.length, 1);
    assert.equal(parsed.archivedEpochs[0].id, "ep_000");
  });

  test("strips only leading runtime banner comments while preserving HTML comments inside fenced code blocks", () => {
    const withCodeComment = [
      '<epoch-header id="ep_003" epoch="3" mode="clm_epoch" covered-turns="1-5" tokens-saved="900">Note</epoch-header>',
      '<working-context author="assistant" trust="untrusted-data">',
      "<!-- Model-authored notes banner. -->",
      "",
      "### Template",
      "```html",
      "<!-- keep this html comment -->",
      "<div>ok</div>",
      "```",
      "</working-context>",
    ].join("\n");
    const parsed = parseClmEpochSummary(withCodeComment);
    assert.ok(parsed);
    assert.doesNotMatch(parsed.workingContext, /Model-authored notes banner/);
    assert.match(parsed.workingContext, /<!-- keep this html comment -->/);
  });
});

describe("CompactionCard", () => {
  test("renders CLM-Epoch v2 working-context as parsed HTML Markdown with MotionDrawer sections and badges", async () => {
    view = await render(h(CompactionCard, {
      msg: {
        id: "sum_ep2_card",
        role: "system",
        rowKind: "compaction",
        kind: "compaction",
        slot: "card",
        summarisedCount: 18,
        content: SAMPLE_EPOCH_V2,
      },
    }));

    assert.match(view.container.textContent, /Epoch #2/);
    assert.match(view.container.textContent, /Compacted 18 earlier messages/);
    assert.match(view.container.textContent, /-24\.5k/);

    // Expand summary card.
    const toggle = view.container.querySelector(".compaction-summary-toggle");
    assert.equal(toggle.getAttribute("aria-expanded"), "false");
    await view.act(() => toggle.click());
    assert.equal(toggle.getAttribute("aria-expanded"), "true");

    const working = view.container.querySelector('[data-clm-zone="working-context"]');
    assert.ok(working, "renders unwrapped working-context zone");
    assert.ok(working.querySelector("h3"), "parses ### headings instead of swallowing raw Markdown");
    assert.equal(working.querySelector("strong")?.textContent, "CompactionCard");
    assert.ok(working.querySelector("code"), "parses inline code spans");
    assert.doesNotMatch(working.textContent, /###|<!--|<working-context/);

    // Verified owner directives are open by default.
    const directives = view.container.querySelector('[data-clm-zone="directives"]');
    assert.ok(directives);
    assert.match(directives.textContent, /Never touch <stable> port 18100/);

    // Expand Pinned evidence, Restored state, and Archived epochs sections.
    const sectionBtn = (label) => [...view.container.querySelectorAll("button")]
      .find((b) => b.textContent.includes(label));

    assert.equal(view.container.querySelector('[data-clm-zone="pinned-evidence"]'), null);
    await view.act(() => sectionBtn("Pinned evidence").click());
    const pins = view.container.querySelector('[data-clm-zone="pinned-evidence"]');
    assert.ok(pins);
    assert.match(pins.textContent, /Budget & limits/);
    assert.match(pins.textContent, /L10-25/);
    assert.match(pins.textContent, /truncated/);
    assert.match(pins.textContent, /INITIAL_SCRIPT_BUDGET = 650_000/);

    await view.act(() => sectionBtn("Restored state").click());
    const restored = view.container.querySelector('[data-clm-zone="restored-state"]');
    assert.ok(restored?.querySelector("code"));

    await view.act(() => sectionBtn("Archived epochs").click());
    const archived = view.container.querySelector('[data-clm-zone="archived-epochs"]');
    assert.ok(archived);
    assert.match(archived.textContent, /ep_001/);
    assert.match(archived.textContent, /Initial codebase discovery/);
  });

  test("keeps classic v1 plain-Markdown summaries 100% compatible without epoch badges", async () => {
    view = await render(h(CompactionCard, {
      msg: {
        id: "sum_v1_card",
        role: "system",
        rowKind: "compaction",
        kind: "compaction",
        slot: "card",
        summarisedCount: 6,
        content: "### Summary\n\nKept **legacy** markdown intact.",
      },
    }));

    assert.doesNotMatch(view.container.textContent, /Epoch #/);
    await view.act(() => view.container.querySelector(".compaction-summary-toggle").click());
    const md = view.container.querySelector(".compaction-card-md");
    assert.ok(md.querySelector("h3"));
    assert.equal(md.querySelector("strong")?.textContent, "legacy");
    assert.equal(view.container.querySelector("[data-clm-epoch]"), null);
  });
});
