// An idle Page sleeps (its view closes, its URL stays) and wakes where it
// was; Pages in use are never put to sleep.
module.exports = async function checkIdleDiscard(t) {
  const win = t.fakeWindow(961);
  const ctx = t.registerContext("idle-window", win);
  const bounds = { x: 0, y: 0, width: 800, height: 600 };
  async function page(id, url) {
    const record = t.hooks.ensureView(ctx, id, url);
    t.generatedNativeRecords.at(-1).controls[0].resolve();
    await record.navigation?.promise;
    return record;
  }
  try {
    const shown = await page("shown-page", "https://site.test/shown");
    const idle = await page("idle-page", "https://site.test/idle");
    const held = await page("held-page", "https://site.test/held");
    const loading = await page("loading-page", "https://site.test/loading");
    t.assert.ok(shown.lastUsedAt > 0, "a new Page is stamped as used");
    t.hooks.syncVisibleViews(ctx, [{ id: "shown-page", bounds }]);
    held.controlPayload = { session_id: "agent" };
    loading.view.webContents.loadURL("https://site.test/loading-2");
    for (const record of [shown, idle, held, loading]) record.lastUsedAt = 0;

    t.assert.equal(t.hooks.idleDiscard.sweep(ctx), 1, "only the idle hidden Page sleeps");
    t.assert.ok(ctx.views.has("shown-page"), "a visible Page stays");
    t.assert.ok(ctx.views.has("held-page"), "a Page under Agent control stays");
    t.assert.ok(ctx.views.has("loading-page"), "a loading Page stays");
    t.assert.equal(ctx.views.has("idle-page"), false, "the idle Page's view closed");
    t.assert.ok(shown.lastUsedAt > 0, "a Page in use is stamped by the sweep");
    t.assert.equal(ctx.sleepingViews.get("idle-page").url, "https://site.test/idle");
    t.assert.equal(t.hooks.idleDiscard.sweep(ctx), 0, "a second sweep finds nothing");

    const inspected = await t.hooks.inspectView(ctx, "idle-page");
    t.assert.equal(inspected.url, "https://site.test/idle", "a sleeping Page still reports its URL");
    t.assert.equal(inspected.asleep, true);
    t.assert.equal(inspected.target_id, null);

    // Showing the Page wakes it at the URL it slept at.
    t.assert.equal(t.hooks.syncVisibleViews(ctx, [{ id: "idle-page", bounds }]), true);
    const woken = ctx.views.get("idle-page");
    t.assert.ok(woken && woken !== idle, "showing recreates the view");
    t.assert.equal(woken.navigation?.url, "https://site.test/idle");
    t.assert.equal(ctx.sleepingViews.has("idle-page"), false);
    t.assert.ok(ctx.visibleViewIds.has("idle-page"));
    t.generatedNativeRecords.at(-1).controls[0].resolve();
    await woken.navigation?.promise;

    // Activation without a URL wakes a sleeping Page too; closing the tab
    // of a sleeping Page forgets it.
    t.hooks.syncVisibleViews(ctx, [{ id: "shown-page", bounds }]);
    woken.lastUsedAt = 0;
    t.assert.equal(t.hooks.idleDiscard.sweep(ctx), 1);
    const activated = await t.hooks.activateView(ctx, "idle-page", "");
    t.assert.ok(activated && ctx.views.has("idle-page"), "activation wakes the Page");
    t.generatedNativeRecords.at(-1).controls[0].resolve();
    await ctx.views.get("idle-page").navigation?.promise;
    t.hooks.syncVisibleViews(ctx, [{ id: "shown-page", bounds }]);
    ctx.views.get("idle-page").lastUsedAt = 0;
    t.assert.equal(t.hooks.idleDiscard.sweep(ctx), 1);
    t.assert.equal(t.hooks.destroyView(ctx, "idle-page", { strict: true }), true, "closing a sleeping Page's tab succeeds");
    t.assert.equal(ctx.sleepingViews.has("idle-page"), false);
    t.assert.equal(await t.hooks.inspectView(ctx, "idle-page"), null);
  } finally {
    t.hooks.cleanupWindowContext(ctx);
    t.hooks.windows.delete(ctx.id);
  }
  await checkLivePageBudget(t);
};

// Per-window budget: with many tabs open, at most LIVE_PAGE_CAP Pages keep a
// renderer; the least recently used idle ones sleep at once and wake with
// their URL, icon and scroll position. Pages in use never sleep for it.
async function checkLivePageBudget(t) {
  const win = t.fakeWindow(962);
  const ctx = t.registerContext("budget-window", win);
  const bounds = { x: 0, y: 0, width: 800, height: 600 };
  const cap = t.hooks.idleDiscard.liveCap;
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  const live = () => t.hooks.idleDiscard.livePages(ctx).length;
  let peak = 0;
  async function open(id) {
    const record = t.hooks.ensureView(ctx, id, `https://site.test/${id}`);
    t.generatedNativeRecords.at(-1).controls[0].resolve();
    await record.navigation?.promise;
    return record;
  }
  async function show(id) {
    t.hooks.syncVisibleViews(ctx, [{ id, bounds }]);
    const record = ctx.views.get(id);
    if (record?.navigation) {
      t.generatedNativeRecords.at(-1).controls.at(-1).resolve();
      await record.navigation.promise;
    }
    await settle();
    peak = Math.max(peak, live());
  }
  try {
    t.assert.equal(cap, 8, "the window budget matches the renderer's eight live web panes");
    const held = await open("tab-held");
    held.controlPayload = { session_id: "agent" }; // an Agent works in it: never put to sleep
    held.lastUsedAt = 0;
    const scrolled = await open("tab-0");
    // The fake page answers the scroll read the hidden Page makes.
    const scripts = [];
    scrolled.view.webContents.executeJavaScriptInIsolatedWorld = (_world, [{ code }]) => {
      scripts.push(code);
      return Promise.resolve(code.startsWith("[") ? [0, 1234] : undefined);
    };
    scrolled.faviconUrl = "data:image/png;base64,ICON";
    await show("tab-0");
    for (let i = 1; i < 30; i += 1) {
      await open(`tab-${i}`);
      await show(`tab-${i}`);
      t.assert.ok(live() <= cap, `${i + 2} tabs open: ${live()} live Pages`);
    }
    t.assert.ok(peak <= cap, "the live-Page count never passes the budget");
    t.assert.ok(ctx.views.has("tab-held"), "a Page in use stays live past the budget");
    t.assert.ok(ctx.views.has("tab-29"), "the shown Page stays live");
    t.assert.equal(ctx.sleepingViews.size + live(), 31, "every tab is either live or asleep");
    const asleep = ctx.sleepingViews.get("tab-0");
    t.assert.equal(asleep.url, "https://site.test/tab-0");
    t.assert.equal(asleep.faviconUrl, "data:image/png;base64,ICON", "the icon is kept");
    t.assert.deepEqual({ ...asleep.scroll }, { x: 0, y: 1234 }, "the scroll position is kept");

    // Back to the first tab: it wakes where it was, and another Page sleeps.
    await show("tab-0");
    const woken = ctx.views.get("tab-0");
    t.assert.ok(woken && woken !== scrolled, "showing a sleeping tab recreates its Page");
    t.assert.equal(woken.faviconUrl, "data:image/png;base64,ICON");
    t.assert.ok(live() <= cap);
    const restored = [];
    woken.view.webContents.executeJavaScriptInIsolatedWorld = (_world, [{ code }]) => {
      restored.push(code);
      return Promise.resolve();
    };
    t.generatedNativeRecords.at(-1).emitWebContents("did-navigate");
    t.assert.equal(woken.faviconUrl, "data:image/png;base64,ICON", "reloading where it slept keeps the icon");
    t.generatedNativeRecords.at(-1).emitWebContents("did-finish-load");
    t.assert.deepEqual(restored, ["scrollTo(0, 1234)"], "and its scroll position");
  } finally {
    t.hooks.cleanupWindowContext(ctx);
    t.hooks.windows.delete(ctx.id);
  }
}
