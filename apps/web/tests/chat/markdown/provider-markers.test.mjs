import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
installDom();

const { stripProviderMarkers } = await import("../../../lib/chat/markdown/provider-markers.ts");
const { renderMarkdown } = await import("../../../components/chat/messages/bubbles/markdown.ts");
const { copiedParts } = await import("../../../lib/chat/clipboard/copied-message.ts");

test("stripProviderMarkers removes OpenAI citation and visualization PUA envelopes", () => {
  const cited =
    "核对到两项不同的成绩：论文被选为 Spotlight。\ue200cite\ue202turn842393view1\ue202turn415891search0\ue201";
  assert.equal(stripProviderMarkers(cited), "核对到两项不同的成绩：论文被选为 Spotlight。");

  const viz =
    '报告已生成。\ue200visualize\ue202{"path":"/tmp/report.html"}\ue201\n继续下一步。';
  assert.equal(stripProviderMarkers(viz), "报告已生成。\n继续下一步。");
});

test("stripProviderMarkers hides incomplete trailing envelopes during streaming", () => {
  assert.equal(
    stripProviderMarkers("结论如下。\ue200cite\ue202turn842393"),
    "结论如下。",
  );
  assert.equal(stripProviderMarkers("结论如下。\ue200"), "结论如下。");
});

test("stripProviderMarkers unwraps entity display names and drops stray PUA delimiters", () => {
  const src = 'Built by \ue200entity\ue202["org","OpenAI","desc"]\ue201\ue203 today\ue204.';
  assert.equal(stripProviderMarkers(src), "Built by OpenAI today.");
});

test("stripProviderMarkers leaves fenced code blocks and inline code spans intact", () => {
  const fenced = "前文\ue200cite\ue202turn0search0\ue201\n```txt\n\ue200cite\ue202turn0search0\ue201\n```\n后文";
  assert.equal(stripProviderMarkers(fenced), "前文\n```txt\n\ue200cite\ue202turn0search0\ue201\n```\n后文");

  const inline = "保留 `\ue200cite\ue202turn0search0\ue201` 并清理外部\ue200cite\ue202turn0search1\ue201。";
  assert.equal(stripProviderMarkers(inline), "保留 `\ue200cite\ue202turn0search0\ue201` 并清理外部。");
});

test("renderMarkdown and copiedParts strip provider citation markers", () => {
  const raw = "排名第一。\ue200cite\ue202turn842393view1\ue202turn415891search0\ue201";
  const html = renderMarkdown(raw, { cache: false });
  assert.doesNotMatch(html, /[\ue200-\ue206]/);
  assert.doesNotMatch(html, /turn842393view1/);
  assert.match(html, /排名第一。/);

  const copied = copiedParts(raw);
  assert.equal(copied.text, "排名第一。");
});
