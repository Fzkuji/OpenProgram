// Loaded into the Playwright MCP process that drives the user's own Chrome or
// Edge. Playwright brings a tab to the front whenever the Agent switches to
// it, and opens new tabs in front; neither has an option, and both pull the
// page away from a person who is using the browser. Once connected with a
// token, the extension also focuses the browser's window; its own
// background option turns that off. The browser coming in front of the other
// applications when the connect page opens is Chrome's doing and is undone
// by computer_use/desktop/front.py.
//
// It also makes one step one call without a fixed wait. Playwright MCP waits
// 500 ms after every tool, a read included, and as long again when the page
// made any request meanwhile; the wait is a timer in the page, which Chrome
// holds back to once a second in a tab behind others. Here a call says in
// `_meta.openprogram` (written by extension.py) which tab it is for, how long
// what it does may take to show, and whether to show the page.
"use strict";

const fs = require("fs");
const Module = require("module");
const path = require("path");

const QUIET = `(${fs.readFileSync(path.join(__dirname, "page_quiet.js"), "utf8").trim()})()`;
// How long an action's page is watched, in ms: until nothing changed in it for QUIET_MS, at most REST_MS;
// longer for requests the action started, for a document it goes to, and for one the call asked for.
const QUIET_MS = 100, REST_MS = 500, REQUESTS_MS = 2000, DOCUMENT_MS = 3000, LOAD_MS = 10000;

const pause = (ms) => new Promise((done) => setTimeout(done, ms));
// A page whose script never yields does not answer; `instead` stands for what it would have said.
const within = (ms, answer, instead) => Promise.race([answer.catch(() => instead), pause(ms).then(() => instead)]);

// What Playwright knows of a page without asking it: the document it is going to (`going`; until that one
// arrives Chrome holds every script sent to the page), how many it went to, and its open requests.
function watched(page) {
  if (page.__openprogram) return page.__openprogram;
  const state = page.__openprogram = { key: Date.now().toString(36) + "-" + Math.random().toString(36).slice(2),
    going: null, documents: 0, open: new Set() };
  const ofPage = (request) => {
    try {
      return request.isNavigationRequest() && request.frame() === page.mainFrame();
    } catch {
      return true;  // the first document of a new page has no frame yet
    }
  };
  const over = (request) => {
    state.open.delete(request);
    if (request === state.going) state.going = null;
  };
  page.on("request", (request) => {
    if (ofPage(request)) state.going = request;
    else if (["document", "script", "xhr", "fetch"].includes(request.resourceType())) state.open.add(request);
  });
  page.on("requestfailed", over);
  page.on("requestfinished", (request) => {
    if (!request.redirectedTo()) over(request);
  });
  page.on("framenavigated", (frame) => {
    if (frame !== page.mainFrame()) return;
    state.going = null;
    state.documents += 1;
  });
  return state;
}

// Runs `act`, then waits for what it started: a document, requests, changes to the page. `wait`, from the
// call, is how long the first change may take to come; 0 waits for nothing. `opened` when `act` opened the page.
async function settled(tab, act, opened = false) {
  const first = tab.context.__openprogram?.wait ?? 100;
  if (!first) return act();
  const page = tab.page, state = watched(page), earlier = new Set(state.open), documents = state.documents;
  const before = opened ? Promise.resolve(null) : page.evaluate(QUIET).catch(() => null);
  const result = await act();
  if (page.__openprogramStill) {  // the action says it changed nothing but a field
    page.__openprogramStill = false;
    return result;
  }
  const began = Date.now(), changes = (await within(QUIET_MS, before, null))?.changes;
  let read = 0;  // since when the page can be read
  while (!page.isClosed() && !tab.modalStates().length) {
    const now = state.going ? null : await within(QUIET_MS, page.evaluate(QUIET), null);
    const time = Date.now(), passed = time - began, moved = opened || state.documents !== documents;
    const unread = !now || (moved && now.quiet === null);
    read = unread ? 0 : read || time;
    const waiting = [...state.open].some((request) => !earlier.has(request));
    const changed = moved || (now && now.changes !== changes) || passed >= first;
    if (!unread && now.quiet >= QUIET_MS && changed && !waiting) break;
    if (unread ? passed >= (opened ? LOAD_MS : DOCUMENT_MS) : time - read >= (waiting ? REQUESTS_MS : REST_MS)) break;
    await pause(20);
  }
  return result;
}

// A dialog a step meets is closed as a browser with nobody at it closes it, and the answer says so: it would
// hold the page and every later step. One that opens between steps is the user's to answer until the next step.
async function shut(context, dialog) {
  context.__openprogramSaid.push(`- ${dialog.type()} dialog closed without accepting it: ${JSON.stringify(dialog.message())}`);
  await (dialog.type() === "beforeunload" ? dialog.accept() : dialog.dismiss()).catch(() => {});
}

function dialog(tab, shown) {
  if (tab.context.__openprogramSaid) void shut(tab.context, shown);
  else tab._dialogShown(shown);
}

async function outline(page, options) {
  if (page.frames().some((frame) => frame !== page.mainFrame() && !frame.url())) {
    const short = await page.ariaSnapshot({ ...options, timeout: 1000 }).catch(() => null);
    if (short !== null) return short;
  }
  return page.ariaSnapshot(options);
}

// Why the page shows nothing now, "" when it answers.
async function held(page) {
  const state = watched(page);
  if (state.going) return loading(state);
  const answered = await within(DOCUMENT_MS, page.evaluate(() => true), false);
  return answered ? "" : "The page does not answer: a script of its own keeps it busy.";
}

const loading = (state) => `The page is still loading ${state.going.url()} and shows nothing until that answers.`;

function told(context, extra) {
  const tabs = context.tabs().map((tab) => ({
    key: watched(tab.page).key, url: tab.page.url(), title: tab._lastHeader?.title ?? "", current: tab.isCurrentTab(),
  }));
  return { openprogram: { tabs, ...extra } };
}

// One tool call, for the tab it names: refused, with nothing sent, once that tab closed or, when the call
// names an address, once it is at another one.
async function call(backend, name, args, signal) {
  const step = args._meta?.openprogram, context = backend._context;
  context.__openprogram = step;
  if (!step) return backend._callTool(name, args, signal);
  const unsent = (text, extra) => ({ content: [{ type: "text", text: "### Error\n" + text + " Nothing was sent." }],
    isError: true, _meta: told(context, extra) });
  for (const tab of context.tabs()) watched(tab.page);
  if (step.tab) {
    const tab = context.tabs().find((item) => watched(item.page).key === step.tab);
    if (!tab || (step.url !== undefined && tab.page.url() !== step.url))
      return unsent("The tab closed or went to another address.", { refused: true });
    context._currentTab = tab;
    const state = watched(tab.page);
    for (const until = Date.now() + DOCUMENT_MS; !step.leaves && state.going && Date.now() < until;) await pause(20);
    if (!step.leaves && state.going) return unsent(`${loading(state)} Wait for it, or navigate elsewhere.`);
  }
  const said = context.__openprogramSaid = [], here = context.currentTab() && watched(context.currentTab().page);
  const documents = here?.documents;
  let answer;
  try {
    for (const state of context.currentTab()?.modalStates() ?? []) {
      if (state.type !== "dialog") continue;
      context.currentTab().clearModalState(state);
      await shut(context, state.dialog);
    }
    answer = await backend._callTool(name, args, signal);
  } finally {
    context.__openprogramSaid = null;
  }
  if (answer.isError && name === "browser_navigate" && here) {
    // Chrome's error page follows the failure and would cut off the next navigation.
    for (const until = Date.now() + REST_MS; here.documents === documents && Date.now() < until;) await pause(20);
  }
  if (said.length) answer.content = [...answer.content, { type: "text", text: "### Dialogs\n" + said.join("\n") }];
  // A screenshot is scaled down without saying so; the page's width tells its scale.
  const page = context.currentTab()?.page;
  const width = name === "browser_take_screenshot" && page && !answer.isError
    ? await within(1000, page.evaluate("innerWidth"), 0) : undefined;
  return { ...answer, _meta: told(context, { width }) };
}

globalThis.__openprogramBrowser = { call, dialog, held, outline, settled, watched, within };

// Playwright 0.0.79 can lose the last attached tab while awaiting a
// snapshot. Its response renderer then dereferences an absent header's url.
const PAGE_HEADER = 'addSection("Page", renderTabMarkdown(tabHeaders.find((h) => h.current) ?? tabHeaders[0]));';
const HOOKS = "globalThis.__openprogramBrowser";
// Which tab a call is for reaches Playwright only through this: without it a step could act on another tab.
const CALL_TOOL = "async callTool(name, rawArguments = {}, signal) {";
const EDITS = [
  [PAGE_HEADER, 'if (tabHeaders.length) ' + PAGE_HEADER],
  ['url3.searchParams.set("token", token);',
    '{ url3.searchParams.set("token", token); url3.searchParams.set("background", "true"); }'],
  ['"chrome.tabs.create", [{ url: url3 }]', '"chrome.tabs.create", [{ url: url3, active: false }]'],
  ['throw new Error(`Tab ${index} not found`);\n        await tab2.page.bringToFront();',
    "throw new Error(`Tab ${index} not found`);"],
  [CALL_TOOL,
    `async callTool(name, rawArguments = {}, signal) { return ${HOOKS}.call(this, name, rawArguments, signal); }
      async _callTool(name, rawArguments = {}, signal) {`],
  ["async function waitForCompletion(tab2, callback) {",
    `async function waitForCompletion(tab2, callback) {\n  return ${HOOKS}.settled(tab2, callback);`],
  // An opened page is shown once its document is read and at rest; a part that never arrives does not hold it.
  ['await this.page.goto(url3, { waitUntil: "domcontentloaded",', 'await this.page.goto(url3, { waitUntil: "commit",'],
  ['await this.waitForLoadState("load", { timeout: 5e3 });', `await ${HOOKS}.settled(this, async () => {}, true);`],
  ['"dialog", (dialog) => this._dialogShown(dialog)', `"dialog", (dialog) => ${HOOKS}.dialog(this, dialog)`],
  // Every answer carries every tab's title: one busy page must not hold back the others.
  ["title = await this.page.title();", `title = await ${HOOKS}.within(500, this.page.title(), this._lastHeader?.title);`],
  // The page comes in the answer, not in a file the answer links to.
  ['const snapshotToFile = this._includeSnapshot !== "explicit" || !!this._includeSnapshotFileName;',
    "const snapshotToFile = !!this._includeSnapshotFileName;"],
  // A frame whose document never comes is left out only when the time is up: a second is enough for that.
  ['await this.page.ariaSnapshot({ mode: "ai", depth, boxes })', `await ${HOOKS}.outline(this.page, { mode: "ai", depth, boxes })`],
  ["await tool.handle(context2, parsedArguments, response2, signal);",
    `const shown = context2.__openprogram?.show;
          if (shown) response2.setIncludeSnapshot();
          else if (shown === false) response2.setIncludeSnapshot = () => {};
          await tool.handle(context2, parsedArguments, response2, signal);
          if (context2.currentTab() && response2._includeSnapshot !== "none") {
            const held = await ${HOOKS}.held(context2.currentTab().page);
            if (held) {
              response2._includeSnapshot = "none";
              response2.addTextResult(held);
            }
          }`],
];

const compile = Module.prototype._compile;
Module.prototype._compile = function (content, filename) {
  if (/playwright-core[\\/]lib[\\/]coreBundle\.js$/.test(filename)) {
    for (const [from, to] of EDITS) {
      if (content.includes(from)) content = content.replace(from, () => to);
      else if (from === PAGE_HEADER) throw new Error("Unsupported Playwright response renderer: empty-tab guard could not be installed");
      else if (from === CALL_TOOL) throw new Error("Unsupported Playwright: a call could not be bound to its tab");
      else process.stderr.write(`playwright_background_tabs: not found in this Playwright: ${from}\n`);
    }
  }
  return compile.call(this, content, filename);
};
