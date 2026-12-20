"use strict";

const { app, BrowserWindow } = require("electron");

function argValue(flag, fallback) {
  const index = process.argv.indexOf(flag);
  if (index >= 0 && index + 1 < process.argv.length) {
    return process.argv[index + 1];
  }
  return fallback;
}

const targetUrl = argValue("--url", "about:blank");
const windowTitle = argValue("--title", "OpenProgram CU Test App");

let mainWindow = null;

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 920,
    height: 740,
    title: windowTitle,
    show: false,
    acceptFirstMouse: true,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  mainWindow.once("ready-to-show", () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.showInactive();
    }
  });
  mainWindow.loadURL(targetUrl);
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

app.whenReady().then(createWindow);

app.on("window-all-closed", () => {
  app.quit();
});

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => {
    app.quit();
  });
}
