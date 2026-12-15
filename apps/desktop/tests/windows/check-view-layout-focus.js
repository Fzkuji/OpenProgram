"use strict";

const assert = require("node:assert/strict");
const { createViewLayout } = require("../../main/windows/view-layout");

function makeView(focused = false) {
  let visible = false;
  return {
    get visible() { return visible; },
    setVisible(next) { visible = next; },
    setBounds() {},
    webContents: {
      isDestroyed: () => false,
      isFocused: () => focused,
    },
  };
}

function makeHarness({ windowFocused = true, viewFocused = true } = {}) {
  let hostFocusCalls = 0;
  const win = {
    isDestroyed: () => false,
    isFocused: () => windowFocused,
    webContents: {
      isDestroyed: () => false,
      focus: () => { hostFocusCalls += 1; },
    },
  };
  const view = makeView(viewFocused);
  const record = { id: "tab-web-1", ownerId: "main", view, corners: null };
  const ctx = {
    id: "main",
    win,
    views: new Map([["tab-web-1", record]]),
    visibleViewIds: new Set(["tab-web-1"]),
  };
  const layout = createViewLayout({
    clearActionCue() {},
    closeActionCueWindow() {},
    closeControlOverlay() {},
    ensureView: () => null,
    isTabUrl: () => true,
    navigateView() {},
    recordFor: (targetCtx, id) => (targetCtx.views.get(id)?.ownerId === targetCtx.id ? targetCtx.views.get(id) : null),
    syncWebCorners() {},
    tabTransfers: { isLocked: () => false },
    withDebugger: async () => null,
  });
  return { layout, ctx, view, getHostFocusCalls: () => hostFocusCalls };
}

// 1. Hiding a previously visible focused child view restores focus to the focused host shell.
{
  const { layout, ctx, view, getHostFocusCalls } = makeHarness({ windowFocused: true, viewFocused: true });
  assert.equal(layout.syncVisibleViews(ctx, []), true);
  assert.equal(view.visible, false);
  assert.equal(getHostFocusCalls(), 1);
}

// 2. Unfocused host windows or unfocused views must not steal focus.
{
  const a = makeHarness({ windowFocused: false, viewFocused: true });
  assert.equal(a.layout.syncVisibleViews(a.ctx, []), true);
  assert.equal(a.getHostFocusCalls(), 0);

  const b = makeHarness({ windowFocused: true, viewFocused: false });
  assert.equal(b.layout.syncVisibleViews(b.ctx, []), true);
  assert.equal(b.getHostFocusCalls(), 0);
}

console.log("view layout focus checks passed");
