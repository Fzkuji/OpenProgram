"use strict";

const WINDOW_ZOOM_FACTORS = [0.5, 0.67, 0.75, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2];

function readZoomFactor(wc) {
  const raw = Number(wc?.getZoomFactor?.());
  return Number.isFinite(raw) && raw > 0 ? raw : 1;
}

function nextWindowZoomFactor(current, action) {
  if (action === "reset") return 1;
  if (action !== "in" && action !== "out") return null;
  const base = Number.isFinite(current) && current > 0 ? current : 1;
  const nearest = WINDOW_ZOOM_FACTORS.reduce(
    (best, value, index) =>
      Math.abs(value - base) < Math.abs(WINDOW_ZOOM_FACTORS[best] - base) ? index : best,
    0,
  );
  const nextIndex = Math.max(
    0,
    Math.min(WINDOW_ZOOM_FACTORS.length - 1, nearest + (action === "in" ? 1 : -1)),
  );
  return WINDOW_ZOOM_FACTORS[nextIndex];
}

function zoomPayload(factor) {
  return { factor, percent: Math.round(factor * 100) };
}

function zoomWindow(ctx, action, { platform, getChrome, applyChrome } = {}) {
  const win = ctx?.win;
  const wc = win?.webContents;
  if (!win || win.isDestroyed?.() || !wc || wc.isDestroyed?.()) return null;
  const factor = nextWindowZoomFactor(readZoomFactor(wc), action);
  if (factor === null) return null;
  wc.setZoomFactor?.(factor);
  applyChrome?.(win, platform, getChrome?.());
  const payload = zoomPayload(factor);
  wc.send?.("window:zoom-changed", payload);
  return payload;
}

function isTopLevelOwner(BrowserWindow, event) {
  const sender = event?.sender;
  if (!sender) return null;
  const win = BrowserWindow.fromWebContents(sender);
  if (!win || win.isDestroyed?.() || win.webContents !== sender || event.senderFrame !== sender.mainFrame) {
    return null;
  }
  return win;
}

function registerWindowZoomIpc({ ipcMain, BrowserWindow, platform, getChrome, applyChrome }) {
  ipcMain.handle("window:zoom-get", (event) => {
    const win = isTopLevelOwner(BrowserWindow, event);
    if (!win) return null;
    return zoomPayload(readZoomFactor(win.webContents));
  });
  ipcMain.handle("window:zoom-action", (event, action) => {
    const win = isTopLevelOwner(BrowserWindow, event);
    if (!win) return null;
    return zoomWindow({ win }, action, { platform, getChrome, applyChrome });
  });
}

module.exports = {
  WINDOW_ZOOM_FACTORS,
  nextWindowZoomFactor,
  zoomWindow,
  registerWindowZoomIpc,
};
