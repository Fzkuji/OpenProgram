// How an open docs tab follows a rebuilt site (scripts/docs_site/assets/site.js).
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { DOMParser, parseHTML } from "linkedom";

const source = readFileSync(new URL("../../../../scripts/docs_site/assets/site.js", import.meta.url), "utf8");
const ORIGIN = "http://127.0.0.1:18100";

function html({ page, build = "one", text = page }) {
  return `<!DOCTYPE html><html lang="en" data-base="/docs/" data-page-lang="en" data-build="${build}">
    <head><title>${page}</title></head><body><nav class="tabbar"></nav><div class="layout">
    <nav class="sidebar"><div class="nav-tree"><a class="navlink" href="/docs/a.html">a</a>
    <a class="navlink" href="/docs/b.html">b</a></div></nav>
    <main class="content"><article><h1>${text}</h1>
    <div class="page-updated" data-page="${page}" hidden><span data-i18n="updated">Last updated</span> · <time></time></div>
    </article></main><aside class="toc"></aside></div>
    <div class="search-overlay"><input><div class="search-results"></div></div></body></html>`;
}

// One tab showing a.html. `site` maps a path to what the server answers: a string, or { redirect: true }.
function open(site) {
  const { document, window: dom, CustomEvent } = parseHTML(site["/docs/a.html"]);
  const box = { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 };
  Object.assign(dom.Element.prototype, {
    getBoundingClientRect: () => box, getClientRects: () => [], scrollIntoView() {}, focus() {},
  });
  Object.defineProperty(document, "scrollingElement", { value: document.documentElement });
  const tab = { loads: [], requests: [], now: 0, site, document };
  const location = { pathname: "/docs/a.html", search: "", hash: "", origin: ORIGIN, reload() { tab.loads.push("reload"); } };
  Object.defineProperty(location, "href", {
    get: () => ORIGIN + location.pathname, set: (url) => { tab.loads.push(url); },
  });
  const observer = class { observe() {} disconnect() {} };
  const window = {
    addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, scrollTo() {}, innerWidth: 1200, innerHeight: 800, scrollY: 0,
  };
  vm.runInNewContext(source, {
    document, window, location, DOMParser, CustomEvent, URL, console, setTimeout, clearTimeout,
    history: { replaceState() {}, pushState(_state, _title, url) { location.pathname = url; } },
    localStorage: { getItem: () => null, setItem() {} },
    getComputedStyle: () => ({}), requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    ResizeObserver: observer, MutationObserver: observer, Date: { now: () => tab.now },
    fetch(url, options = {}) {
      tab.requests.push(url);
      const answer = tab.site[url];
      // What a browser gives for a redirect it was told not to follow: an empty answer, status 0.
      if (answer?.redirect && options.redirect === "manual") return Promise.resolve({ ok: false, status: 0 });
      const body = answer?.redirect ? answer.followed : answer;
      return Promise.resolve({
        ok: body !== undefined, status: body === undefined ? 404 : 200,
        text: async () => body, json: async () => JSON.parse(body),
      });
    },
  });
  tab.go = async (url) => { window.opDocsNavigate(url); await settle(); };
  tab.heading = () => document.querySelector("article h1").textContent;
  tab.date = () => { const line = document.querySelector(".page-updated"); return line.hidden ? null : line.querySelector("time").textContent; };
  tab.search = async (text) => {
    document.dispatchEvent(Object.assign(new dom.Event("keydown"), { key: "k", metaKey: true }));
    await settle();
    const input = document.querySelector(".search-overlay input");
    input.value = text;
    input.dispatchEvent(new dom.Event("input"));
    await new Promise((done) => setTimeout(done, 120));
    return document.querySelector(".search-results").textContent;
  };
  return tab;
}

const settle = () => new Promise((done) => setTimeout(done, 0));
const entry = (title) => JSON.stringify([{ title, url: "b.html", text: title, lang: "en" }]);
const data = { "/docs/page-dates.json": '{"a.html":"2026-01-01","b.html":"2026-02-02"}', "/docs/search-index.json": entry("old") };

test("a page with the same id is swapped in without a load", async () => {
  const tab = open({ ...data, "/docs/a.html": html({ page: "a.html" }), "/docs/b.html": html({ page: "b.html" }) });
  await tab.go("/docs/b.html");
  assert.equal(tab.heading(), "b.html");
  assert.deepEqual(tab.loads, []);
});

test("a page with another id is loaded in full", async () => {
  const tab = open({ ...data, "/docs/a.html": html({ page: "a.html" }), "/docs/b.html": html({ page: "b.html", build: "two" }) });
  await tab.go("/docs/b.html");
  assert.equal(tab.heading(), "a.html");
  assert.deepEqual(tab.loads, ["/docs/b.html"]);
});

test("a page the App sends to the public site is opened there, even with the same id", async () => {
  const elsewhere = { redirect: true, followed: html({ page: "b.html" }) };
  const tab = open({ ...data, "/docs/a.html": html({ page: "a.html" }), "/docs/b.html": elsewhere });
  await tab.go("/docs/b.html");
  assert.equal(tab.heading(), "a.html");
  assert.deepEqual(tab.loads, ["/docs/b.html"]);
});

test("each page shows its own date, and a page without one shows no line", async () => {
  const tab = open({
    ...data, "/docs/a.html": html({ page: "a.html" }), "/docs/b.html": html({ page: "b.html" }), "/docs/c.html": html({ page: "c.html" }),
  });
  await settle();
  assert.equal(tab.date(), "2026-01-01");
  await tab.go("/docs/b.html");
  assert.equal(tab.date(), "2026-02-02");
  await tab.go("/docs/c.html");
  assert.equal(tab.date(), null);
  assert.equal(tab.requests.filter((url) => url.endsWith("page-dates.json")).length, 1);
});

test("an open tab picks up new dates and a new search index after five minutes", async () => {
  const tab = open({ ...data, "/docs/a.html": html({ page: "a.html" }), "/docs/b.html": html({ page: "b.html" }) });
  assert.match(await tab.search("old"), /old/);
  // Only page text was rebuilt: the id stays, so nothing else makes the tab load again.
  tab.site = { ...tab.site, "/docs/search-index.json": entry("new"), "/docs/page-dates.json": '{"b.html":"2026-03-03"}' };
  assert.match(await tab.search("old"), /old/);
  tab.now = 5 * 60 * 1000 + 1;
  assert.match(await tab.search("new"), /new/);
  await tab.go("/docs/b.html");
  assert.equal(tab.date(), "2026-03-03");
  assert.deepEqual(tab.loads, []);
});
