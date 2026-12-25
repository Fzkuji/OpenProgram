// In-depth research on screen: the line above the input box, what is asked of the Worker, and the report page.
import assert from "node:assert/strict";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  cssModules: "empty",
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/solar-icons": "export const SolarIcon = () => null;",
    "next/navigation": "export const useSearchParams = () => new URLSearchParams(globalThis.__query); export const usePathname = () => '/research';",
    "@/lib/nav/navigate": "export const navigate = (path) => { globalThis.__went = path; };",
    "@/lib/tabs/navigation/open-session": "export const openSession = (id) => { globalThis.__went = id; };",
  },
  replace: {
    "/components/ui/dialog.tsx": `export const Dialog = ({ children }) => children; export const DialogContent = ({ children }) => children;
      export const DialogDescription = DialogContent; export const DialogFooter = DialogContent;
      export const DialogHeader = DialogContent; export const DialogTitle = DialogContent;`,
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true;",
    "/components/ui/manage-page.tsx": `import { createElement as h } from "react"; export const ManagePage = ({ children }) => children;
      export const ManagePageHeader = ({ title }) => h("header", null, title);
      export const ManageEmptyState = ({ title, description, action }) => h("div", null, title, description, action);`,
    "/components/ui/dropdown-menu.tsx": `import { createElement as h } from "react"; export const DropdownMenu = ({ children }) => children;
      export const DropdownMenuTrigger = DropdownMenu; export const DropdownMenuContent = DropdownMenu;
      export const DropdownMenuItem = ({ children, onSelect }) => h("button", { onClick: onSelect }, children);`,
    "/lib/runtime-bridge/dom/markdown-render.ts": "export const sanitizeHtml = (html) => html.replace(/<script.*?<\\/script>/g, '');",
  },
});
installDom({ pathname: "/research" });
globalThis.__query = "session=s&id=r1";

const calls = [];
let answers = {};
globalThis.fetch = async (url, init = {}) => {
  calls.push([init.method ?? "GET", String(url), init.body ? JSON.parse(init.body) : null]);
  const answer = answers[`${init.method ?? "GET"} ${String(url)}`] ?? { status: 404, body: { error: "not found" } };
  return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
};

const { act, createElement } = await import("react");
const {
  noteResearch, progressParts, reasonText, updateSessionResearch, useResearch, workedSeconds,
} = await import("../../lib/research/research-state.ts");
const { asResearch, beginsReply } = await import("../../lib/research/command.ts");
const { queuedMessagePayload } = await import("../../lib/chat/send/queued-attachments.ts");
const { shownResearch } = await import("../../lib/research/shown-research.ts");
const { ResearchBar } = await import("../../components/research/research-bar.tsx");
const { ResearchPage } = await import("../../components/research/research-page.tsx");

const text = (en) => en;
const research = (given = {}) => ({
  id: "r1", title: "Trams", question: "How many trams?", status: "planned", reason: "", finish: "", revision: 1,
  plan: { title: "Trams", questions: ["How many?", "Since when?"], approach: "", revision: 1 },
  limits: { minutes: 30, cost_usd: 5, sources: 60 }, spent: { seconds: 60, cost_usd: 0.4, cost_known: true, tokens: 9 },
  active_since: null, search_count: 2, source_count: 3, failed_reads: 0, activity: null, last_sources: [], last_searches: [],
  report: null, versions: [], updated_at: 1, ...given,
});
const button = (view, label) => [...view.container.querySelectorAll("button")].find((one) => one.textContent.includes(label));
const press = async (view, label) => { await act(async () => { button(view, label).click(); await new Promise((done) => setTimeout(done, 0)); }); };

test("the draft becomes the question once", () => {
  assert.equal(asResearch("  how many trams?"), "/research how many trams?");
  assert.equal(asResearch("/research how many trams?"), "/research how many trams?");
  assert.equal(asResearch(""), "/research ");
  assert.equal(asResearch("/researchers of trams"), "/research /researchers of trams");
});

test("a question and a start begin a reply, the other commands are answered beside one", () => {
  for (const command of ["/research how many trams?", "/research start", "/deep-research continue", "/research\nHow many?",
    "/research report on trams", "/research start of the war", "/research --now trams"]) assert.equal(beginsReply(command), true, command);
  for (const command of ["/research", "/research finish", "/research limits minutes=3 cost=2", "/research plan 2 Since when?",
    "/research report", "/research report pdf my report.pdf", "/research report a b.docx", "/research cancel", "/researchers", "research x"]) {
    assert.equal(beginsReply(command), false, command);
  }
});

test("the files of a question stand behind its command, those of a message before it", () => {
  const docs = [{ id: "d", filename: "fleet.pdf", ext: "pdf", sizeBytes: 2048, dataB64: "AA", mediaType: "application/pdf" }];
  assert.match(queuedMessagePayload({ text: "/research how many?", docs }).text, /^\/research how many\?\n\n\[attachment: fleet\.pdf/);
  assert.match(queuedMessagePayload({ text: "how many?", docs }).text, /^\[attachment: fleet\.pdf[^\n]*\n\nhow many\?$/);
});

test("an earlier research that is looked at or deleted leaves the present one in its place", () => {
  updateSessionResearch("b", research({ id: "new", created_at: 20 }));
  noteResearch("b", research({ id: "old", created_at: 10, status: "done" }));
  noteResearch("b", research({ id: "old", created_at: 10, deleted: true }));
  assert.equal(useResearch.getState().bySession.b.id, "new");
  noteResearch("b", research({ id: "newer", created_at: 30 }));
  assert.equal(useResearch.getState().bySession.b.id, "newer");
});

test("an older state of a research never replaces a newer one, another research does", () => {
  updateSessionResearch("a", research({ revision: 4 }));
  updateSessionResearch("a", research({ revision: 3, title: "old" }));
  assert.equal(useResearch.getState().bySession.a.title, "Trams");
  updateSessionResearch("a", research({ id: "r2", revision: 1, title: "new" }));
  assert.equal(useResearch.getState().bySession.a.title, "new");
  updateSessionResearch("a", research({ id: "r2", revision: 2, deleted: true }));
  assert.equal(useResearch.getState().bySession.a, null);
});

test("time and cost are shown against their limits, and a cost that is not all known says so", () => {
  const one = research({ status: "researching", active_since: 100, spent: { seconds: 60, cost_usd: 0.4, cost_known: false, tokens: 0 } });
  assert.equal(workedSeconds(one, 130_000), 90);
  assert.deepEqual(progressParts(one, 130_000, text), ["2 searches", "3 of 60 sources", "1m 30s of 30 min", "≥ $0.40 of $5"]);
  assert.deepEqual(progressParts({ ...one, limits: { minutes: null, cost_usd: null, sources: null } }, 130_000, text),
    ["2 searches", "3 sources", "1m 30s", "≥ $0.40"]);
  assert.match(reasonText(research({ status: "researching", missing: "search" }), text), /no web search/);
  assert.match(reasonText(research({ status: "stopped", reason: "restart" }), text), /ended meanwhile/);
});

test("the plan waits above the input box: it is started as a message and changed with a request", async () => {
  updateSessionResearch("s", research());
  const sent = [];
  const view = await render(createElement(ResearchBar, { sessionId: "s", onCommand: (command) => sent.push(command) }));
  assert.match(view.container.textContent, /How many\?Since when\?/);
  await press(view, "Start research");
  assert.deepEqual(sent, ["/research start"]);

  answers = { "POST /api/sessions/s/research/r1": { body: { research: research({ revision: 2, limits: { minutes: 10, cost_usd: 5, sources: 60 } }) } } };
  await press(view, "Change…");
  assert.equal(view.container.querySelectorAll("textarea").length, 2);
  const remove = view.container.querySelector('[aria-label="Remove question 2"]');
  await act(async () => { remove.click(); });
  assert.equal(view.container.querySelectorAll("textarea").length, 1);
  calls.length = 0;
  await act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await new Promise((done) => setTimeout(done, 0));
  });
  assert.deepEqual(calls.map((call) => call[2]), [{ action: "plan", title: "Trams", questions: ["How many?"], revision: 1 }]);
  await view.unmount();
});

test("a refused change keeps the dialog open and says why", async () => {
  updateSessionResearch("s2", research());
  answers = { "POST /api/sessions/s2/research/r1": { status: 409, body: { error: "The plan changed meanwhile.", error_zh: "计划已被修改。" } } };
  const view = await render(createElement(ResearchBar, { sessionId: "s2", onCommand() {} }));
  await press(view, "Change…");
  await act(async () => { view.container.querySelector('[aria-label="Remove question 2"]').click(); });
  await act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await new Promise((done) => setTimeout(done, 0));
  });
  assert.equal(view.container.querySelector('[role="alert"]').textContent, "The plan changed meanwhile.");
  await view.unmount();
});

test("while it searches the line names what is read; a stopped one goes on or is written; a finished one opens", async () => {
  updateSessionResearch("s3", research({ status: "researching", activity: { kind: "page", text: "https://www.stats.example.org/x", at: 1 } }));
  const sent = [];
  const view = await render(createElement(ResearchBar, { sessionId: "s3", onCommand: (command) => sent.push(command) }));
  assert.match(view.container.textContent, /Reading stats\.example\.org/);
  assert.ok(button(view, "Write the report now"));
  await act(async () => updateSessionResearch("s3", research({ revision: 2, status: "stopped", reason: "person" })));
  await press(view, "Write the report");
  await press(view, "Continue");
  assert.deepEqual(sent, ["/research finish", "/research continue"]);
  const report = { version: 1, created_at: 1, title: "Trams", cited: 2, statements: 5, unsourced_count: 1, own_count: 0, figures_count: 0 };
  await act(async () => updateSessionResearch("s3", research({ revision: 3, status: "done", report, versions: [report] })));
  assert.match(view.container.textContent, /2 sources cited · 1 statements without a source/);
  await press(view, "Open the report");
  assert.equal(globalThis.__went, "/research?session=s3&id=r1");
  await act(async () => { view.container.querySelector('[aria-label="Close this line"]').click(); });
  assert.equal(view.container.textContent, "");
  await view.unmount();
});

test("each tab keeps the report it shows", () => {
  const a = { session: "s", id: "a" }, b = { session: "s", id: "b" }, none = { session: "", id: "" };
  assert.deepEqual(shownResearch("t1", "/research", a), a);
  assert.deepEqual(shownResearch("t2", "/chat", none), null);
  assert.deepEqual(shownResearch("t2", "/research", b), b);
  assert.deepEqual(shownResearch("t1", "/research", b), a, "the address is still that of the other tab");
  assert.deepEqual(shownResearch("t2", "/research", none), b);
});

test("the report page: contents, marks, numbered sources with the text that was read", async () => {
  const report = {
    version: 1, title: "Trams in the city", language: "en", created_at: 1_700_000_000, about: "1 source cited",
    html: '<h2 id="h">Fleet</h2><p>412 trams <a href="#s1" data-source="1">[1]</a>. Many people like them.<span data-mark="no_source">no source</span></p><script>1</script>',
    headings: [{ level: 2, text: "Fleet", id: "h" }, { level: 2, text: "Orders", id: "o" }],
    cited: [{ n: 4, k: 1, address: "https://stats.example.org/2025", title: "Statistics", kind: "page" }],
    others: [{ n: 5, address: "C:\\notes\\trams.txt", title: "", kind: "file" }],
    statements: 2, unsourced_count: 1, own_count: 0, figures_count: 0,
  };
  answers = {
    "GET /api/sessions/s/research/r1": { body: { research: { ...research({ revision: 9, status: "done", report, versions: [report] }), sources: [], searches: [{ query: "trams 2025", found: 3, at: 1 }] }, report } },
    "GET /api/sessions/s/research": { body: { items: [research()] } },
    "GET /api/sessions/s/research/r1/sources/4": { body: { text: "The city had 412 trams." } },
  };
  const view = await render(createElement(ResearchPage));
  await act(async () => { await new Promise((done) => setTimeout(done, 5)); });
  const shown = view.container;
  assert.match(shown.textContent, /Trams in the city/);
  assert.equal(shown.querySelector("script"), null);
  assert.ok(shown.querySelector('nav[aria-label="Contents"]'));
  assert.match(shown.querySelector("#research-source-1").textContent, /\[1\]Statisticshttps:\/\/stats\.example\.org\/2025/);
  assert.match(shown.textContent, /Read, but not cited/);
  await press(view, "What was read");
  assert.match(shown.textContent, /The city had 412 trams\./);
  assert.ok(button(view, "Next of 1 marks"));
  for (const format of ["Word", "PDF", "Markdown", "Web page"]) assert.ok(button(view, format), format);
  await act(async () => { shown.querySelector("a[data-source]").click(); });
  assert.ok(shown.querySelector("#research-source-1").hasAttribute("data-found"));

  answers = { "POST /api/sessions/s/research/r1": { body: { deleted: "r1" } } };
  await press(view, "Delete");
  assert.match(shown.textContent, /no longer exists/);
  await view.unmount();
});
