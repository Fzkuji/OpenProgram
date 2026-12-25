// Settings → Features: a part that no installer carries is downloaded from
// its row and removed again; rows are grouped by where each is used.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async (options) => { globalThis.confirmed = options; return true; };",
  },
});
installDom();

const { createElement: h } = await import("react");
const { FeaturesSettings } = await import("../../components/settings/sections/features-settings.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");
const { diskAmount, downloadLabel, featureDescription, groupedFeatures, installedLabel, totalLabel } = await import("../../lib/settings/optional-features.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const ok = (body) => new Response(JSON.stringify(body), { status: 200 });
const en = (english) => english;

const BROWSER = {
  id: "background_browser", group: "agent", label: "Background browser", label_zh: "后台浏览器",
  description: "The Agent opens web pages with it while the App is closed.", description_zh: "…",
  state: "not_installed", progress: null, cancellable: true, error: "", size: "about 150 MB", size_zh: "约 150 MB",
  used: null, detail: "", detail_zh: "", covered: false, unavailable: "", unavailable_zh: "",
};
const AGENT = { id: "agent", label: "Agent", label_zh: "Agent" };
const report = (feature, browsers = []) => ({ schema: 3, groups: [AGENT], features: [feature], browsers });

function serve(first, answers = {}) {
  const posts = [];
  globalThis.fetch = async (url, init = {}) => {
    if (url === "/api/features" && init.method !== "POST") return ok(first);
    if (init.method === "POST" && answers[url]) { posts.push(url); return answers[url](); }
    throw new Error(`unexpected fetch ${url}`);
  };
  return posts;
}

async function open() {
  const view = await render(h(FeaturesSettings));
  await view.act(settle);
  return view;
}
const button = (view, pattern) => [...view.container.querySelectorAll("button")].find((b) => pattern.test(b.textContent));

afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); });

describe("features settings", () => {
  test("a part that is not there says what a download brings and what is used meanwhile", async () => {
    const downloading = { ...BROWSER, state: "installing", progress: 0.4 };
    const posts = serve(report(BROWSER), { "/api/features/background_browser/install": () => ok(report(downloading)) });
    const view = await open();
    const download = button(view, /^Download/);
    assert.equal(download.textContent, "Download · about 150 MB");
    await view.act(async () => { download.click(); await settle(); });
    assert.deepEqual(posts, ["/api/features/background_browser/install"]);
    // The worker downloads; the row follows it and offers no second start.
    const busy = button(view, /^Downloading/);
    assert.equal(busy.textContent, "Downloading… 40%");
    assert.equal(busy.disabled, true);
    await view.unmount();
  });

  test("a download in progress is cancelled from its row when it can be stopped", async () => {
    const downloading = { ...BROWSER, state: "installing", progress: 0.4 };
    const posts = serve(report(downloading), { "/api/features/background_browser/cancel": () => ok(report(BROWSER)) });
    const view = await open();
    await view.act(async () => { button(view, /^Cancel$/).click(); await settle(); });
    assert.deepEqual(posts, ["/api/features/background_browser/cancel"]);
    assert.ok(button(view, /^Download/));
    await view.unmount();
    // A download that cannot stop part way, such as installing packages, offers no Cancel.
    serve(report({ ...downloading, cancellable: false }));
    const other = await open();
    assert.equal(button(other, /^Cancel$/), undefined);
    await other.unmount();
  });

  test("whatever is installed is uninstalled after a confirmation that says it can come back", async () => {
    const installed = { ...BROWSER, state: "installed", size: "", detail: "", used: 157_286_400 };
    const posts = serve(report(installed), { "/api/features/background_browser/uninstall": () => ok(report(BROWSER)) });
    const view = await open();
    assert.match(view.container.textContent, /Installed · 150 MB/);
    await view.act(async () => { button(view, /^Uninstall$/).click(); await settle(); });
    assert.equal(globalThis.confirmed.destructive, true);
    assert.equal(globalThis.confirmed.confirmLabel, "Uninstall");
    assert.match(globalThis.confirmed.description, /downloaded again/);
    assert.deepEqual(posts, ["/api/features/background_browser/uninstall"]);
    assert.ok(button(view, /^Download/));
    await view.unmount();
  });

  test("a part the computer already has is named as what is used, with nothing to download or uninstall", async () => {
    serve(report({ ...BROWSER, covered: true, detail: "Using Google Chrome" }));
    const view = await open();
    assert.match(view.container.textContent, /Using Google Chrome/);
    assert.equal(button(view, /^Download/), undefined);
    assert.equal(button(view, /^Uninstall$/), undefined);
    await view.unmount();
  });

  test("rows sit under their groups, in the report's order, and the page says what is downloaded", async () => {
    const code = { ...BROWSER, id: "code_search", label: "Code search", state: "installed", used: 33_554_432 };
    const office = { ...BROWSER, id: "office", group: "apps", label: "Office documents", state: "installed", used: 980_418_560 };
    const groups = [AGENT, { id: "memory", label: "Memory", label_zh: "记忆" }, { id: "apps", label: "Applications", label_zh: "应用" }];
    serve({ schema: 3, groups, features: [BROWSER, code, office], browsers: [] });
    const view = await open();
    const text = view.container.textContent;
    // A group with no rows is left out.
    assert.doesNotMatch(text, /Memory/);
    assert.ok(text.indexOf("Agent") < text.indexOf("Background browser"));
    assert.ok(text.indexOf("Code search") < text.indexOf("Applications"));
    assert.ok(text.indexOf("Applications") < text.indexOf("Office documents"));
    assert.match(text, /2 downloaded, taking 967 MB\./);
    await view.unmount();
  });

  test("a refused change is told in the server's words", async () => {
    serve(report(BROWSER), {
      "/api/features/background_browser/install": () =>
        new Response(JSON.stringify({ error: "Only the owner can change what this computer downloads." }), { status: 403 }),
    });
    const view = await open();
    await view.act(async () => { button(view, /^Download/).click(); await settle(); });
    assert.match(view.container.textContent, /Only the owner can change what this computer downloads\./);
    await view.unmount();
  });

  test("a row's words follow its state", () => {
    assert.equal(downloadLabel({ ...BROWSER, state: "installing" }, en), "Downloading…");
    // An update after a new version says so, with its progress.
    assert.equal(downloadLabel({ ...BROWSER, state: "installing", updating: true, progress: 0.5 }, en), "Updating… 50%");
    assert.equal(downloadLabel({ ...BROWSER, outdated: true }, en), "Update · about 150 MB");
    const waiting = "Chromium starts once the system libraries it needs are added: sudo apt-get install -y libnss3";
    assert.equal(featureDescription({ ...BROWSER, state: "installed", warning: waiting }, en), waiting);
    assert.equal(featureDescription({ ...BROWSER, state: "failed", error: "No network.", warning: waiting }, en), "No network.");
    assert.equal(downloadLabel({ ...BROWSER, outdated: true, state: "failed" }, en), "Try again");
    assert.equal(downloadLabel({ ...BROWSER, state: "failed" }, en), "Try again");
    assert.equal(downloadLabel({ ...BROWSER, size: "" }, en), "Download");
    assert.equal(featureDescription({ ...BROWSER, state: "failed", error: "ENOTFOUND" }, en), "ENOTFOUND");
    assert.equal(featureDescription({ ...BROWSER, unavailable: "Not on Intel Macs." }, en), "Not on Intel Macs.");
    assert.equal(featureDescription(BROWSER, en), BROWSER.description);
    assert.equal(featureDescription({ ...BROWSER, unavailable: "Needs whisper.cpp.", unavailable_zh: "需要 whisper.cpp。" },
      (english, chinese) => chinese), "需要 whisper.cpp。");
    assert.equal(installedLabel({ ...BROWSER, state: "installed" }, en), "Installed");
    assert.equal(installedLabel({ ...BROWSER, state: "installed", used: 574_042_112 }, en), "Installed · 547 MB");
    assert.equal(diskAmount(1_610_612_736), "1.5 GB");
    const kept = { ...BROWSER, state: "installed", used: 1_073_741_824 };
    assert.equal(totalLabel([kept, { ...kept, used: 536_870_912 }, BROWSER], en), "2 downloaded, taking 1.5 GB.");
    assert.equal(totalLabel([BROWSER, { ...kept, used: null }], en), "1 downloaded.");
    assert.equal(totalLabel([BROWSER], en), "");
    assert.equal(totalLabel([kept, { ...kept, used: 536_870_912 }], en, 536_870_912), "2 downloaded, taking 2.0 GB.");
    assert.deepEqual(groupedFeatures({ groups: [AGENT], features: [BROWSER, { ...BROWSER, group: "voice" }], browsers: [] })
      .map(({ group, rows }) => [group.id, rows.length]), [["agent", 1]]);
    assert.equal(diskAmount(5_000), "4.9 KB");
    // Never four digits: what is just short of a gigabyte reads as one.
    assert.equal(diskAmount(1000 * 1024 ** 2), "1.0 GB");
    assert.equal(diskAmount(999 * 1024 ** 2), "999 MB");
    assert.equal(diskAmount(1000 * 1024), "1.0 MB");
    assert.equal(diskAmount(999.7 * 1024 ** 2), "1.0 GB");
    assert.equal(diskAmount(1000), "1.0 KB");
  });
});
