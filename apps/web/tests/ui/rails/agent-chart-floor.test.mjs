import assert from "node:assert/strict";
import test from "node:test";

import {
  buildWorkChart,
  chartWindow,
  focusOn,
  stepFocus,
} from "../../../components/right-sidebar/running/agent-chart/agent-chart-model.ts";

const text = (en) => en;

test("SHELL-07: chartWindow, focusOn, and stepFocus respect floor=1 so hidden Topics never leaves an empty left column", () => {
  // 288px (1 column), 544px (2 columns), 800px (3 columns) with 4 levels and floor=1.
  assert.deepEqual(chartWindow(1, 1, 4, 1), { first: 1, last: 1 });
  assert.deepEqual(chartWindow(1, 2, 4, 1), { first: 1, last: 2 });
  assert.deepEqual(chartWindow(1, 3, 4, 1), { first: 1, last: 3 });

  // Stepping left at the floor is blocked (never exposes hidden column 0).
  assert.equal(stepFocus(1, 1, -1, 4, 1), null);
  assert.equal(stepFocus(1, 2, -1, 4, 1), null);
  assert.equal(stepFocus(2, 2, -1, 4, 1), null);
  assert.equal(stepFocus(1, 3, -1, 4, 1), null);

  // Focusing column 3 in 2-column mode slides to [2, 3], then stepping back returns to [1, 2] and stops.
  const next = focusOn(1, 2, 3, 4, 1);
  assert.equal(next, 3);
  assert.deepEqual(chartWindow(next, 2, 4, 1), { first: 2, last: 3 });
  const back = stepFocus(next, 2, -1, 4, 1);
  assert.equal(back, 2);
  assert.deepEqual(chartWindow(back, 2, 4, 1), { first: 1, last: 2 });
  assert.equal(stepFocus(back, 2, -1, 4, 1), null);
});

test("WorkChart decodes HTML entities like &#x20; and &amp; in topic titles, requests, and replies", () => {
  const roots = buildWorkChart(
    [
      {
        key: "main",
        name: "Main",
        color: null,
        current: true,
        runs: [
          {
            id: "r1",
            execution_id: "e1",
            asked_by: "you",
            asked_preview: "Check&#x20;OpenProgram&#x20;&amp;&#x20;verify",
            reply: "Done&#x20;checking&#x20;all&#x20;files",
            started_at: 1000,
            ended_at: 1010,
            topic_id: "t1",
            topic_title: "Audit&#x20;UI",
            topic_order: 0,
            steps: [],
          },
        ],
      },
    ],
    {
      text,
      now: 1020,
      waitOf: () => null,
      hasActions: () => false,
      liveCalls: () => [],
      reportName: () => null,
      nextWake: null,
      earlier: 0,
      tasks: new Map(),
    },
  );

  const topic = roots.find((r) => r.kind === "topic");
  assert.ok(topic && topic.kind === "topic");
  assert.equal(topic.node.title, "Audit UI");
  const msg = topic.node.kids?.[0];
  assert.ok(msg);
  assert.equal(msg.words, "Check OpenProgram & verify");
  assert.ok(!msg.words.includes("&#x20;"));
});
